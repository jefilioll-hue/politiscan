"""PolitiScan : fiche de vérification d'une vidéo politique (Instagram, TikTok, YouTube).

Variables d'environnement :
  GROQ_API_KEY       (conseillé)   clé gratuite console.groq.com : transcription + IA
  GEMINI_API_KEY     (optionnel)   clé gratuite aistudio.google.com : IA de secours
  ACCESS_CODE        (conseillé)   code demandé pour lancer un scan
  INSTAGRAM_COOKIES  (optionnel)   cookies Instagram au format Netscape, si Instagram bloque
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import memoire
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
MAX_SECONDS = 300
HERE = Path(__file__).parent
PAGE = (HERE / "page.html").read_text(encoding="utf-8")

app = FastAPI()
JOBS: dict = {}
LOCK = threading.Lock()


# ---------------------------------------------------------------- utilitaires
def check_code(code: str):
    if ACCESS_CODE and not secrets.compare_digest(code or "", ACCESS_CODE):
        raise HTTPException(403, "Code d'accès incorrect.")


def log(jid, msg):
    print(f"[scan {jid}] {msg}", flush=True)


def partiel(jid, **kw):
    with LOCK:
        JOBS.setdefault(jid, {}).setdefault("partiel", {}).update(kw)


def set_job(jid, **kw):
    with LOCK:
        JOBS.setdefault(jid, {}).update(kw)


def new_job(source: str) -> str:
    jid = secrets.token_urlsafe(8)
    set_job(jid, status="queued", step="En file d'attente", source=source, created=time.time())
    # ménage : on garde les 200 derniers scans en mémoire
    with LOCK:
        if len(JOBS) > 200:
            for k in sorted(JOBS, key=lambda k: JOBS[k].get("created", 0))[:-200]:
                JOBS.pop(k, None)
    return jid


def score_label(score):
    if score is None:
        return "Sans note", "gris"
    if score >= 8:
        return "Fiable", "vert"
    if score >= 6:
        return "À nuancer", "jaune"
    if score >= 4:
        return "Douteux", "orange"
    return "Trompeur", "rouge"


# barème : chaque verdict a sa plage de notes
BAREME = [("globalement exact", 7, 8), ("plutôt vrai", 7, 8), ("exact", 9, 10), ("vrai", 9, 10),
          ("approximatif", 5, 6), ("trompeur", 3, 4), ("inexact", 1, 2), ("faux", 1, 2)]
# libellés affichés
LIBELLE = {"globalement exact": "Plutôt vrai", "plutôt vrai": "Plutôt vrai", "exact": "Vrai", "vrai": "Vrai",
           "approximatif": "Approximatif", "trompeur": "Trompeur", "inexact": "Faux", "faux": "Faux"}


def libelle(verdict: str) -> str:
    v = (verdict or "").lower().strip()
    for nom, _, _ in BAREME:
        if v.startswith(nom):
            return LIBELLE[nom]
    return verdict


def calibrer(verdict: str, note):
    v = (verdict or "").lower().strip()
    for nom, lo, hi in BAREME:
        if v.startswith(nom):
            if not isinstance(note, (int, float)):
                return hi if nom != "inexact" else lo
            return max(lo, min(hi, round(note)))
    return note


def compute_score(result: dict) -> dict:
    notes = []
    result["phrases"] = [p for p in result.get("phrases", []) if isinstance(p, dict)]
    for p in result["phrases"]:
        n = p.get("note")
        if str(p.get("verdict", "")).lower().startswith("invérifiable"):
            n = None
        elif p.get("type") == "fait":
            n = calibrer(p.get("verdict", ""), n)
            p["verdict"] = libelle(p.get("verdict", ""))
        if p.get("type") == "fait" and isinstance(n, (int, float)):
            p["note"] = max(1, min(10, round(n)))
            notes.append(p["note"])
        else:
            p["note"] = None
    score = round(sum(notes) / len(notes), 1) if notes else None
    label, couleur = score_label(score)
    result["score"] = {
        "valeur": score,
        "label": label,
        "couleur": couleur,
        "formule": (f"{score} = ({' + '.join(map(str, notes))}) ÷ {len(notes)}" if notes else "Aucun fait vérifiable"),
        "nb_phrases": len(result.get("phrases", [])),
        "nb_notees": len(notes),
    }
    return result


# ---------------------------------------------------------------- téléchargement
def download(url: str, workdir: Path) -> tuple[Path, dict]:
    import yt_dlp

    opts = {
        "outtmpl": str(workdir / "video.%(ext)s"),
        "format": "best[height<=720][ext=mp4]/best[ext=mp4]/best",
        "quiet": True,
        "noplaylist": True,
        "socket_timeout": 30,
    }
    cookies = os.environ.get("INSTAGRAM_COOKIES", "").strip()
    if cookies:
        cpath = workdir / "cookies.txt"
        cpath.write_text(cookies if cookies.startswith("# Netscape") else "# Netscape HTTP Cookie File\n" + cookies)
        opts["cookiefile"] = str(cpath)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if info and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)
    files = [f for f in workdir.glob("video.*") if f.suffix not in (".part", ".ytdl")]
    if not files:
        raise RuntimeError("yt-dlp n'a produit aucun fichier")
    meta = {
        "auteur": info.get("uploader") or info.get("channel") or "",
        "compte": info.get("uploader_id") or info.get("channel_id") or "",
        "plateforme": info.get("extractor_key") or "",
        "date": info.get("upload_date") or "",
        "vues": info.get("view_count"),
        "likes": info.get("like_count"),
        "duree": info.get("duration"),
        "legende": (info.get("description") or "")[:1500],
        "lien": url,
    }
    return files[0], meta


UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")


def clean_url(u: str) -> str:
    u = re.sub(r"\\+u0026", "&", u)
    u = re.sub(r"\\+u002[fF]", "/", u)
    u = u.replace("\\", "").replace("&amp;", "&")
    return u


def download_instagram_embed(url: str, workdir: Path) -> tuple[Path, dict]:
    """Secours : page « embed » publique d'Instagram, qui contient souvent le lien direct de la vidéo."""
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    if not m:
        raise RuntimeError("pas un lien Instagram")
    code = m.group(1)
    last = ""
    for page in (f"https://www.instagram.com/reel/{code}/embed/captioned/",
                 f"https://www.instagram.com/p/{code}/embed/captioned/"):
        r = httpx.get(page, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                      follow_redirects=True, timeout=30)
        html = r.text
        vid = None
        for mm in re.finditer(r'video_url\\*"\s*:\s*\\*"(.+?)\\*"', html):
            cand = clean_url(mm.group(1))
            if cand.startswith("https://"):
                vid = cand
                break
        if not vid:
            for pat in (r'<video[^>]+src="([^"]+)"', r'"contentUrl"\s*:\s*"([^"]+)"'):
                mm = re.search(pat, html)
                if mm and clean_url(mm.group(1)).startswith("https://"):
                    vid = clean_url(mm.group(1))
                    break
        if vid:
            out = workdir / "video.mp4"
            with httpx.stream("GET", vid, headers={"User-Agent": UA}, follow_redirects=True, timeout=120) as resp:
                resp.raise_for_status()
                with out.open("wb") as fh:
                    for chunk in resp.iter_bytes():
                        fh.write(chunk)
            cap = re.search(r'class="Caption"[^>]*>(.*?)</div>', html, re.S)
            user = re.search(r'class="UsernameText"[^>]*>([^<]+)<', html)
            meta = {"compte": user.group(1).strip() if user else "", "plateforme": "Instagram",
                    "legende": re.sub(r"<[^>]+>", " ", cap.group(1))[:1500].strip() if cap else "", "lien": url}
            return out, meta
        last = f"HTTP {r.status_code}, pas de vidéo dans la page embed"
    raise RuntimeError(last)


def shrink(path: Path) -> Path:
    """Réduit les grosses vidéos (enregistrements d'écran) avant l'envoi à Gemini."""
    if path.stat().st_size < 40 * 1024 * 1024:
        return path
    out = path.with_name("petit.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-t", str(MAX_SECONDS),
         "-vf", "scale=-2:720", "-r", "12", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
         "-c:a", "aac", "-b:a", "64k", str(out)],
        check=True, timeout=600,
    )
    return out


# ---------------------------------------------------------------- moteur IA (gratuit, multi-fournisseurs)
# Étape 1 : transcription audio (Groq Whisper, gratuit ; secours : Gemini)
# Étape 2 : extraction des affirmations (LLM)
# Étape 3 : recherche web gratuite (DuckDuckGo + Wikipédia)
# Étape 4 : verdicts sourcés (LLM)
# Chaque appel LLM essaie les fournisseurs dans l'ordre et passe au suivant si le quota est atteint.
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-flash-lite-latest,gemini-flash-latest").split(",") if m.strip()]
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "GROQ_MODELS", "openai/gpt-oss-120b,llama-3.3-70b-versatile,openai/gpt-oss-20b").split(",") if m.strip()]
# modèles épuisés : {nom: heure jusqu'à laquelle on l'évite}
COOLDOWN: dict = {}


class QuotaError(Exception):
    pass


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("Réponse IA illisible")
    return json.loads(text[start:end + 1])


def _gemini(model: str, prompt: str) -> str:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=GEMINI_KEY)
    try:
        r = client.models.generate_content(
            model=model, contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
    except Exception as e:
        m = str(e)
        if "429" in m or "RESOURCE_EXHAUSTED" in m or "quota" in m.lower():
            raise QuotaError(m)
        raise
    return r.text or ""


def _groq(model: str, prompt: str) -> str:
    r = httpx.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_KEY}"},
        json={"model": model, "temperature": 0.2,
              "response_format": {"type": "json_object"},
              "messages": [{"role": "user", "content": prompt}]},
        timeout=180)
    if r.status_code in (413, 429):
        raise QuotaError(r.text[:200])
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def llm_json(prompt: str, jid: str) -> dict:
    chain = []
    if GEMINI_KEY:
        chain += [("gemini", m) for m in GEMINI_MODELS]
    if GROQ_KEY:
        chain += [("groq", m) for m in GROQ_MODELS]
    if not chain:
        raise RuntimeError("Aucune clé IA configurée (GROQ_API_KEY ou GEMINI_API_KEY).")
    errors = []
    for prov, model in chain:
        if COOLDOWN.get(model, 0) > time.time():
            continue
        try:
            text = _gemini(model, prompt) if prov == "gemini" else _groq(model, prompt)
            data = extract_json(text)
            with LOCK:
                JOBS.get(jid, {}).setdefault("modeles", []).append(model)
            return data
        except QuotaError:
            COOLDOWN[model] = time.time() + 15 * 60
            errors.append(f"{model} : quota atteint")
        except Exception as e:
            errors.append(f"{model} : {str(e)[:120]}")
    raise RuntimeError("Tous les modèles IA ont échoué. " + " | ".join(errors[-4:]))


def transcribe(video: Path, jid: str) -> str:
    set_job(jid, step="Transcription de l'audio", progress=15)
    audio = video.with_name("audio.mp3")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-t", str(MAX_SECONDS),
                    "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(audio)], check=True, timeout=300)
    errors = []
    if GROQ_KEY:
        for model in ("whisper-large-v3-turbo", "whisper-large-v3"):
            try:
                with audio.open("rb") as fh:
                    r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                   headers={"Authorization": f"Bearer {GROQ_KEY}"},
                                   data={"model": model, "language": "fr", "response_format": "text"},
                                   files={"file": ("audio.mp3", fh, "audio/mpeg")}, timeout=180)
                r.raise_for_status()
                return r.text.strip()
            except Exception as e:
                errors.append(f"{model} : {str(e)[:120]}")
    if GEMINI_KEY:
        from google import genai
        client = genai.Client(api_key=GEMINI_KEY)
        f = client.files.upload(file=str(audio), config={"mime_type": "audio/mpeg"})
        for model in GEMINI_MODELS:
            try:
                r = client.models.generate_content(
                    model=model, contents=[f, "Transcris fidèlement cet audio en français. Texte brut seulement."])
                return (r.text or "").strip()
            except Exception as e:
                errors.append(f"{model} : {str(e)[:120]}")
    raise RuntimeError("Transcription impossible. " + " | ".join(errors[-3:]))


SEARCH_ERRORS: list = []
STOP = set("le la les un une des du de d l et ou en au aux a à pour par sur dans que qui quoi est sont "
           "ce cette ces son sa ses leur leurs plus moins pas ne avec sans the of and to in".split())


def _words(t: str) -> set:
    return {w for w in re.findall(r"[a-zà-ÿ0-9]{3,}", (t or "").lower()) if w not in STOP}


def _relevant(query: str, r: dict) -> bool:
    q = _words(query)
    if not q:
        return True
    hit = q & _words(r.get("titre", "") + " " + r.get("extrait", ""))
    return len(hit) >= min(2, len(q))


def search_gnews(query: str, n: int) -> list:
    import xml.etree.ElementTree as ET
    r = httpx.get("https://news.google.com/rss/search", timeout=20, follow_redirects=True,
                  headers={"User-Agent": UA},
                  params={"q": query, "hl": "fr", "gl": "FR", "ceid": "FR:fr"})
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        title = it.findtext("title") or ""
        src = it.findtext("source") or ""
        date = (it.findtext("pubDate") or "")[5:16]
        link = it.findtext("link") or ""
        if link.startswith("https://"):
            out.append({"titre": f"{title} ({date})" if date else title, "url": link,
                        "extrait": f"{src}, {date}"})
        if len(out) >= n:
            break
    return out


def search_ddg(query: str, n: int) -> list:
    from ddgs import DDGS
    out = []
    for r in DDGS().text(query, region="fr-fr", max_results=n * 2, backend="duckduckgo,brave") or []:
        if r.get("href", "").startswith("https://"):
            out.append({"titre": r.get("title", ""), "url": r["href"], "extrait": (r.get("body") or "")[:260]})
    return out


def search_wiki(query: str, n: int) -> list:
    r = httpx.get("https://fr.wikipedia.org/w/api.php", timeout=20, headers={"User-Agent": "PolitiScan/1.0"},
                  params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": n})
    return [{"titre": "Wikipédia : " + x["title"],
             "url": "https://fr.wikipedia.org/wiki/" + x["title"].replace(" ", "_"),
             "extrait": __import__("html").unescape(re.sub(r"<[^>]+>", "", x.get("snippet", "")))[:260]}
            for x in r.json().get("query", {}).get("search", [])]


def web_search(query: str, n: int = 4) -> list:
    out, seen = [], set()
    for name, fn in (("gnews", search_gnews), ("ddg", search_ddg), ("wiki", search_wiki)):
        if len(out) >= n:
            break
        try:
            for r in fn(query, n):
                if r["url"] in seen or not _relevant(query, r):
                    continue
                seen.add(r["url"])
                out.append(r)
        except Exception as e:
            SEARCH_ERRORS.append(f"{name} : {str(e)[:150]}")
    return out[:n]


PROMPT_EXTRACT = """Tu analyses une vidéo politique française publiée sur les réseaux sociaux.
Infos de publication : {meta}

Transcription :
\"\"\"{transcript}\"\"\"

Découpe le propos en 5 à 12 phrases-clés et classe chacune :
- "fait" : affirmation vérifiable (chiffre, date, événement, citation, loi…)
- "opinion" : jugement, prédiction ou valeur
- "hors_note" : liaison, appel à s'abonner…
Pour chaque fait et chaque opinion, écris une requête de recherche web courte et précise en français
(mots-clés, année, source probable) pour la vérifier.
Identifie aussi la grande question politique de la vidéo, et l'orientation politique du message de la vidéo :
"gauche" s'il défend la gauche ou attaque la droite, "droite" s'il défend la droite ou attaque la gauche,
"centre" pour le camp présidentiel / centriste, "neutre" pour un contenu informatif équilibré. Tu classes le
message, pas la personne, et sans jugement de valeur.

Réponds uniquement en JSON :
{{"politique": true, "titre": "phrase la plus marquante, 8 à 20 mots", "orateur": "nom ou 'Voix non identifiée'",
"format": "ex : Analyse face caméra sur les sondages", "resume": "3 phrases",
"phrases": [{{"citation": "...", "titre_court": "5 à 8 mots", "type": "fait|opinion|hors_note", "requete": "...",
  "personnes": ["Nom Prénom des personnalités ou partis dont parle la phrase, ex : Jordan Bardella, RN"]}}],
"question_principale": "question politique en une phrase",
"orientation": {{"bord": "gauche|centre|droite|neutre", "raison": "1 phrase factuelle : quel camp le message défend ou attaque"}},
"requete_positions": "requête pour trouver les positions des partis sur cette question"}}
Si la vidéo n'est pas politique : {{"politique": false, "resume": "..."}}"""

PROMPT_VERDICT = """Tu es vérificateur de faits pour une application neutre de décryptage politique.
Date du jour : {today}. Vidéo : {meta}

Transcription :
\"\"\"{transcript}\"\"\"

Phrases à traiter, avec les résultats numérotés. Les codes [M..] viennent de la MÉMOIRE de l'application :
ce sont des faits déjà vérifiés avec une vraie source. Si c'est la même affirmation, reprends leur verdict et
cite le code M ; sinon ignore-les. Les codes [S..] sont des résultats de recherche web.
{items}

Résultats de recherche sur les positions politiques autour de : « {question} »
{positions}

Consignes :
- Pour chaque "fait" : note de 1 à 10 et verdict, barème strict : Exact = 9-10, Globalement exact = 7-8,
  Approximatif = 5-6, Trompeur = 3-4, Inexact = 1-2, Invérifiable = null.
  Pour un vote ou un événement récent, ne conclus "Inexact" que si une source fournie le contredit ;
  sans source, préfère "Invérifiable". Appuie-toi d'abord sur les résultats fournis, que tu cites par leur code [S..].
  Si les résultats sont absents ou insuffisants, tranche avec tes connaissances solides (votes à l'Assemblée,
  dates, durées au pouvoir, chiffres publics connus) et écris "D'après les données connues" dans l'explication.
  "Invérifiable" (note null) est réservé aux affirmations qu'aucune source ni connaissance fiable ne permet
  de juger, par exemple une citation privée ou un événement postérieur à tes connaissances sans source fournie.
  Une phrase imprécise mais globalement juste n'est pas "Invérifiable" : note-la.
- Pour chaque "opinion" : question de fond, statut ("Débat ouvert" ou "Large consensus"), arguments pour et contre.
- "autres_camps" : positions réelles et documentées de responsables d'au moins 3 bords différents sur la question.
- "candidats_2027" : position des principaux candidats déclarés ou pressentis pour 2027, si documentée.
- Reste neutre : tu notes l'exactitude des phrases, jamais la personne. N'invente aucune citation ni source.

Réponds uniquement en JSON :
{{"phrases": [{{"index": 0, "note": 7, "verdict": "...", "explication": ["..."], "sources": ["S1", "S3"]}}],
"opinions": [{{"index": 5, "question": "...", "statut": "Débat ouvert", "pour": ["..."], "contre": ["..."], "sources": ["S9"]}}],
"autres_camps": [{{"question": "...", "positions": [{{"qui": "Nom", "parti": "...", "position": "Pour|Contre|Autre idée", "resume": "...", "source": "P2"}}]}}],
"candidats_2027": [{{"nom": "...", "parti": "...", "position": "Pour|Contre|Autre idée", "resume": "..."}}],
"a_verifier": {{"index": 0, "resume": "1 phrase"}}}}"""


def _maj_phrase(jid, i, **kw):
    with LOCK:
        ph = JOBS.get(jid, {}).get("partiel", {}).get("phrases", [])
        if 0 <= i < len(ph):
            ph[i].update(kw)


def dicts(x) -> list:
    return [i for i in (x if isinstance(x, list) else []) if isinstance(i, dict)]


def strs(x) -> list:
    if isinstance(x, str):
        return [x]
    return [str(i) for i in (x if isinstance(x, list) else []) if isinstance(i, (str, int, float))]


def as_int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def analyse(video: Path, meta: dict, jid: str) -> dict:
    transcript = transcribe(video, jid)
    if len(transcript) < 15:
        raise RuntimeError("Aucune parole détectée dans la vidéo.")
    meta_txt = json.dumps({k: v for k, v in meta.items() if v and k != "lien"}, ensure_ascii=False)[:2000]

    set_job(jid, step="Repérage des affirmations", progress=30)
    partiel(jid, transcription=transcript[:600])
    base = llm_json(PROMPT_EXTRACT.format(meta=meta_txt, transcript=transcript[:12000]), jid)
    base["transcription"] = transcript
    if not isinstance(base.get("orientation"), dict):
        base["orientation"] = {"bord": str(base.get("orientation") or "neutre"), "raison": ""}
    if base.get("politique") is False:
        return base
    phrases = dicts(base.get("phrases"))[:12]

    set_job(jid, step="Recherche dans la mémoire et sur le web", progress=40)
    partiel(jid, titre=base.get("titre", ""), orateur=base.get("orateur", ""),
            phrases=[{"titre": p.get("titre_court", ""), "type": p.get("type", ""), "etat": "attente"}
                     for p in phrases])
    pool, items, n_mem = {}, [], 0
    orateur = base.get("orateur") or ""
    for i, p in enumerate(phrases):
        p["personnes"] = strs(p.get("personnes"))
        line = f"[{i}] ({p.get('type')}) « {p.get('citation', '')} »"
        hits = []
        set_job(jid, progress=40 + int(35 * i / max(1, len(phrases))))
        _maj_phrase(jid, i, etat="recherche")
        if p.get("type") == "fait":
            try:
                noms = p["personnes"] + ([orateur] if "identifi" not in orateur.lower() else [])
                hits = memoire.chercher(noms, p.get("citation", "") + " " + p.get("titre_court", ""))
            except Exception as e:
                log(jid, "mémoire indisponible : " + str(e)[:200])
        for h in hits:
            code = f"M{len(pool) + 1}"
            src0 = (h["sources"] or [{}])[0]
            pool[code] = {"titre": src0.get("titre", ""), "url": src0.get("url", ""), "memoire": h["sources"]}
            line += (f"\n   {code} : déjà vérifié le {h['date']} : « {h['affirmation']} » → {h['verdict']} "
                     f"({h['note']}/10). {' '.join(h['explication'])[:300]}")
            n_mem += 1
        if hits:
            _maj_phrase(jid, i, etat="memoire", verdict=hits[0]["verdict"], note=hits[0]["note"])
        nb_src = 0
        if p.get("type") in ("fait", "opinion") and p.get("requete") and not hits:
            for r in web_search(p["requete"]):
                nb_src += 1
                code = f"S{len(pool) + 1}"
                pool[code] = r
                line += f"\n   {code} : {r['titre']} — {r['extrait']}"
        items.append(line)
        if not hits:
            _maj_phrase(jid, i, etat="sources" if p.get("type") in ("fait", "opinion") else "ignoree", sources=nb_src)
    set_job(jid, step="Recherche des positions des autres camps", progress=75)
    pos_lines = []
    for q in filter(None, [base.get("requete_positions"),
                           (base.get("question_principale") or "") + " position partis 2027"]):
        for r in web_search(q, 5):
            code = f"P{len(pool) + 1}"
            pool[code] = r
            pos_lines.append(f"{code} : {r['titre']} — {r['extrait']}")

    log(jid, f"recherche web : {len(pool)} résultats ; erreurs : {SEARCH_ERRORS[-3:]}")
    SEARCH_ERRORS.clear()
    set_job(jid, step="Vérification et notation des faits", progress=82)
    v = llm_json(PROMPT_VERDICT.format(
        today=time.strftime("%d/%m/%Y"), meta=meta_txt, transcript=transcript[:8000],
        items="\n".join(items), question=base.get("question_principale", ""),
        positions="\n".join(pos_lines) or "(aucun résultat)"), jid)

    def src(codes):
        out = []
        for c in codes or []:
            c = str(c).strip("[] ")
            if c not in pool:
                continue
            for s0 in pool[c].get("memoire") or [{"titre": pool[c]["titre"], "url": pool[c]["url"]}]:
                if s0.get("url") and s0 not in out:
                    out.append({"titre": s0.get("titre", ""), "url": s0["url"]})
        return out

    for x in dicts(v.get("phrases")):
        i = as_int(x.get("index"))
        if isinstance(i, int) and 0 <= i < len(phrases) and phrases[i].get("type") == "fait":
            phrases[i].update(note=as_int(x.get("note")), verdict=str(x.get("verdict") or ""),
                              explication=strs(x.get("explication")), sources=src(strs(x.get("sources"))))
    for p in phrases:
        if p.get("type") == "fait" and "verdict" not in p:
            p.update(note=None, verdict="Invérifiable", explication=["Aucune vérification n'a pu être faite."], sources=[])
    opinions = []
    for o in dicts(v.get("opinions")):
        i = as_int(o.get("index"))
        idee = phrases[i].get("citation", "") if isinstance(i, int) and 0 <= i < len(phrases) else o.get("idee", "")
        opinions.append({"idee": idee, "question": o.get("question", ""), "statut": o.get("statut", "Débat ouvert"),
                         "pour": strs(o.get("pour")), "contre": strs(o.get("contre")),
                         "sources": src(strs(o.get("sources")))})
    camps = dicts(v.get("autres_camps"))
    for q in camps:
        q["positions"] = dicts(q.get("positions"))
        for p in q["positions"]:
            s = src(strs(p.get("source")))
            p["source"] = s[0] if s else None
    av = v.get("a_verifier") if isinstance(v.get("a_verifier"), dict) else {}
    ai = as_int(av.get("index"))
    a_verifier = ({"titre": phrases[ai].get("titre_court", ""), "resume": av.get("resume", "")}
                  if isinstance(ai, int) and 0 <= ai < len(phrases) else None)

    base.update(phrases=phrases, opinions=opinions, autres_camps=camps,
                candidats_2027=dicts(v.get("candidats_2027")), a_verifier=a_verifier,
                sources_web=[{"titre": r["titre"], "url": r["url"]} for r in pool.values() if r.get("url")],
                memoire={"retrouves": n_mem})
    with LOCK:
        base["modeles"] = list(dict.fromkeys(JOBS.get(jid, {}).get("modeles", [])))
    return base


def run_job(jid: str, url: str | None = None, upload_path: Path | None = None, meta: dict | None = None):
    workdir = Path(tempfile.mkdtemp(prefix="scan_"))
    try:
        meta = meta or {}
        if url:
            set_job(jid, status="running", step="Récupération de la vidéo", progress=5)
            try:
                video, meta = download(url, workdir)
            except Exception as e:
                msg = str(e)
                log(jid, "yt-dlp a échoué : " + msg[:500])
                if "trop_longue" in msg:
                    raise RuntimeError(f"Vidéo trop longue (maximum {MAX_SECONDS // 60} minutes).")
                if "instagram.com" not in url:
                    raise RuntimeError("BLOQUE:" + msg[:300])
                set_job(jid, step="Récupération de la vidéo (seconde méthode)")
                try:
                    video, meta = download_instagram_embed(url, workdir)
                except Exception as e2:
                    log(jid, "embed a échoué : " + str(e2)[:500])
                    raise RuntimeError("BLOQUE:" + msg[:200] + " | embed : " + str(e2)[:150])
        else:
            set_job(jid, status="running", step="Vidéo reçue", progress=10)
            video = upload_path
        data = analyse(video, meta, jid)
        data["meta"] = meta
        if data.get("politique") is False:
            set_job(jid, status="done", step="Terminé", result=data)
            return
        result = compute_score(data)
        try:
            n = memoire.enregistrer(result, (meta or {}).get("lien", ""))
            result.setdefault("memoire", {})["ajoutes"] = n
            log(jid, f"mémoire : {result['memoire'].get('retrouves', 0)} retrouvés, {n} ajoutés")
        except Exception as e:
            log(jid, "mémoire non enregistrée : " + str(e)[:200])
        try:
            memoire.enregistrer_scan(jid, result, (meta or {}).get("lien", ""))
        except Exception as e:
            log(jid, "historique non enregistré : " + str(e)[:200])
        set_job(jid, status="done", step="Terminé", result=result, progress=100)
    except Exception as e:
        msg = str(e)
        import traceback
        log(jid, "ERREUR : " + msg[:800] + "\n" + traceback.format_exc()[-1500:])
        blocked = msg.startswith("BLOQUE:")
        set_job(jid, status="error", blocked=blocked,
                error=("Instagram (ou la plateforme) a refusé de donner la vidéo au serveur."
                       if blocked else msg[:400]),
                detail=msg[7:] if blocked else "")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if upload_path:
            shutil.rmtree(upload_path.parent, ignore_errors=True)


def start_url(url: str) -> str:
    url = (url or "").strip()
    m = re.search(r"https?://\S+", url)
    if not m:
        raise HTTPException(400, "Lien invalide.")
    url = m.group(0)
    jid = new_job(url)
    threading.Thread(target=run_job, args=(jid,), kwargs={"url": url}, daemon=True).start()
    return jid


async def start_upload(file: UploadFile, lien: str = "") -> str:
    tmp = Path(tempfile.mkdtemp(prefix="up_"))
    dest = tmp / "video.mp4"
    with dest.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
            if out.tell() > 600 * 1024 * 1024:
                raise HTTPException(413, "Fichier trop lourd (600 Mo maximum).")
    jid = new_job(file.filename or "vidéo envoyée")
    meta = {"lien": lien} if lien else {}
    threading.Thread(target=run_job, args=(jid,), kwargs={"upload_path": dest, "meta": meta}, daemon=True).start()
    return jid


# ---------------------------------------------------------------- routes
@app.get("/", response_class=HTMLResponse)
def home():
    return PAGE


@app.get("/f/{jid}", response_class=HTMLResponse)
def fiche(jid: str):
    return PAGE


@app.get("/historique", response_class=HTMLResponse)
@app.get("/camps", response_class=HTMLResponse)
def onglets():
    return PAGE


@app.get("/scan")
def scan_get(url: str = "", code: str = ""):
    """Utilisé par le raccourci iPhone : ouvre directement la fiche."""
    check_code(code)
    return RedirectResponse(f"/f/{start_url(url)}", status_code=303)


@app.post("/api/scan")
async def scan_post(request: Request):
    body = await request.json()
    check_code(body.get("code", ""))
    return {"id": start_url(body.get("url", ""))}


@app.post("/api/upload")
async def upload(request: Request, file: UploadFile = File(...), code: str = Form(""),
                 lien: str = Form(""), mode: str = Form("")):
    check_code(code)
    jid = await start_upload(file, lien)
    if mode == "raccourci":
        return PlainTextResponse(str(request.base_url).rstrip("/") + f"/f/{jid}")
    return {"id": jid}


@app.get("/api/job/{jid}")
def job(jid: str):
    with LOCK:
        j = JOBS.get(jid)
        if j:
            return dict(j)
    try:
        r = memoire.scan(jid)
    except Exception:
        r = None
    if r:
        return {"status": "done", "result": r, "progress": 100}
    return JSONResponse({"status": "missing"}, status_code=404)


@app.get("/api/historique")
def api_historique(code: str = ""):
    check_code(code)
    return {"permanente": memoire.permanente(), "scans": memoire.historique()}


@app.get("/api/camps")
def api_camps(code: str = ""):
    check_code(code)
    return {"permanente": memoire.permanente(), "camps": memoire.camps(), "scans": memoire.historique(500)}


@app.get("/api/check")
def api_check(code: str = ""):
    check_code(code)
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"code_requis": bool(ACCESS_CODE), "groq": bool(GROQ_KEY), "gemini": bool(GEMINI_KEY)}


@app.get("/api/diag")
def diag(code: str = "", q: str = "sondage présidentielle 2022 Mélenchon résultat"):
    check_code(code)
    SEARCH_ERRORS.clear()
    res = web_search(q)
    return JSONResponse({"resultats": res, "erreurs": list(SEARCH_ERRORS), "groq": bool(GROQ_KEY),
                         "gemini": bool(GEMINI_KEY)}, media_type="application/json; charset=utf-8")


@app.get("/api/memoire")
def api_memoire(code: str = "", personne: str = ""):
    check_code(code)
    if personne:
        return {"personne": personne, "faits": memoire.fichier(personne)}
    return {"permanente": memoire.permanente(), "fichiers": memoire.fichiers()}


@app.get("/memoire", response_class=HTMLResponse)
def page_memoire(code: str = "", personne: str = ""):
    check_code(code)
    import html as H
    e = H.escape
    css = ("<style>body{font:17px/1.5 system-ui,sans-serif;margin:0;background:#f3f1ec;color:#16181d}"
           ".w{max-width:640px;margin:0 auto;padding:16px;display:grid;gap:12px}.c{background:#fff;border-radius:16px;"
           "padding:14px 16px;border:1px solid #e4e1da}a{color:#2f3dbf}.m{color:#6a6f7a;font-size:14px}"
           "h1{font-size:26px;margin:4px 0}</style>")
    q = f"code={e(code)}"
    if personne:
        rows = memoire.fichier(personne)
        nom = rows[0]["nom"] if rows else personne
        items = "".join(
            f"<div class='c'><b>{e(r['verdict'])} · {r['note']}/10</b> — {e(r['titre'] or '')}<br>"
            f"<i>« {e(r['affirmation'])} »</i><div class='m'>{e(' '.join(r['explication']))}</div>"
            + "".join(f"<div class='m'>↗ <a href='{e(s['url'])}'>{e(s.get('titre') or s['url'])}</a></div>"
                      for s in r["sources"] if str(s.get("url", "")).startswith("https://"))
            + f"<div class='m'>Vérifié le {e(r['date'])} · vu {r['vu']} fois</div></div>" for r in rows)
        body = f"<a href='/memoire?{q}'>← Tous les fichiers</a><h1>Fichier {e(nom)}</h1>{items or '<p>Vide.</p>'}"
    else:
        fs = memoire.fichiers()
        note = ("" if memoire.permanente() else
                "<div class='c m'>Mémoire temporaire : elle s'efface quand le serveur redémarre. "
                "Ajoute une base Postgres gratuite (DATABASE_URL) pour la garder.</div>")
        lis = "".join(f"<div class='c'><a href='/memoire?{q}&personne={e(f['personne'])}'>{e(f['nom'])}</a>"
                      f" <span class='m'>· {f['faits']} faits</span></div>" for f in fs)
        body = f"<a href='/'>← Accueil</a><h1>Mémoire</h1>{note}{lis or '<p>Aucun fait enregistré pour le moment.</p>'}"
    return f"<!DOCTYPE html><html lang='fr'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Mémoire PolitiScan</title>{css}<div class='w'>{body}</div></html>"


@app.get("/healthz")
def health():
    return {"ok": True}
