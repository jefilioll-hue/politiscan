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
import unicodedata
from pathlib import Path

import httpx
import base as officiel
import cuisine
import memoire
import sources
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
MAX_SECONDS = 300
HERE = Path(__file__).parent
PAGE = (HERE / "page.html").read_text(encoding="utf-8")

app = FastAPI()
app.mount("/cuisine-api", cuisine.app)  # appli « On mange quoi ? », voir cuisine.py et cuisine/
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
          ("approximatif", 5, 6), ("trompeur", 3, 4), ("inexact", 0, 0), ("faux", 0, 0)]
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


def verdict_de_note(n):
    if n is None:
        return "Invérifiable"
    return "Vrai" if n >= 8.5 else "Plutôt vrai" if n >= 6.5 else "Approximatif" if n >= 4.5 else "Trompeur" if n >= 2.5 else "Faux"


def court_phrase(t: str, n: int) -> str:
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    t = re.split(r"(?<=[.!?])\s", t)[0]
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "…"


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
            p["note"] = max(0, min(10, round(n)))
            notes.append(p["note"])
        else:
            p["note"] = None
    # arguments : la note d'un argument est la moyenne des notes de ses infos ; la note de la vidéo est la moyenne
    # des arguments (trois chiffres sur l'Allemagne comptent pour un seul argument, pas pour trois)
    args = {a["id"]: a for a in result.get("arguments") or [] if isinstance(a, dict) and a.get("id")}
    for k, p in enumerate(result["phrases"]):
        if p.get("type") == "fait" and p.get("argument") not in args:
            aid = p.get("argument") or f"f{k}"
            args[aid] = {"id": aid, "titre": p.get("titre_court") or p.get("citation", "")[:80], "these": p.get("vise", "")}
            p["argument"] = aid
    for a in args.values():
        fs = [p for p in result["phrases"] if p.get("type") == "fait" and p.get("argument") == a["id"]]
        ns = [p["note"] for p in fs if isinstance(p.get("note"), (int, float))]
        a["nb_infos"], a["nb_notees"] = len(fs), len(ns)
        a["nb_faux"] = sum(1 for n in ns if n <= 2)
        a["note"] = round(sum(ns) / len(ns), 1) if ns else None
        a["verdict"] = verdict_de_note(a["note"])
        if a.get("portee_ok") is None and len(fs) == 1 and isinstance(fs[0].get("portee_ok"), bool):
            a.update(portee_ok=fs[0]["portee_ok"], portee=fs[0].get("portee", ""), portee_court=fs[0].get("portee_court", ""))
        if a.get("portee_ok") is False and not a.get("portee_court"):
            a["portee_court"] = court_phrase(a.get("portee", ""), 110)
    result["arguments"] = [a for a in args.values() if a.get("nb_infos")]
    notes_a = [a["note"] for a in result["arguments"] if a["note"] is not None]
    score = round(sum(notes_a) / len(notes_a), 1) if notes_a else None
    label, couleur = score_label(score)
    nb_faits = sum(1 for p in result["phrases"] if p.get("type") == "fait")
    insuffisant = bool(nb_faits) and (len(notes) < 2 or len(notes) / nb_faits < 0.4)
    if insuffisant:
        label, couleur = "Pas assez de preuves", "gris"
    result["score"] = {
        "valeur": score,
        "label": label,
        "couleur": couleur,
        "formule": (f"{score} = ({' + '.join(str(n).replace('.', ',') for n in notes_a)}) ÷ {len(notes_a)} arguments"
                    if notes_a else "Aucun fait vérifiable"),
        "nb_arguments": len(result["arguments"]),
        "nb_arguments_notes": len(notes_a),
        "nb_phrases": len(result.get("phrases", [])),
        "nb_notees": len(notes),
        "nb_faits": nb_faits,
        "insuffisant": insuffisant,
    }
    return result


# ---------------------------------------------------------------- téléchargement
def a_audio(path: Path) -> bool:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60)
        return bool(r.stdout.strip())
    except Exception:
        return True  # en cas de doute on laisse la suite décider


def ajouter_audio(url: str, video: Path, workdir: Path, opts: dict) -> Path:
    """Instagram sépare image et son et ne donne pas toujours le codec : on essaie les formats « inconnus »."""
    import yt_dlp
    o = dict(opts)
    o.pop("merge_output_format", None)
    o["format"] = "all"
    o["ignore_no_formats_error"] = True
    o["quiet"] = True
    with yt_dlp.YoutubeDL(o) as ydl:
        info = ydl.extract_info(url, download=False)
    cands = [f["format_id"] for f in (info.get("formats") or [])
             if f.get("acodec") not in (None, "none") or (not f.get("height") and f.get("vcodec") in (None, "none"))]
    print("[audio] essais de formats : " + ", ".join(cands), flush=True)
    son = None
    for fid in cands[:6]:
        try:
            o2 = dict(o)
            o2["format"] = fid
            o2["outtmpl"] = str(workdir / f"son_{fid}.%(ext)s")
            with yt_dlp.YoutubeDL(o2) as ydl:
                ydl.download([url])
            for f in workdir.glob(f"son_{fid}.*"):
                if f.suffix not in (".part", ".ytdl") and a_audio(f):
                    son = f
                    break
        except Exception as e:
            print(f"[audio] format {fid} : {str(e)[:120]}", flush=True)
        if son:
            break
    if not son:
        raise RuntimeError("aucune piste audio trouvée parmi " + ", ".join(cands))
    out = workdir / "video_son.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(son), "-map", "0:v:0",
                    "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-shortest", str(out)],
                   check=True, timeout=300)
    return out


def download(url: str, workdir: Path) -> tuple[Path, dict]:
    import yt_dlp

    opts = {
        "outtmpl": str(workdir / "video.%(ext)s"),
        "format": "bv*[height<=720]+ba/b[height<=720][acodec!=none]/b[acodec!=none]/best",
        "merge_output_format": "mp4",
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
    fich = files[0]
    if not a_audio(fich):  # Instagram renvoie parfois image et son séparés : on récupère le son à part
        print("[audio] pas de piste audio ; formats : " + "; ".join(
            f"{f.get('format_id')}/{f.get('ext')}/v={f.get('vcodec')}/a={f.get('acodec')}/{f.get('height')}"
            for f in (info.get("formats") or [])[:20]), flush=True)
        try:
            fich = ajouter_audio(url, fich, workdir, opts)
        except Exception as e_a:
            print("[audio] récupération du son impossible : " + str(e_a)[:300], flush=True)
            if "instagram.com" in url:  # autre route : page « embed » publique, qui donne souvent image + son ensemble
                try:
                    sous = workdir / "embed"
                    sous.mkdir(exist_ok=True)
                    v2, _ = download_instagram_embed(url, sous)
                    print(f"[audio] embed : {v2.stat().st_size} octets, son = {a_audio(v2)}", flush=True)
                    if a_audio(v2):
                        fich = v2
                except Exception as e_e:
                    print("[audio] embed impossible : " + str(e_e)[:300], flush=True)
    files = [fich]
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
QUOTA_INFO: dict = {}  # dernier message de refus par modèle (pour comprendre quelle limite est atteinte)

# Fournisseurs d'IA gratuits supplémentaires (API compatibles OpenAI). Chacun a ses propres quotas :
# quand Groq ou Gemini sont « en pause », on bascule tout de suite sur un autre au lieu d'attendre.
#   MISTRAL_API_KEY    : console.mistral.ai, offre « Experiment » gratuite (sans carte bancaire, quotas par modèle)
#   OPENROUTER_API_KEY : openrouter.ai, modèles « :free »
#   NVIDIA_API_KEY     : build.nvidia.com, gratuit
AUTRES_IA = [
    ("mistral", "https://api.mistral.ai/v1/chat/completions", os.environ.get("MISTRAL_API_KEY", "").strip(),
     [m.strip() for m in os.environ.get("MISTRAL_MODELS", "mistral-medium-latest,mistral-small-latest").split(",") if m.strip()], True),
    ("openrouter", "https://openrouter.ai/api/v1/chat/completions", os.environ.get("OPENROUTER_API_KEY", "").strip(),
     [m.strip() for m in os.environ.get("OPENROUTER_MODELS", "openai/gpt-oss-120b:free,meta-llama/llama-3.3-70b-instruct:free").split(",") if m.strip()], False),
    ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions", os.environ.get("NVIDIA_API_KEY", "").strip(),
     [m.strip() for m in os.environ.get("NVIDIA_MODELS", "openai/gpt-oss-120b,meta/llama-3.3-70b-instruct").split(",") if m.strip()], False),
]


MISTRAL_LOCK = threading.Lock()
MISTRAL_DERNIER = [0.0]


def _openai_compat(url: str, key: str, model: str, prompt: str, json_mode: bool) -> str:
    corps = {"model": model, "temperature": 0.2, "messages": [{"role": "user", "content": prompt}]}
    if "gpt-oss" in model:
        corps["reasoning_effort"] = "low"
    if json_mode:
        corps["response_format"] = {"type": "json_object"}
    for essai in range(3):
        if "mistral.ai" in url:
            # offre gratuite Mistral : environ 1 requête par seconde ; nos appels partent en parallèle,
            # donc on les espace au lieu de se faire refuser (c'était la cause des « quota atteint »)
            with MISTRAL_LOCK:
                attente = MISTRAL_DERNIER[0] + 1.3 - time.time()
                if attente > 0:
                    time.sleep(attente)
                MISTRAL_DERNIER[0] = time.time()
        r = httpx.post(url, headers={"Authorization": f"Bearer {key}"}, json=corps, timeout=90)
        if r.status_code == 429 and "mistral.ai" in url and essai < 2:
            time.sleep(2 + 2 * essai)  # simple dépassement par seconde : on réessaie vite
            continue
        break
    if "subscription" in r.text.lower() or r.status_code in (401, 402):
        raise AccesError(r.text[:200])
    if r.status_code in (413, 429):
        raise QuotaError(r.text[:200])
    if r.status_code >= 400:
        raise RuntimeError(f"{r.status_code} : {r.text[:150]}")
    return r.json()["choices"][0]["message"]["content"] or ""


class QuotaError(Exception):
    pass


class AccesError(Exception):
    """Clé refusée ou abonnement requis : inutile de réessayer avant longtemps."""
    pass


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0:
        raise ValueError("Réponse IA illisible (vide ou sans JSON : " + text[:60].replace("\n", " ") + ")")
    try:
        return json.loads(text[start:end + 1])
    except Exception:
        pass
    # réponse coupée en route : on garde tout jusqu'au dernier élément COMPLET et on referme le reste
    # (un verdict à moitié écrit n'est jamais gardé)
    t = text[start:]
    fins = [k for k, c in enumerate(t) if c == "}"][::-1][:60]
    for k in fins:
        morceau = t[:k + 1]
        pile, dans_chaine, esc = [], False, False
        for c in morceau:
            if dans_chaine:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    dans_chaine = False
                continue
            if c == '"':
                dans_chaine = True
            elif c in "{[":
                pile.append("}" if c == "{" else "]")
            elif c in "}]" and pile:
                pile.pop()
        if dans_chaine:
            continue
        try:
            return json.loads(morceau + "".join(reversed(pile)))
        except Exception:
            continue
    raise ValueError("Réponse IA illisible (JSON incomplet)")


def _gemini(model: str, prompt: str) -> str:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=GEMINI_KEY, http_options={"timeout": 45000})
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
    corps = {"model": model, "temperature": 0.2, "max_completion_tokens": 8000,
             "response_format": {"type": "json_object"},
             "messages": [{"role": "user", "content": prompt}]}
    if "gpt-oss" in model:
        corps["reasoning_effort"] = "low"
    for essai in range(2):
        r = httpx.post("https://api.groq.com/openai/v1/chat/completions",
                       headers={"Authorization": f"Bearer {GROQ_KEY}"}, json=corps, timeout=180)
        # 400 « json_validate_failed » : le modèle a rendu un JSON imparfait et Groq le refuse en bloc.
        # On redemande sans le mode JSON strict : extract_json sait réparer/découper la réponse.
        if r.status_code == 400 and essai == 0 and "response_format" in corps:
            print(f"Groq {model} 400 : {r.text[:200]}", flush=True)
            corps.pop("response_format")
            continue
        break
    if r.status_code in (413, 429):
        raise QuotaError(r.text[:200])
    if r.status_code >= 400:
        raise RuntimeError(f"Groq {r.status_code} : {r.text[:150]}")
    return r.json()["choices"][0]["message"]["content"]


_GEM_DISPO = {"liste": None, "quand": 0.0}


def modeles_gemini() -> list:
    """Modèles Gemini réellement disponibles pour la clé (les noms changent avec le temps)."""
    if _GEM_DISPO["liste"] is not None and time.time() - _GEM_DISPO["quand"] < 6 * 3600:
        return _GEM_DISPO["liste"]
    voulus = list(GEMINI_MODELS)
    try:
        from google import genai
        noms = []
        client = genai.Client(api_key=GEMINI_KEY, http_options={"timeout": 45000})
        for m in client.models.list():
            n = (m.name or "").replace("models/", "")
            actions = getattr(m, "supported_actions", None) or []
            if "flash" in n and (not actions or "generateContent" in actions) and not any(
                    x in n for x in ("image", "tts", "audio", "live", "embedding", "thinking", "exp")):
                noms.append(n)
        dispo = [m for m in voulus if m in noms]
        # puis les autres « flash » : versions stables d'abord, les plus récentes en premier
        autres = sorted((n for n in noms if n not in dispo),
                        key=lambda n: ("preview" in n, "lite" in n, -sources._version(n)))
        liste = (dispo + autres)[:4] or voulus
        print("modèles Gemini disponibles :", liste, flush=True)
    except Exception as e:
        print("liste des modèles Gemini impossible :", str(e)[:150], flush=True)
        liste = voulus
    _GEM_DISPO.update(liste=liste, quand=time.time())
    return liste


_GROQ_DISPO = {"liste": None, "quand": 0.0}


def modeles_groq() -> list:
    """Modèles Groq réellement disponibles (Groq retire régulièrement des modèles)."""
    if _GROQ_DISPO["liste"] is not None and time.time() - _GROQ_DISPO["quand"] < 6 * 3600:
        return _GROQ_DISPO["liste"]
    liste = list(GROQ_MODELS)
    try:
        r = httpx.get("https://api.groq.com/openai/v1/models", timeout=15,
                      headers={"Authorization": f"Bearer {GROQ_KEY}"})
        ids = [m.get("id", "") for m in r.json().get("data", []) if m.get("active", True)]
        bons = [i for i in ids if not any(x in i for x in ("whisper", "guard", "tts", "playai", "orpheus", "compound",
                                                             "prompt", "safeguard"))]
        dispo = [m for m in GROQ_MODELS if m in bons]
        prefs = ("gpt-oss-120b", "kimi", "llama-4-maverick", "qwen", "deepseek", "llama-4", "gpt-oss")
        autres = sorted((i for i in bons if i not in dispo and any(p in i for p in prefs)),
                        key=lambda i: next(k for k, p in enumerate(prefs) if p in i))
        liste = (dispo + autres)[:4] or liste
        print("modèles Groq disponibles :", liste, flush=True)
    except Exception as e:
        print("liste Groq impossible :", str(e)[:120], flush=True)
    _GROQ_DISPO.update(liste=liste, quand=time.time())
    return liste


def _taille_modele(mid: str) -> float:
    m = re.findall(r"(\d+(?:\.\d+)?)b\b", mid.lower())
    return max((float(x) for x in m), default=0.0)


def decouvrir_modeles():
    """OpenRouter et NVIDIA changent souvent leurs modèles gratuits : on lit leur liste actuelle au démarrage
    et on garde les plus gros modèles de discussion qui répondent vraiment (avant : noms figés, devenus invalides)."""
    exclus = ("vision", "embed", "rerank", "reward", "guard", "safety", "coder", "-vl", "audio", "tts", "image",
              "math", "parse", "nemoretriever", "clip", "kosmos", "deplot", "fuyu", "paligemma", "neva", "vila")
    for idx, (nom, url, cle_, modeles, jm) in enumerate(AUTRES_IA):
        if nom not in ("openrouter", "nvidia") or not cle_ or os.environ.get(nom.upper() + "_MODELS"):
            continue
        try:
            base = url.rsplit("/chat/completions", 1)[0]
            r = httpx.get(base + "/models", headers={"Authorization": f"Bearer {cle_}"}, timeout=20)
            ids = [m.get("id", "") for m in r.json().get("data", [])]
            if nom == "openrouter":
                ids = [i for i in ids if i.endswith(":free")]
            ids = [i for i in ids if not any(x in i.lower() for x in exclus)]
            ids.sort(key=lambda i: (-_taille_modele(i), "instruct" not in i.lower()))
            bons = []
            for mid in ids[:12]:
                try:
                    extract_json(_openai_compat(url, cle_, mid, 'Réponds en JSON : {"ok": true}', jm))
                    bons.append(mid)
                except Exception:
                    continue
                if len(bons) >= 3:
                    break
            if bons:
                AUTRES_IA[idx] = (nom, url, cle_, bons, jm)
            print(f"[IA] {nom} : modèles retenus {bons or 'aucun'} (sur {len(ids)} disponibles)", flush=True)
        except Exception as e:
            print(f"[IA] {nom} : liste des modèles illisible ({str(e)[:120]})", flush=True)


def tester_ia():
    """Au démarrage : une petite question à chaque IA configurée, pour savoir lesquelles répondent vraiment."""
    essais = []
    if GROQ_KEY:
        essais.append(("groq", modeles_groq()[0], lambda m: _groq(m, 'Réponds en JSON : {"ok": true}')))
    for nom, url, cle_, modeles, jm in AUTRES_IA:
        if cle_ and modeles:
            essais.append((nom, modeles[0], lambda m, u=url, k=cle_, j=jm: _openai_compat(u, k, m, 'Réponds en JSON : {"ok": true}', j)))
    if GEMINI_KEY:
        essais.append(("gemini", modeles_gemini()[0], lambda m: _gemini(m, 'Réponds en JSON : {"ok": true}')))
    for nom, m, f in essais:
        try:
            extract_json(f(m))
            print(f"[IA] {nom} ({m}) : OK", flush=True)
        except Exception as e:
            print(f"[IA] {nom} ({m}) : ERREUR {type(e).__name__} {str(e)[:150]}", flush=True)


threading.Thread(target=lambda: (time.sleep(5), decouvrir_modeles(), tester_ia()), daemon=True).start()


def llm_json(prompt: str, jid: str, attendre: int = 0, gros: bool = False) -> dict:
    """attendre > 0 : si tous les modèles sont en pause, on attend (jusqu'à `attendre` secondes au total) et on réessaie."""
    fin = time.time() + attendre
    while True:
        try:
            return _llm_json(prompt, jid, gros=gros)
        except RuntimeError as e:
            if "Aucune clé" in str(e):
                raise
            prochains = [t for t in COOLDOWN.values() if t > time.time()]
            dispo = min(prochains) if prochains else time.time() + 20
            if dispo > fin:
                raise
            attente = max(5, min(dispo - time.time() + 1, fin - time.time()))
            log(jid, f"IA en pause (quota) : nouvel essai dans {int(attente)} s")
            with LOCK:
                if jid in JOBS:
                    JOBS[jid]["step"] = f"Quota IA atteint : on attend {int(attente)} s puis on réessaie"
            time.sleep(attente)


def _llm_json(prompt: str, jid: str, gros: bool = False) -> dict:
    chain = []
    # Mistral d'abord : gros quotas gratuits, rapide et bon en français ; puis Groq, Gemini et les autres
    for nom, url, cle_, modeles, jm in AUTRES_IA[:1]:
        if cle_:
            chain += [(nom, m) for m in modeles]
    if GROQ_KEY:
        chain += [("groq", m) for m in modeles_groq()]
    for nom, url, cle_, modeles, jm in AUTRES_IA[1:]:
        if cle_:
            chain += [(nom, m) for m in modeles]
    if GEMINI_KEY:
        chain += [("gemini", m) for m in modeles_gemini()[:3]]
    if not chain:
        raise RuntimeError("Aucune clé IA configurée (GROQ_API_KEY ou GEMINI_API_KEY).")
    autres = {nom: (url, cle_, jm) for nom, url, cle_, modeles, jm in AUTRES_IA}
    errors = []
    if gros:
        # tâches difficiles (repérer toutes les affirmations) : pas de petit modèle
        petit = lambda m_: bool(re.search(r"(?:^|[-/])(?:[1-9]b|[12]\db|3[0-2]b|small|lite|mini)(?:$|[-:])", m_.lower()))
        chain = [c for c in chain if not petit(c[1])] + [c for c in chain if petit(c[1])]
    for prov, model in chain:
        if COOLDOWN.get(prov + ":" + model, 0) > time.time():
            continue
        model_cle = prov + ":" + model
        try:
            if prov == "gemini":
                text = _gemini(model, prompt)
            elif prov == "groq":
                text = _groq(model, prompt)
            else:
                u_, k_, jm_ = autres[prov]
                text = _openai_compat(u_, k_, model, prompt, jm_)
            data = extract_json(text)
            with LOCK:
                JOBS.get(jid, {}).setdefault("modeles", []).append(model)
            return data
        except AccesError as ae:
            COOLDOWN[model_cle] = time.time() + 24 * 3600
            QUOTA_INFO[model_cle] = "accès refusé (abonnement ou clé) : " + str(ae)[:120]
            errors.append(f"{model} : accès refusé par {prov} (abonnement requis ou clé à refaire)")
        except QuotaError as qe:
            # Groq et Mistral : limites par minute ; Gemini et les autres : souvent par jour
            txt = str(qe).lower()
            pause = {"groq": 60, "mistral": 8}.get(prov, 15 * 60)
            if any(k in txt for k in ("month", "mois", "per day", "daily", "tokens per day", "tpd", "rpd")):
                pause = 3600  # quota du jour ou du mois épuisé : inutile de réessayer toutes les 8 s
            elif prov == "groq" and ("tpm" in txt or "per minute" in txt):
                pause = 60
            COOLDOWN[model_cle] = time.time() + pause
            QUOTA_INFO[model_cle] = str(qe)[:160]
            errors.append(f"{model} : quota atteint ({str(qe)[:90]})")
        except Exception as e:
            m_ = str(e).lower()
            if "timed out" in m_ or "timeout" in m_:
                COOLDOWN[model_cle] = time.time() + 10 * 60  # modèle trop lent en ce moment : on passe au suivant
            elif "503" in m_ or "unavailable" in m_ or "overloaded" in m_:
                COOLDOWN[model_cle] = time.time() + 2 * 60  # surchargé : on réessaiera dans 2 min
            elif ("404" in m_ or "410" in m_ or "not found" in m_ or "decommission" in m_ or "end of life" in m_
                  or "403 forbidden" in m_ or "unavailable for free" in m_):
                COOLDOWN[model_cle] = time.time() + 24 * 3600  # modèle retiré
            errors.append(f"{model} : {str(e)[:120]}")
    en_pause = [f"{pm.split(':', 1)[1]} en pause ({QUOTA_INFO.get(pm, 'quota')[:60]})"
                for pm in (p_ + ":" + m_ for p_, m_ in chain) if COOLDOWN.get(pm, 0) > time.time() and not any(pm.split(':', 1)[1] in e for e in errors)]
    raise RuntimeError("Tous les modèles IA ont échoué. " + " | ".join(e[:110] for e in errors + en_pause))


def _mots_cle(t: str) -> set:
    t = unicodedata.normalize("NFKD", str(t or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return {m for m in re.findall(r"[a-z0-9]+", t) if len(m) > 2 or m.isdigit()}


def associer_verdicts(recus: list, paquet: list, phrases: list) -> dict:
    """Rattache chaque verdict de l'IA à SON affirmation. Avant, une réponse mal numérotée (5 verdicts pour 3 faits)
    décalait les explications d'une affirmation sur sa voisine (ex. le Portugal jugé « Faux » avec un texte sur
    l'exil fiscal). Ordre de confiance : citation recopiée, puis numéro exact, puis position si les comptes tombent juste."""
    out, libres = {}, list(paquet)
    cites = {i: _mots_cle(phrases[i].get("citation", "")) for i in paquet}
    restes = []
    for pos, x in enumerate(recus):
        c = _mots_cle(x.get("citation", ""))
        meilleur, score_ = None, 0.0
        if len(c) >= 2:
            for i in libres:
                if cites[i]:
                    sc = len(c & cites[i]) / len(c)
                    if sc > score_:
                        meilleur, score_ = i, sc
        if meilleur is not None and score_ >= 0.6:
            out[meilleur] = x
            libres.remove(meilleur)
        elif c and len(c) >= 2:
            continue  # citation d'une autre affirmation (hors paquet) : réponse ignorée, jamais rattachée au hasard
        else:
            restes.append((pos, x))
    for pos, x in restes:
        i = as_int(x.get("index"))
        if i in libres:
            out[i] = x
            libres.remove(i)
        elif len(recus) == len(paquet) and pos < len(paquet) and paquet[pos] in libres:
            out[paquet[pos]] = x
            libres.remove(paquet[pos])
    return out


def regrouper_arguments(args: list, phrases: list) -> dict:
    """Arguments de la vidéo : {id: {id, titre, these}} ; chaque phrase reçoit l'id de son argument (p["argument"]).
    Une phrase sans argument reconnu forme son propre argument."""
    out, par_titre = {}, {}
    def cle(t):
        return " ".join(sorted(_mots_cle(t)))
    for a in args:
        t = str(a.get("titre") or "").strip()
        if t and cle(t) not in par_titre:
            aid = f"a{len(out) + 1}"
            out[aid] = {"id": aid, "titre": t[:90], "these": str(a.get("these") or "").strip()[:300]}
            par_titre[cle(t)] = aid
    for p in phrases:
        if p.get("type") != "fait":
            p.pop("argument", None)
            continue
        t = str(p.get("argument") or "").strip()
        aid = par_titre.get(cle(t)) if t else None
        if not aid and t:
            # titre un peu différent de la liste : on prend l'argument qui partage le plus de mots
            m = _mots_cle(t)
            best = max(par_titre.items(), key=lambda kv: len(m & set(kv[0].split())), default=(None, None))
            if best[0] and len(m & set(best[0].split())) >= max(2, len(m) // 2):
                aid = best[1]
        if not aid:
            aid = f"a{len(out) + 1}"
            out[aid] = {"id": aid, "titre": (t or p.get("titre_court") or "")[:90], "these": str(p.get("vise") or "")[:300]}
            if t:
                par_titre[cle(t)] = aid
        p["argument"] = aid
    utilises = {p.get("argument") for p in phrases}
    return {k: v for k, v in out.items() if k in utilises}


def reponse_de_secours(phrases: list, arguments: dict):
    """Si l'IA n'a pas rédigé de réponse : on en construit une à partir de ce qui a été vérifié
    (argument qui ne prouve pas sa thèse, ou chiffre inexact), avec sa source."""
    def source_de(ps):
        for p in ps:
            if (p.get("preuve_source") or {}).get("url"):
                return {"titre": p["preuve_source"].get("titre", ""), "url": p["preuve_source"]["url"]}
            for s0 in p.get("sources") or []:
                if s0.get("url"):
                    return s0
        return None
    for a in arguments.values():
        if a.get("portee_ok") is False and (a.get("portee_court") or a.get("portee")):
            ps = [p for p in phrases if p.get("argument") == a["id"]]
            return {"texte": f"Sur « {a['titre']} » : les chiffres cités sont en partie exacts, mais "
                             f"{(a.get('portee_court') or '').rstrip('.').lower() or 'ils ne prouvent pas tout'}. "
                             + (a.get("portee") or ""),
                    "appui": "Ce que montrent les sources sur cet argument", "source": source_de(ps)}
    faibles = sorted([p for p in phrases if p.get("type") == "fait" and isinstance(p.get("note"), (int, float))
                      and p["note"] <= 6 and not p.get("sans_preuve")], key=lambda p: p["note"])
    if faibles:
        p = faibles[0]
        corr = p.get("correction") or " ".join(p.get("explication") or [])[:300]
        return {"texte": f"« {p.get('titre_court', '')} » : c'est à nuancer. {corr}",
                "appui": f"Noté {p['verdict']} ({p['note']}/10) d'après la source", "source": source_de([p])}
    return None


def _ocr_images(images: list, jid: str = "", limite_s: float = 330.0) -> list:
    """OCR local. Le serveur gratuit est lent : on affiche l'avancement et une estimation du temps restant."""
    debut = time.time()
    sortie = []
    total = len(images)
    for k, f in enumerate(images):
        ecoule = time.time() - debut
        if ecoule > limite_s:
            break
        if jid and k:
            reste = int((ecoule / k) * (total - k))
            partiel(jid, ocr={"total": total, "fait": k, "reste_s": reste})
            set_job(jid, progress=15 + int(12 * k / max(1, total)))
        try:
            r = subprocess.run(["tesseract", str(f), "-", "-l", "fra", "--psm", "6"],
                               capture_output=True, text=True, timeout=40, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
            sortie.append(r.stdout)
        except Exception:
            sortie.append("")
    return sortie


def _assembler(textes: list) -> str:
    """Garde les lignes qui ressemblent à des sous-titres (lettres, mots), sans doublons d'une image à l'autre."""
    import difflib
    gardees: list = []
    for t in textes:
        for ligne in (t or "").splitlines():
            ligne = re.sub(r"\s+", " ", ligne).strip(" \t-_|.•*")
            lettres = sum(c.isalpha() for c in ligne)
            mots = [m for m in ligne.split() if sum(c.isalpha() for c in m) >= 2]
            if len(ligne) < 6 or lettres < 0.65 * len(ligne) or len(mots) < 2:
                continue
            bas = ligne.lower()
            if any(difflib.SequenceMatcher(None, bas, g.lower()).ratio() > 0.8 or bas in g.lower()
                   for g in gardees[-6:]):
                continue
            gardees.append(ligne)
    return " ".join(gardees)


def lire_sous_titres(video: Path, jid: str) -> str:
    """Vidéo sans piste audio : on lit les sous-titres incrustés dans l'image (OCR local, gratuit, sans quota)."""
    set_job(jid, step="Pas de son : lecture des sous-titres de la vidéo", progress=15)
    try:
        d = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                           capture_output=True, text=True, timeout=60).stdout.strip()
        duree = min(float(d or 30), float(MAX_SECONDS))
    except Exception:
        duree = 30.0
    pas = max(0.8, duree / 110)  # une image toutes les 0,8 s, 110 images au plus
    meilleur = ""
    t0 = time.time()
    # 1re passe : texte blanc (cas le plus courant) ; 2e passe : image en niveaux de gris simple
    for nom, filtre in (("blanc", "lut=y='if(gt(val,205),0,255)'"), ("gris", "null")):
        dossier = video.parent / f"ocr_{nom}"
        dossier.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-t", str(MAX_SECONDS), "-vf",
                        f"fps=1/{pas:.2f},crop=iw:ih*0.6:0:ih*0.3,scale=720:-2,format=gray,{filtre}", str(dossier / "f%03d.png")],
                       check=True, timeout=300)
        images = sorted(dossier.glob("f*.png"))[:110]
        partiel(jid, ocr={"total": len(images), "fait": 0, "reste_s": int(len(images) * 2.5)})
        texte = _assembler(_ocr_images(images, jid, max(60.0, 330.0 - (time.time() - t0))))
        log(jid, f"OCR {nom} : {len(images)} images, {len(texte)} caractères")
        if len(texte) > len(meilleur):
            meilleur = texte
        if len(meilleur) >= 150 or time.time() - t0 > 240:
            break
    return meilleur


SEGMENTS: dict = {}  # jid -> segments horodatés de la transcription


def transcribe(video: Path, jid: str) -> str:
    if not a_audio(video):
        texte = lire_sous_titres(video, jid)
        if len(texte) >= 60:
            log(jid, f"sous-titres lus ({len(texte)} caractères)")
            return texte
        raise RuntimeError("Cette vidéo n'a pas de son accessible et aucun sous-titre lisible. "
                           "Enregistre-la sur ton iPhone puis envoie-la avec « Envoyer et scanner ».")
    set_job(jid, step="Transcription de l'audio", progress=15)
    audio = video.with_name("audio.mp3")
    r_ff = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-t", str(MAX_SECONDS),
                           "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(audio)],
                          capture_output=True, text=True, timeout=300)
    if r_ff.returncode != 0 or not audio.exists() or audio.stat().st_size < 1000:
        err = (r_ff.stderr or "").lower()
        if "does not contain any stream" in err or "matches no streams" in err or r_ff.returncode == 0:
            raise RuntimeError("Cette publication n'a pas de son (photo, diaporama ou vidéo muette). "
                               "Envoie un reel avec de la parole.")
        raise RuntimeError("La vidéo téléchargée est illisible (Instagram a peut-être renvoyé un fichier "
                           "incomplet). Réessaie dans une minute.")
    errors = []
    if GROQ_KEY:
        for model in ("whisper-large-v3-turbo", "whisper-large-v3"):
            try:
                with audio.open("rb") as fh:
                    r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                   headers={"Authorization": f"Bearer {GROQ_KEY}"},
                                   data={"model": model, "language": "fr", "response_format": "verbose_json"},
                                   files={"file": ("audio.mp3", fh, "audio/mpeg")}, timeout=180)
                r.raise_for_status()
                try:
                    jj = r.json()
                    SEGMENTS[jid] = [{"start": float(sg.get("start", 0)), "end": float(sg.get("end", 0)),
                                      "text": str(sg.get("text", ""))} for sg in jj.get("segments", [])]
                    return str(jj.get("text", "")).strip()
                except Exception:
                    return r.text.strip()
            except Exception as e:
                errors.append(f"{model} : {str(e)[:120]}")
    if GEMINI_KEY:
        from google import genai
        client = genai.Client(api_key=GEMINI_KEY, http_options={"timeout": 45000})
        f = client.files.upload(file=str(audio), config={"mime_type": "audio/mpeg"})
        for model in modeles_gemini():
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
    r = httpx.get("https://fr.wikipedia.org/w/api.php", timeout=20, headers=sources.WIKI_UA,
                  params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": n})
    return [{"titre": "Wikipédia : " + x["title"],
             "url": "https://fr.wikipedia.org/wiki/" + x["title"].replace(" ", "_"),
             "extrait": __import__("html").unescape(re.sub(r"<[^>]+>", "", x.get("snippet", "")))[:260]}
            for x in r.json().get("query", {}).get("search", [])]


# ---------------------------------------------------------------- candidats 2027 (liste sourcée data.gouv.fr)
CANDIDATS_SECOURS = ["Jean-Luc Mélenchon", "Marine Le Pen", "Jordan Bardella", "Bruno Retailleau", "Édouard Philippe",
                     "Gabriel Attal", "Raphaël Glucksmann", "Marine Tondelier", "Fabien Roussel", "François Ruffin",
                     "Éric Zemmour", "Nicolas Dupont-Aignan", "Nathalie Arthaud", "Natacha Polony", "Clémentine Autain"]
_CANDIDATS = {"liste": None, "quand": 0.0}
CANDIDATS_URL = "https://www.data.gouv.fr/api/1/datasets/r/06237c53-76bd-4224-9805-418e125f0493"


def candidats_2027() -> list:
    """Candidats déclarés, en primaire ou pressentis, d'après le jeu de données « statuts sourcés » de data.gouv.fr
    (mis à jour régulièrement) ; liste de secours si le fichier est indisponible."""
    if _CANDIDATS["liste"] is not None and time.time() - _CANDIDATS["quand"] < 24 * 3600:
        return _CANDIDATS["liste"]
    liste = []
    try:
        data = httpx.get(CANDIDATS_URL, timeout=15, follow_redirects=True).json()
        lignes = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), [])
        for x in lignes:
            if not isinstance(x, dict):
                continue
            nom = next((str(x[k]) for k in x if k.lower() in ("nom", "name", "personnalite", "personnalité",
                                                               "candidat", "nom_complet")), "")
            statut = " ".join(str(x[k]) for k in x if "statut" in k.lower() or "status" in k.lower()).lower()
            if nom and not any(m in statut for m in ("renonc", "empêch", "empech", "retir")):
                liste.append(nom.strip())
    except Exception as e:
        print("candidats 2027 indisponibles :", str(e)[:120], flush=True)
    liste = list(dict.fromkeys(liste)) or CANDIDATS_SECOURS
    # les plus cités d'abord (recherches de positions limitées aux 8 premiers)
    prio = [n for n in CANDIDATS_SECOURS if n in liste]
    liste = prio + [n for n in liste if n not in prio]
    _CANDIDATS.update(liste=liste, quand=time.time())
    return liste


def web_search(query: str, n: int = 4) -> list:
    out, seen = [], set()
    for name, fn in (("gnews", search_gnews), ("bing", lambda q, n: sources.recherche(q, n)), ("wiki", search_wiki)):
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


PROMPT_EXTRACT = """Date du jour : {today}. Tu analyses une vidéo politique française publiée sur les réseaux sociaux.
Quand la vidéo donne une date sans l'année (« le 16 septembre »), prends la plus récente date passée.
Infos de publication : {meta}

Transcription :
\"\"\"{transcript}\"\"\"

Parcours la transcription EN ENTIER, du début à la fin (les vidéos-listes « numéro 1, numéro 2… » ont des
arguments jusqu'à la dernière phrase), et relève TOUTES les phrases-clés, en général 10 à 20 pour une vidéo
argumentée. Un chiffre ou un fait distinct = une phrase : « l'Allemagne a créé son salaire minimum en 2015 » et
« un institut annonçait 900 000 emplois menacés » sont DEUX faits. Garde la citation complète, avec le chiffre.
REGROUPE ENSUITE CES PHRASES EN ARGUMENTS : un argument = une idée que l'orateur défend, avec tous les faits qui
la soutiennent. Exemple : « l'Allemagne a créé son salaire minimum en 2015 », « un institut annonçait 900 000
emplois menacés » et « aucune baisse de l'emploi n'a été constatée » forment UN seul argument, « L'exemple
allemand du salaire minimum ». Vise 3 à 7 arguments pour une vidéo argumentée (jamais un argument par phrase) ;
donne le même titre d'argument, mot pour mot, à toutes les phrases qui en font partie.
Classe chacune :
- "fait" : affirmation vérifiable (chiffre, date, événement, citation, loi…)
- "opinion" : jugement, prédiction, lien de cause discutable, proposition ou valeur
- "hors_note" : liaison, appel à s'abonner…
RÈGLES DE CLASSEMENT (importantes) :
- Une phrase qui mélange fait et jugement doit être DÉCOUPÉE en phrases séparées : la partie vérifiable en
  "fait" (ex : « le programme du RN prévoit une préférence nationale »), la partie jugement en "opinion".
- Toute qualification morale ou politique est une "opinion", jamais un "fait" : « raciste », « fasciste »,
  « xénophobe », « d'extrême droite / d'extrême gauche » employé comme étiquette, « dangereux », « scandaleux »,
  « honteux », « mensonger » au sens large, « incompétent », « démocratique ». Ces jugements ne se vérifient
  pas comme un chiffre ou un vote et ne doivent recevoir aucune note.
- Reste un "fait" : un chiffre, une date, un vote, une loi, une citation exacte, une condamnation judiciaire,
  une mesure précise d'un programme.
- Quand l'orateur répond à quelqu'un (« X dit que… mais en réalité… »), garde la thèse de X dans "vise" : on
  vérifiera si les chiffres avancés la prouvent ou la réfutent vraiment.
Pour chaque fait et chaque opinion, écris une requête de recherche web courte et précise en français
(mots-clés, année, source probable) pour la vérifier. Remplace les pronoms par les vrais noms (« avec elle »
→ « Marine Le Pen », « leur programme » → « programme RN 2027 »).
Quand un fait contient PLUSIEURS points à vérifier, en particulier « aujourd'hui c'est X, avec eux ce serait Y »,
donne dans "requetes" une requête par point : une pour la règle actuelle (ex : « décote retraite 1,25 % par
trimestre manquant »), une pour la proposition (ex : « Marine Le Pen réforme retraites décote 5 % trimestre »).
"vote" : seulement si la phrase parle d'un vote (« ont voté contre », « s'est abstenu »). Une mesure de programme
ou une proposition n'est PAS un vote : mets alors "parlement": "aucun".
Identifie aussi la grande question politique de la vidéo, et l'orientation politique du message de la vidéo :
"gauche" s'il défend la gauche ou attaque la droite, "droite" s'il défend la droite ou attaque la gauche,
"centre" pour le camp présidentiel / centriste, "neutre" pour un contenu informatif équilibré. Tu classes le
message, pas la personne, et sans jugement de valeur.

Réponds uniquement en JSON :
{{"politique": true, "titre": "phrase la plus marquante, 8 à 20 mots", "orateur": "nom ou 'Voix non identifiée'",
"format": "ex : Analyse face caméra sur les sondages", "resume": "3 phrases",
"arguments": [{{"titre": "titre de l'argument, 4 à 8 mots", "these": "ce que l'orateur veut prouver avec, en une phrase"}}],
"phrases": [{{"citation": "...", "titre_court": "5 à 8 mots", "type": "fait|opinion|hors_note", "argument": "titre exact de son argument, ou vide pour une liaison", "requete": "...", "requetes": ["requête par point à vérifier, 1 à 3"],
  "genre": "pour une opinion seulement : Prévision|Lien de cause|Jugement|Proposition|Valeur",
  "personnes": ["Nom Prénom des personnalités ou partis dont parle la phrase, ex : Jordan Bardella, RN"],
  "vise": "si la phrase sert d'argument pour contredire ou appuyer une thèse précise, cette thèse en une phrase avec son auteur (ex : « Jordan Bardella : la quasi-totalité des violences de rue sont liées à l'immigration ») ; sinon vide",
  "vote": {{"parlement": "europeen|national|aucun", "sujet_en": "mots-clés EN ANGLAIS du titre officiel du vote, ex : women's health menstrual products", "date": "AAAA-MM-JJ ou vide"}}}}],
"question_principale": "question politique en une phrase",
"orientation": {{"bord": "gauche|centre|droite|neutre", "raison": "1 phrase factuelle : quel camp le message défend ou attaque"}},
"requete_positions": "requête pour trouver les positions des partis sur cette question"}}
Si la vidéo n'est pas politique : {{"politique": false, "resume": "..."}}"""

PROMPT_FAITS = """Tu es vérificateur de faits pour une application neutre de décryptage politique.
Date du jour : {today}. Vidéo : {meta}
Contexte (début de la transcription) : « {transcript} »

Affirmations factuelles à juger, chacune avec ses PREUVES numérotées :
- [M..] = mémoire de l'application (faits déjà vérifiés) ; [C..] = CORRECTION HUMAINE, prioritaire sur tout le reste
- [F..] = fact-check publié par un média ; [V..] = vote officiel nominatif (qui a voté quoi) ;
  [R..] = RAISON donnée publiquement par la personne ou le parti visé (sert UNIQUEMENT au champ "pourquoi", jamais au verdict) ;
  [O..] = source officielle ; [G..] = synthèse d'une recherche Google avec ses sources ; [W..] = article ou page web
- Un vote [V..] ne prouve une affirmation que s'il porte bien sur le même texte (sujet et date proches) ;
  sinon ignore-le.
- ATTENTION aux votes séparés : voter POUR l'ensemble d'un rapport n'empêche pas d'avoir voté CONTRE ou de
  s'être abstenu sur un paragraphe, un considérant ou un amendement précis. Une affirmation sur un vote
  « partiel » ne se juge qu'avec le vote séparé correspondant (paragraphe, amendement) ; sans lui : Invérifiable,
  jamais Faux. Le vote final sur l'ensemble ne contredit pas une affirmation sur un paragraphe.
{items}

Règles :
- Juge chaque affirmation UNIQUEMENT à partir de ses preuves. Barème strict : Exact = 9-10,
  Globalement exact = 7-8, Approximatif = 5-6, Trompeur = 3-4, Inexact = 0 (UNE SEULE note possible : 0). Si l'affirmation centrale est fausse (la source la contredit, ou le fait n'a jamais existé), c'est Inexact = 0, même si un fait voisin est vrai. Trompeur (3-4) = seulement si l'affirmation est en partie vraie mais présentée de façon biaisée. Ex : « ils ont interdit l'adoption » alors qu'elle n'a jamais été autorisée = Inexact 0,
  Invérifiable = note null.
- Tu DOIS recopier dans "preuve" un extrait mot pour mot (10 à 40 mots) d'UNE preuve qui justifie ton verdict,
  et donner son code dans "source". Si aucune preuve ne permet de trancher, verdict "Invérifiable", note null,
  preuve vide. N'invente jamais de chiffre, de date ou de citation.
- Si l'affirmation est un jugement de valeur ou une étiquette morale (« raciste », « fasciste », « honteux »,
  « dangereux »…) et non un fait vérifiable : verdict "Opinion", note null, preuve vide. Dans "explication",
  indique en 1 à 2 phrases que c'est un jugement débattu, et résume les positions des deux camps si les preuves
  le permettent. Ne juge jamais un jugement de valeur Exact ou Inexact.
- Une correction humaine [C..] ou un fact-check [F..] sur la même affirmation l'emporte.
- Une preuve [M..] (fait déjà vérifié par l'appli) contient l'extrait de la vraie source d'origine : recopie cet
  extrait dans "preuve" et donne le code [M..]. Dans "explication", cite la source d'origine (Insee, Cour des
  comptes…), jamais « des vérifications antérieures ».
- HORS SUJET : une preuve (même [C..] ou [M..]) qui parle d'un autre sujet que l'affirmation ne prouve rien.
  Ex : l'affirmation porte sur les recettes d'un programme, la preuve sur la hausse de la dette : ignore-la.
  Ne mets jamais Inexact parce qu'une preuve parle d'autre chose : sans preuve sur le même sujet, c'est Invérifiable.
- N'utilise comme preuve que des sources neutres et sérieuses : sites officiels, institutions, instituts statistiques,
  fact-checks, grands médias d'information. Un blog, un média militant ou le site d'un parti ne prouve rien.
- COHÉRENCE : relis ta preuve. Si la source dit le contraire de ton verdict (ex. un article intitulé « toutes les fois
  où X a voté contre Y » alors que tu dis Faux), ton verdict est incohérent : corrige-le ou mets Invérifiable.
- Une affirmation générale et floue (« X vote contre les droits des femmes ») mélange faits et jugement : ne la note
  Vrai ou Faux que si des votes précis la confirment ou la contredisent clairement ; sinon Approximatif ou Invérifiable.
- Une phrase imprécise mais globalement juste n'est pas fausse : note-la Approximatif ou Globalement exact.
- Tu notes l'exactitude des phrases, jamais la personne.
- Dans "explication", ne cite jamais les codes (M1, G6, V3…) : écris « la source », « le vote officiel », etc.
- "pourquoi" : si l'affirmation reproche un vote ou une action à une personne ou un parti, la raison que CETTE
  personne ou ce parti a donnée publiquement (utilise en priorité les preuves [R..] : compte rendu officiel de la
  séance, exposé de l'amendement). Cite ses mots entre guillemets avec le nom de l'orateur (« Selon Jean Dupont (RN),
  en séance : « … » »). N'attribue une intervention à un groupe que si tu es sûr de l'appartenance de l'orateur ;
  sinon cite seulement son nom. Si le groupe visé ne s'est pas exprimé dans le passage fourni, écris-le
  (« Le groupe X ne s'est pas exprimé en séance sur cet amendement. ») (ex : « Le RN dit que la hausse du SMIC pèserait sur les petites
  entreprises »), en 1 à 2 phrases, avec qui l'a dit, UNIQUEMENT si une preuve la rapporte. Sinon vide.
- "portee" : si l'affirmation est utilisée comme argument (indiqué par « Utilisé pour : … »), dis en 1 à 2 phrases
  si elle prouve VRAIMENT cette thèse, même quand le chiffre est exact. Repère les décalages : nationalité ≠ origine
  (les enfants d'immigrés français ne sont pas « étrangers »), étrangers ≠ immigrés, mis en cause ≠ condamnés,
  une ville ≠ la France, une année ≠ une tendance, corrélation ≠ cause, part ≠ nombre. Exemple : « Le chiffre est
  exact, mais il porte sur la nationalité et non sur l'origine : il ne permet ni de confirmer ni de réfuter la
  thèse sur l'immigration. » Applique la même exigence quel que soit le camp. Vide si la phrase n'est pas un argument.
- "portee_ok" : true si l'affirmation prouve bien ce qu'on lui fait dire, false s'il y a un décalage, null si sans objet.
- "portee_court" : si portee_ok est false, la raison du décalage en 10 mots maximum, simple et concrète
  (ex : « chiffre de 2013, pas valable aujourd'hui », « porte sur la nationalité, pas l'origine »). Sinon vide.
- "correction" : si le fait n'est pas exact, la vérité en 12 mots maximum, simple et directe
  (ex : « Il a voté pour, pas contre », « Le chômage est à 7,4 %, pas 10 % »). Vide si le fait est exact ou invérifiable.

- UN verdict par affirmation listée, ni plus ni moins, dans le même ordre. "index" = le numéro entre crochets de
  l'affirmation ; "citation" = ses 6 premiers mots recopiés tels quels. Chaque explication et chaque preuve doivent
  parler de CETTE affirmation : si la preuve porte sur un autre sujet (une autre affirmation de la liste), elle ne
  compte pas pour celle-ci.
- Faux (note 0) seulement si ta preuve, recopiée d'une source, contredit clairement l'affirmation. Sans une telle
  preuve, mets Invérifiable : on n'accuse jamais quelqu'un d'erreur sans le montrer.
- "argument" (en plus, une seule fois) : quand les affirmations listées font partie d'un même argument
  (« Argument : … — l'orateur veut prouver : … »), dis si, ENSEMBLE et en les supposant exactes, elles prouvent
  vraiment ce que l'orateur veut prouver. Cherche les décalages de comparaison : créer quelque chose ≠ l'augmenter
  (l'Allemagne a CRÉÉ un salaire minimum en partant de zéro, ce n'est pas une forte hausse d'un salaire minimum
  déjà élevé), un pays ≠ un autre (taille, niveau de départ, système), une époque ≠ aujourd'hui, un cas ≠ une
  règle générale, une prévision ratée ≠ la preuve de l'inverse. "portee_ok" : true, false (décalage), ou null.
  "portee_court" : OBLIGATOIRE si false, la raison concrète en 15 mots maximum, compréhensible sans rien d'autre
  (ex : « Création d'un salaire minimum à 8,50 €, pas une hausse : comparaison partielle »).
  "portee" : 1 à 3 phrases simples qui expliquent ce que l'argument prouve et ce qu'il ne prouve pas.
  Même exigence quel que soit le camp.
Réponds uniquement en JSON :
{{"argument": {{"portee_ok": null, "portee_court": "", "portee": ""}},
"faits": [{{"index": 0, "citation": "six premiers mots de l'affirmation", "verdict": "...", "note": 7, "explication": ["1 à 3 phrases claires"], "correction": "", "pourquoi": "", "portee": "", "portee_ok": null, "portee_court": "",
  "preuve": "extrait recopié mot pour mot", "source": "O2", "autres_sources": ["W3"]}}]}}"""

PROMPT_CONTEXTE = """Tu analyses une vidéo politique française pour une application neutre.
Date du jour : {today}. Transcription : « {transcript} »

Opinions repérées dans la vidéo (index entre crochets) :
{opinions}

Grande question de la vidéo : « {question} »
Candidats déclarés ou pressentis pour 2027 : {candidats}

Résultats de recherche (positions de responsables politiques), numérotés [P..] :
{positions}

Consignes (neutralité absolue, même exigence pour tous les camps) :
- "opinions" : pour chaque opinion, "genre" (Prévision, Lien de cause, Jugement, Proposition ou Valeur),
  "titre" (5 à 8 mots), la "question" de fond posée aux experts, "statut" ("Débat ouvert" ou "Large consensus"),
  et des arguments "pour" et "contre" tirés des résultats ou de faits connus et vérifiables (pas d'invention).
- "debat" : la proposition centrale défendue ou attaquée par la vidéo, sous forme de question oui/non courte
  (ex : « Appliquer le programme économique de La France insoumise ? »), et "position_video" : Pour, Contre
  ou Nuancé (ce que défend la vidéo).
- "positions" : UNIQUEMENT des personnes dont un résultat [P..] rapporte la position sur cette question.
  Pour chacune : "qui", "parti", "position" (Pour, Contre ou Nuancé, par rapport à la question du débat),
  "citation" recopiée MOT POUR MOT du résultat (10 à 35 mots), "source" (code P..). Pas de source = pas de ligne.
  Ne déduis jamais une position de l'étiquette d'un parti.
- "reponse" : l'objection la plus solide qu'on peut opposer à la thèse de la vidéo, en 1 à 3 phrases simples,
  formulée comme une réplique (« … »), avec "appui" (l'institution ou l'expert qui la soutient) et "source" (code
  P.. si un résultat la soutient, sinon vide). Une objection factuelle et sérieuse, jamais une attaque personnelle.
- "procedes" : 2 à 5 procédés de communication utilisés par la vidéo (ex : « Exemples d'autres pays »,
  « Question rhétorique de clôture », « Interpellation directe », « Chiffre choc sans contexte »), chacun avec
  "nom" (2 à 4 mots) et "exemple" (passage court de la transcription).
- "a_qui_sert" : à quoi sert la vidéo, en une phrase factuelle (ex : « La vidéo défend le programme économique
  de La France insoumise pour 2027. »).

Réponds uniquement en JSON :
{{"opinions": [{{"index": 5, "genre": "Prévision", "titre": "...", "question": "...", "statut": "Débat ouvert", "pour": ["..."], "contre": ["..."]}}],
"debat": {{"question": "...", "position_video": "Pour"}},
"positions": [{{"qui": "Nom", "parti": "...", "position": "Pour|Contre|Nuancé", "citation": "...", "source": "P2"}}],
"reponse": {{"texte": "...", "appui": "...", "source": "P3"}},
"procedes": [{{"nom": "...", "exemple": "..."}}],
"a_qui_sert": "..."}}"""


def court_detail(x) -> str:
    e = x.get("explication")
    t = (e[0] if isinstance(e, list) and e else str(e or "")).strip()
    t = re.sub(r"\s+", " ", t)
    return (t[:95].rsplit(" ", 1)[0] + "…") if len(t) > 95 else t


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
    from concurrent.futures import ThreadPoolExecutor
    t_scan = JOBS.get(jid, {}).get("created") or time.time()  # chrono depuis l'appui sur « partager »
    log(jid, f"chrono : vidéo récupérée à {int(time.time() - t_scan)} s")
    lien = meta.get("lien", "")
    transcript = None
    try:
        transcript = memoire.transcription(lien) if lien else None
    except Exception as e:
        log(jid, "cache transcription : " + str(e)[:150])
    if transcript:
        log(jid, "transcription reprise du cache")
    else:
        transcript = transcribe(video, jid)
        if lien and len(transcript) >= 15:
            try:
                memoire.transcription(lien, transcript)
            except Exception:
                pass
    if len(transcript) < 15:
        raise RuntimeError("Aucune parole détectée dans la vidéo.")
    meta_txt = json.dumps({k: v for k, v in meta.items() if v and k not in ("lien", "miniature")},
                          ensure_ascii=False)[:1500]

    log(jid, f"chrono : transcription prête à {int(time.time() - t_scan)} s")
    # même vidéo déjà scannée sous un autre lien (republiée par un autre compte) : on reprend le dernier résultat
    if not JOBS.get(jid, {}).get("refaire"):
        try:
            autre = memoire.video_similaire(transcript, memoire.cle_video(lien))
            sid = memoire.scan_recent(autre, jours=30) if autre else None
            if sid and memoire.scan(sid):
                log(jid, f"même vidéo déjà scannée ({autre}) : reprise du scan {sid}")
                return {"__reprise__": sid}
        except Exception as e:
            log(jid, "recherche de vidéo identique : " + str(e)[:150])
    set_job(jid, step="Repérage des affirmations", progress=30)
    partiel(jid, transcription=transcript[:600])
    base = llm_json(PROMPT_EXTRACT.format(today=time.strftime("%d/%m/%Y"), meta=meta_txt, transcript=transcript[:12000]),
                    jid, attendre=45, gros=True)
    nb = sum(1 for p in dicts(base.get("phrases")) if p.get("type") == "fait")
    if nb < max(2, len(transcript) // 450) and len(transcript) > 800 and base.get("politique") is not False:
        # extraction trop maigre pour une vidéo longue : on redemande une fois
        log(jid, f"seulement {nb} fait(s) repéré(s) : nouvel essai d'extraction")
        try:
            base2 = llm_json(PROMPT_EXTRACT.format(today=time.strftime("%d/%m/%Y"), meta=meta_txt,
                                                   transcript=transcript[:12000])
                             + "\n\nIMPORTANT : liste TOUTES les affirmations vérifiables de la vidéo "
                               "(chiffres, votes, dates, faits), en général entre 6 et 15.", jid, attendre=45, gros=True)
            if sum(1 for p in dicts(base2.get("phrases")) if p.get("type") == "fait") > nb:
                base = base2
        except Exception as e:
            log(jid, "2e extraction échouée : " + str(e)[:150])
    base["transcription"] = transcript
    if not isinstance(base.get("orientation"), dict):
        base["orientation"] = {"bord": str(base.get("orientation") or "neutre"), "raison": ""}
    if base.get("politique") is False:
        return base
    phrases = dicts(base.get("phrases"))[:24]
    orateur = base.get("orateur") or ""
    for p in phrases:
        p["personnes"] = strs(p.get("personnes"))
    # appels à s'abonner / commenter / partager, transitions : ni fait ni avis, on ne les montre pas
    phrases = [p for p in phrases if p.get("type") in ("fait", "opinion")]
    arguments = regrouper_arguments(dicts(base.get("arguments")), phrases)
    log(jid, f"{sum(1 for p in phrases if p.get('type') == 'fait')} faits regroupés en {len(arguments)} arguments")
    partiel(jid, titre=base.get("titre", ""), orateur=orateur,
            phrases=[{"titre": p.get("titre_court", ""), "type": p.get("type", ""), "etat": "attente"} for p in phrases])

    # ---- contexte (positions des camps et des candidats 2027, opinions, procédés, réponse possible) :
    # calculé en tâche de fond pendant la recherche des preuves et la notation des faits
    def calc_contexte():
        extra, lignes_p = {}, []
        try:
            question = base.get("question_principale") or ""
            courte = base.get("requete_positions") or question
            requetes = [courte, question + " position partis 2027"]
            # positions des principaux candidats 2027 : une recherche courte par candidat (en parallèle)
            requetes += [f"{nom} {courte}" for nom in candidats_2027()[:8]]
            with ThreadPoolExecutor(max_workers=6) as ex_p:
                res = list(ex_p.map(lambda q: (q, web_search(q, 3)), [q for q in requetes if q.strip()]))
            vus = set()
            for q, rs in res:
                for r in rs:
                    if r["url"] in vus:
                        continue
                    vus.add(r["url"])
                    code = f"P{len(extra) + 1}"
                    extra[code] = {**r, "texte": r.get("extrait", "")}
                    lignes_p.append(f"{code} : {r['titre']} — {r['extrait']}")
            ops = "\n".join(f"[{i}] « {p.get('citation', '')} »" for i, p in enumerate(phrases) if p.get("type") == "opinion")
            v_ = llm_json(PROMPT_CONTEXTE.format(today=time.strftime("%d/%m/%Y"), transcript=transcript[:6000],
                                                 opinions=ops or "(aucune)", question=question,
                                                 candidats=", ".join(candidats_2027()),
                                                 positions="\n".join(lignes_p[:40]) or "(aucun résultat)"), jid)
        except Exception as e:
            log(jid, "contexte échoué : " + str(e)[:200])
            v_ = {}
        return v_, extra
    ex_ctx = ThreadPoolExecutor(max_workers=1)
    fut_ctx = ex_ctx.submit(calc_contexte)

    # ---- preuves : mémoire d'abord, puis fact-checks, sources officielles, pages lues en entier
    set_job(jid, step="Mémoire, fact-checks et sources officielles", progress=40)
    pool, n_mem = {}, 0
    preuves_par = {}
    faits_idx = [i for i, p in enumerate(phrases) if p.get("type") == "fait"]
    fini = [0]

    # le texte européen dont parle la vidéo : chaque affirmation sera cherchée dans ses votes séparés
    rapport = None
    votes_ue = [p.get("vote") for p in phrases if isinstance(p.get("vote"), dict)
                and str(p["vote"].get("parlement", "")).startswith("europ")]
    if votes_ue or sources.EUROPE.search(transcript[:3000]):
        try:
            dates = [v.get("date") for v in votes_ue if v.get("date")]
            noms_v = list({n for p in phrases for n in (p.get("personnes") or [])})[:4]
            rapport = sources.rapport_principal([v.get("sujet_en", "") for v in votes_ue],
                                                max(set(dates), key=dates.count) if dates else "", noms_v)
            log(jid, f"texte européen principal : {(rapport or {}).get('reference')} du {(rapport or {}).get('date')}")
        except Exception as e:
            log(jid, "rapport principal : " + str(e)[:200])

    reprises = {}  # i -> fait de la mémoire repris tel quel

    def collecte(i):
        p = phrases[i]
        _maj_phrase(jid, i, etat="recherche", detail="Recherche dans la mémoire de l'appli…")
        noms = p["personnes"] + ([orateur] if "identifi" not in orateur.lower() else [])
        hits = []
        try:
            hits = memoire.chercher(noms, p.get("citation", "") + " " + p.get("titre_court", ""))
        except Exception as e:
            log(jid, "mémoire indisponible : " + str(e)[:200])
        pr = []
        for h in hits:
            pr.append({"titre": (h["sources"] or [{}])[0].get("titre", "Mémoire"),
                       "url": (h["sources"] or [{}])[0].get("url", ""), "memoire": h["sources"],
                       "type": "correction" if h.get("origine") in ("correction", "verifie") else "memoire",
                       "texte": f"Déjà vérifié le {h['date']} : « {h['affirmation']} » → {h['verdict']} ({h['note']}/10). "
                                f"{h.get('preuve') or ' '.join(h['explication'])}"})
        vote = p.get("vote") if isinstance(p.get("vote"), dict) else {}
        # un vote se revérifie toujours sur les données officielles (la mémoire peut confondre vote final et vote séparé)
        parle_vote = str(vote.get("parlement", "")).startswith(("europ", "nation"))
        if parle_vote:  # la mémoire ne sert pas de preuve pour un vote, sauf correction humaine
            hits = [h for h in hits if h.get("origine") in ("correction", "verifie")]
            pr = [x for x in pr if x["type"] == "correction"]
        texte_p = p.get("citation", "") + " " + p.get("titre_court", "")
        # la mémoire ne remplace la recherche que si elle parle vraiment de la même chose
        forte = any(h.get("origine") in ("correction", "verifie") and memoire_proche(h, texte_p, 0.45) for h in hits) or (
            any(h.get("preuve") and memoire_proche(h, texte_p) for h in hits) and not parle_vote)
        # fait déjà vérifié qui dit la même chose, avec sa preuve d'origine et sa source : on le reprend tel quel
        # (pas d'IA, pas d'attente). Sauf si la phrase sert d'argument à une thèse : il faut alors juger la portée.
        if not str(p.get("vise") or "").strip():
            # faits vérifiés à la main d'abord ; un « Faux » laissé par l'IA n'est jamais recopié sans être rejugé
            for h in sorted(hits, key=lambda h: h.get("origine") not in ("correction", "verifie")):
                if h.get("origine") not in ("correction", "verifie") and (h.get("note") is not None and h["note"] <= 2):
                    continue
                proche_ = memoire_proche(h, texte_p, 0.6 if h.get("origine") in ("correction", "verifie") else 0.75)
                a_source = h.get("preuve") and any(s_.get("url") for s_ in (h.get("sources") or []))
                if proche_ and a_source and h.get("note") is not None and (
                        not parle_vote or h.get("origine") in ("correction", "verifie")):
                    reprises[i] = h
                    break
        if i in reprises:
            _maj_phrase(jid, i, detail="Déjà vérifié avec sa source : on reprend le résultat")
            return i, pr, len(hits)
        if forte:
            _maj_phrase(jid, i, detail="Déjà vérifié : on réutilise la mémoire (sans Google)")
        if not forte:
            _maj_phrase(jid, i, detail=("Déjà vu en mémoire, " if hits else "") + "recherche dans les données officielles…")
            try:
                officiel.verifier_fraicheur(str(vote.get("date") or ""))
            except Exception:
                pass
            try:  # base officielle : scrutins de l'Assemblée et discours publics
                pr += officiel.preuves(p.get("citation", ""), p.get("requete", ""), noms, vote=vote)
            except Exception as e:
                log(jid, "base : " + str(e)[:200])
            ue = rapport if (rapport and (str(vote.get("parlement", "")).startswith("europ")
                                          or re.search(r"vot|abst|contre|pour", p.get("citation", ""), re.I))) else None
            _maj_phrase(jid, i, detail="Fact-checks et pages web (AFP, Décodeurs…)")
            pr += sources.preuves(p.get("citation", ""), p.get("requete", ""), noms, vote=vote, rapport=ue)
            # une recherche par point à vérifier (« aujourd'hui X » / « avec eux Y ») : sinon l'un des deux manque
            autres_q = [q for q in strs(p.get("requetes")) if q.strip() and q.strip() != p.get("requete", "").strip()][:2]
            if autres_q:
                _maj_phrase(jid, i, detail="Recherche de chaque point de l'affirmation…")
                vus_u = {x.get("url") for x in pr}
                for q in autres_q:
                    try:
                        for x in sources.preuves(q, q, noms, max_pages=2, factcheck=False):
                            if x.get("url") not in vus_u:
                                vus_u.add(x.get("url"))
                                pr.append(x)
                    except Exception as e:
                        log(jid, "recherche par point : " + str(e)[:120])
            # pas de vote, fact-check ni source officielle : recherche Google (quota gratuit mensuel)
            # (sauf fact-check publié : les scrutins trouvés par mots-clés ne suffisent pas toujours)
            if not any(x["type"] == "factcheck" for x in pr):
                _maj_phrase(jid, i, detail="Recherche Google en cours…")
                cit_g = p.get("citation", "")
                if strs(p.get("requetes")):
                    cit_g += " (points à vérifier : " + " ; ".join(strs(p.get("requetes"))[:3]) + ")"
                pr = pr + sources.recherche_google(cit_g, noms, compteur=memoire.compter)
        pr = [x for x in pr if sources.url_utile(x.get("url", ""))]
        try:  # la raison que la personne visée a donnée (pour ne pas laisser un reproche sans l'explication)
            _maj_phrase(jid, i, detail="Recherche de l'explication donnée par la personne visée…")
            scr = [x["url"] for x in pr if x.get("type") == "vote" and "assemblee-nationale.fr" in x.get("url", "")
                   and "/scrutins/" in x.get("url", "")][:2]
            for u in scr:  # le débat officiel en séance juste avant le vote (comptes rendus de l'Assemblée)
                _maj_phrase(jid, i, detail="Lecture du compte rendu officiel de la séance…")
                pr += sources.debat_scrutin(u, p.get("citation", ""))
            pr += sources.raisons(p.get("citation", ""), p.get("requete", ""), p["personnes"])
        except Exception as e:
            log(jid, "raisons : " + str(e)[:150])
        tv = [x["titre"][:70] for x in pr if x["type"] == "vote"][:4]
        if vote or tv:
            log(jid, f"fait {i} vote={vote} -> {tv}")
        with LOCK:
            fini[0] += 1
            JOBS.get(jid, {})["progress"] = 40 + int(35 * fini[0] / max(1, len(faits_idx)))
        if hits:
            _maj_phrase(jid, i, etat="memoire", verdict=hits[0]["verdict"], note=hits[0]["note"],
                        detail=f"{len(pr)} source(s) dont la mémoire : en attente du verdict")
        else:
            nb_off = sum(1 for x in pr if x["type"] in ("officiel", "factcheck", "vote"))
            _maj_phrase(jid, i, etat="sources", sources=len(pr), officielles=nb_off,
                        detail=f"{len(pr)} source(s) trouvée(s)" + (f" dont {nb_off} officielle(s)" if nb_off else "") + " : en attente du verdict",
                        factcheck=next((x["texte"].split("Verdict du fact-checkeur : ")[-1].split(".")[0]
                                        for x in pr if x["type"] == "factcheck"), None))
        return i, pr, len(hits)

    # recherche des preuves en parallèle, bornée à 65 s : un fait trop long à documenter part avec ce qu'on a
    from concurrent.futures import wait as _attendre
    ex_c = ThreadPoolExecutor(max_workers=8)
    futs = {ex_c.submit(collecte, i): i for i in faits_idx}
    finis, en_retard = _attendre(futs, timeout=65)
    for f_ in finis:
        try:
            i, pr, nh = f_.result()
            preuves_par[i] = pr
            n_mem += nh
        except Exception as e:
            log(jid, "collecte : " + str(e)[:150])
    for f_ in en_retard:
        preuves_par.setdefault(futs[f_], [])
        _maj_phrase(jid, futs[f_], detail="Recherche trop longue : on juge avec ce qu'on a")
    if en_retard:
        log(jid, f"{len(en_retard)} fait(s) : recherche coupée à 50 s")
    ex_c.shutdown(wait=False)
    for i, p in enumerate(phrases):
        if p.get("type") != "fait":
            _maj_phrase(jid, i, etat="ignoree" if p.get("type") == "hors_note" else "attente")
    from collections import Counter
    types = Counter(pv.get("type") for v in preuves_par.values() for pv in v)
    log(jid, f"preuves : {dict(types)} ; erreurs : {sources.ERRORS[-4:]}")
    sources.ERRORS.clear()

    prefixe = {"memoire": "M", "correction": "C", "factcheck": "F", "vote": "V", "officiel": "O", "google": "G", "web": "W", "raison": "R"}
    lignes = {}
    for i in faits_idx:
        txt = f"[{i}] « {phrases[i].get('citation', '')} »"
        a_ = arguments.get(phrases[i].get("argument"))
        if a_:
            txt += f"\n   Argument : {a_['titre']} — l'orateur veut prouver : {a_.get('these') or '?'}"
        if str(phrases[i].get("vise") or "").strip():
            txt += f"\n   Utilisé pour : {str(phrases[i]['vise']).strip()[:300]}"
        for pv in preuves_par.get(i, []):
            code = prefixe.get(pv.get("type"), "W") + str(len(pool) + 1)
            pool[code] = pv
            txt += f"\n   {code} ({sources.domaine(pv.get('url', '')) or 'mémoire'}) : {pv['titre'][:120]} — {pv['texte'][:1600 if pv.get('type') == 'vote' else 900]}"
        if not preuves_par.get(i):
            txt += "\n   (aucune preuve trouvée)"
        lignes[i] = txt


    # ---- verdicts, par paquets de 3 affirmations (prompts courts = plus fiables, quotas respectés)
    log(jid, f"chrono : preuves réunies à {int(time.time() - t_scan)} s")
    set_job(jid, step="Vérification et notation des faits", progress=78)
    verdicts = {}
    for i, h in reprises.items():
        code_m = next((c for c, pv in pool.items() if pv.get("type") in ("memoire", "correction")
                       and h["affirmation"] in pv.get("texte", "") and pv in preuves_par.get(i, [])), None)
        if code_m:
            verdicts[i] = {"verdict": h["verdict"], "note": h["note"], "explication": h.get("explication") or [],
                           "preuve": h["preuve"], "source": code_m, "reprise": True}
            _maj_phrase(jid, i, etat="verdict", verdict=libelle(h["verdict"]), note=h["note"],
                        detail="Déjà vérifié : résultat et source repris")
    a_juger = [i for i in faits_idx if i not in verdicts]
    log(jid, f"{len(faits_idx) - len(a_juger)} fait(s) repris de la mémoire, {len(a_juger)} à juger par l'IA")
    paquets = []
    for aid in dict.fromkeys(phrases[i].get("argument") for i in a_juger):
        groupe = [i for i in a_juger if phrases[i].get("argument") == aid]
        paquets += [groupe[k:k + 4] for k in range(0, len(groupe), 4)]
    echec_ia = set()  # faits que l'IA n'a pas pu analyser (quota, panne)

    limite = {"fin": None}  # heure limite des passes de rattrapage (pour qu'un scan ne dure jamais 15 min)

    def juger(paquets, attendre=0):
        # les paquets partent en parallèle (3 à la fois) : c'était l'étape la plus longue quand ils passaient un par un
        with ThreadPoolExecutor(max_workers=3) as ex_j:
            list(ex_j.map(lambda np_: juger_un(np_[0], np_[1], len(paquets), attendre), enumerate(paquets)))

    def juger_un(n, paquet, total, attendre):
        if True:
            if limite["fin"] is not None:
                reste = limite["fin"] - time.time()
                if reste <= 5:
                    log(jid, f"rattrapage arrêté (temps max atteint) : paquet {n + 1}/{total} non rejugé")
                    return
                attendre = max(0, min(attendre, int(reste)))
            for i_ in paquet:
                _maj_phrase(jid, i_, etat="analyse", detail="Lecture des preuves et notation…")
            try:
                v = llm_json(PROMPT_FAITS.format(today=time.strftime("%d/%m/%Y"), meta=meta_txt,
                                                 transcript=transcript[:2500],
                                                 items="\n\n".join(lignes[i] for i in paquet)), jid, attendre=attendre)
                recus = dicts(v.get("faits"))
                arg_v = v.get("argument") if isinstance(v.get("argument"), dict) else {}
                aid = phrases[paquet[0]].get("argument")
                if aid in arguments and arg_v and all(phrases[i_].get("argument") == aid for i_ in paquet):
                    po = arg_v.get("portee_ok")
                    arguments[aid].update(portee_ok=po if isinstance(po, bool) else None,
                                          portee=str(arg_v.get("portee") or "").strip()[:500],
                                          portee_court=str(arg_v.get("portee_court") or "").strip()[:110])
                attribues = associer_verdicts(recus, paquet, phrases)
                if len(recus) != len(paquet):
                    log(jid, f"paquet {n + 1} : {len(recus)} réponses pour {len(paquet)} faits, "
                             f"{len(attribues)} rattachées avec certitude")
                for i, x in attribues.items():
                    if True:
                        verdicts[i] = x
                        echec_ia.discard(i)
                        vb = str(x.get("verdict") or "")
                        if vb.lower().startswith("invérifiable"):
                            _maj_phrase(jid, i, etat="verdict", verdict="Invérifiable", note=None,
                                        detail="Aucune preuve suffisante trouvée")
                        else:
                            _maj_phrase(jid, i, etat="verdict", verdict=libelle(vb),
                                        note=calibrer(vb, as_int(x.get("note"))),
                                        detail=court_detail(x))
                log(jid, f"paquet {n + 1}/{total} : {len(recus)} verdicts reçus pour {len(paquet)} faits")
                oublies = [i_ for i_ in paquet if i_ not in attribues]
                if oublies and len(paquet) > 1 and limite["fin"] is None:
                    for k in range(0, len(oublies), 2):
                        juger_un(n, oublies[k:k + 2], total, attendre)
            except Exception as e:
                log(jid, "verdict paquet échoué : " + str(e)[:300])
                for i_ in paquet:
                    if i_ not in verdicts:
                        echec_ia.add(i_)

    juger(paquets)
    set_job(jid, progress=88)
    log(jid, f"chrono : verdicts principaux à {int(time.time() - t_scan)} s")
    limite["fin"] = time.time() + 70  # au plus 70 s de rattrapage (avant : 40 s, trop court, d'où des « invérifiables »)

    # ---- l'IA a parfois oublié des faits (ex : 1 verdict reçu pour 3) ou conclu « invérifiable » malgré des preuves :
    # on rejuge ces faits un par un (prompt court), sans jamais écraser un verdict déjà valable
    def invalide(i):
        v = verdicts.get(i)
        return not v or str(v.get("verdict", "")).lower().startswith("invérifiable")
    a_rejuger = [i for i in faits_idx if invalide(i) and any(
        pv.get("type") in ("officiel", "vote", "factcheck", "google", "web", "correction") for pv in preuves_par.get(i, []))][:6]
    if a_rejuger:
        anciens = {i: verdicts.get(i) for i in a_rejuger}
        for i in a_rejuger:
            verdicts.pop(i, None)
        juger([a_rejuger[k:k + 3] for k in range(0, len(a_rejuger), 3)], attendre=30)
        for i in a_rejuger:
            if invalide(i):
                if anciens[i]:
                    verdicts[i] = anciens[i]
                else:
                    verdicts.pop(i, None)
        log(jid, f"re-jugement individuel : {sum(1 for i in a_rejuger if not invalide(i))}/{len(a_rejuger)} faits tranchés")

    # ---- 2e passe : chaque fait resté invérifiable a droit à une recherche Google, puis on rejuge
    restants = [i for i in faits_idx if not verdicts.get(i) or
                str(verdicts[i].get("verdict", "")).lower().startswith("invérifiable")]
    restants = [i for i in restants if not any(pv.get("type") == "google" for pv in preuves_par.get(i, []))]
    if restants and sources.GOOGLE_KEY:
        set_job(jid, step="Recherche Google pour les faits encore invérifiables", progress=88)

        def cherche_g(i):
            p = phrases[i]
            noms = p.get("personnes", []) + ([orateur] if "identifi" not in orateur.lower() else [])
            return i, sources.recherche_google(p.get("citation", ""), noms, compteur=memoire.compter)
        with ThreadPoolExecutor(max_workers=4) as ex:
            trouves = [(i, g) for i, g in ex.map(cherche_g, restants[:8]) if g]
        for i, g in trouves:
            preuves_par.setdefault(i, [])
            for pv in g:
                code = "G" + str(len(pool) + 1)
                pool[code] = pv
                preuves_par[i].append(pv)
                lignes[i] = lignes[i].replace("\n   (aucune preuve trouvée)", "") + \
                    f"\n   {code} (recherche Google) : {pv['titre'][:120]} — {pv['texte'][:1400]}"
        log(jid, f"2e passe Google : {len(trouves)}/{len(restants)} faits avec de nouvelles preuves")
        if trouves:
            ids = [i for i, _ in trouves]
            # des preuves viennent d'être trouvées : on les juge toujours (avant, la limite de temps les jetait)
            limite["fin"] = max(limite["fin"], time.time() + 40)
            juger([ids[k:k + 3] for k in range(0, len(ids), 3)], attendre=20)
    # ---- dernier recours gratuit : « chasse » (3 formulations, 2 moteurs, plus de pages) pour les faits encore sans verdict
    encore = [i for i in faits_idx if invalide(i)][:5]
    if encore and time.time() > limite["fin"] - 30:
        log(jid, f"chasse sautée (temps max atteint) : {len(encore)} faits restent sans verdict")
        encore = []
    if encore:
        set_job(jid, step="Recherche approfondie des faits encore sans verdict", progress=89)
        for i in encore:
            _maj_phrase(jid, i, etat="recherche", detail="Recherche approfondie (plusieurs formulations)…")

        def chasse_i(i):
            p = phrases[i]
            noms = p.get("personnes", []) + ([orateur] if "identifi" not in orateur.lower() else [])
            try:
                return i, sources.chasse(p.get("citation", ""), noms)
            except Exception as e:
                log(jid, "chasse : " + str(e)[:150])
                return i, []
        with ThreadPoolExecutor(max_workers=2) as ex:
            trouves2 = [(i, g) for i, g in ex.map(chasse_i, encore) if g]
        for i, g in trouves2:
            preuves_par.setdefault(i, [])
            for pv in g:
                code = ("O" if pv.get("type") == "officiel" else "W") + str(len(pool) + 1)
                pool[code] = pv
                preuves_par[i].append(pv)
                lignes[i] = lignes[i].replace("\n   (aucune preuve trouvée)", "") + \
                    f"\n   {code} ({sources.domaine(pv.get('url', ''))}) : {pv['titre'][:120]} — {pv['texte'][:1200]}"
        log(jid, f"chasse : {len(trouves2)}/{len(encore)} faits avec de nouvelles pages ; erreurs : {sources.ERRORS[-4:]}")
        sources.ERRORS.clear()
        if trouves2:
            anc = {i: verdicts.get(i) for i, _ in trouves2}
            for i, _ in trouves2:
                verdicts.pop(i, None)
            ids2 = [i for i, _ in trouves2]
            juger([ids2[k:k + 3] for k in range(0, len(ids2), 3)], attendre=30)
            for i, _ in trouves2:
                if invalide(i):
                    if anc[i]:
                        verdicts[i] = anc[i]
                    else:
                        verdicts.pop(i, None)
            log(jid, f"chasse : {sum(1 for i, _ in trouves2 if not invalide(i))} faits enfin tranchés")
        for i in encore:
            if invalide(i):
                _maj_phrase(jid, i, etat="verdict", verdict="Invérifiable", note=None, detail="Aucune preuve suffisante trouvée")
    set_job(jid, progress=90)

    def src(codes):
        out = []
        for c in codes or []:
            c = str(c).strip("[] ")
            if c not in pool:
                continue
            for s0 in pool[c].get("memoire") or pool[c].get("liens") or [{"titre": pool[c]["titre"], "url": pool[c].get("url", "")}]:
                if s0.get("url") and s0 not in out and sources.url_utile(s0["url"]):
                    out.append({"titre": s0.get("titre", ""), "url": s0["url"]})
        return out

    def raison_inverif(i, x):
        """Pourquoi ce « ? » : pas cherché (IA indisponible), rien trouvé, ou trouvé sans pouvoir trancher."""
        prs = preuves_par.get(i, [])
        lus = [pv for pv in prs if pv.get("type") != "raison"]
        noms = sorted({sources.domaine(pv.get("url", "")) for pv in lus if pv.get("url")})[:4]
        if not x and i in echec_ia:
            return {"code": "non_analyse", "titre": "Pas pu être analysé",
                    "texte": f"{len(lus)} source(s) trouvée(s), mais l'IA qui lit les preuves était indisponible "
                             "(quota gratuit atteint). Ce n'est pas un manque d'information : relance la recherche plus tard."}
        if not lus:
            return {"code": "rien_trouve", "titre": "Aucune source trouvée",
                    "texte": "Les recherches (sources officielles, fact-checks, web, Google) n'ont renvoyé aucune page "
                             "sur cette affirmation. Elle est peut-être trop vague, trop récente, ou mal transcrite."}
        if not x:
            return {"code": "non_analyse", "titre": "Pas pu être analysé",
                    "texte": f"{len(lus)} source(s) trouvée(s), mais l'IA n'a pas rendu de verdict pour ce fait. Relance la recherche."}
        return {"code": "pas_tranche", "titre": "Sources trouvées, mais pas assez précises",
                "texte": f"{len(lus)} source(s) lue(s)" + (f" ({', '.join(noms)})" if noms else "") +
                         " : aucune ne confirme ni ne contredit précisément ce chiffre ou ce fait."}

    for i in faits_idx:
        p, x = phrases[i], verdicts.get(i)
        if not x:
            r_ = raison_inverif(i, None)
            p.update(note=None, verdict="Invérifiable", explication=[r_["texte"]], raison_inverifiable=r_,
                     sources=[{"titre": pv.get("titre", ""), "url": pv["url"]} for pv in preuves_par.get(i, [])
                              if pv.get("url") and pv.get("type") != "raison"][:4])
            continue
        code = str(x.get("source") or "").strip("[] ")
        preuve = str(x.get("preuve") or "").strip()
        texte_src = pool.get(code, {}).get("texte", "")
        ok = bool(preuve) and sources.preuve_trouvee(preuve, [texte_src] + [pv["texte"] for pv in preuves_par.get(i, [])])
        verdict = str(x.get("verdict") or "")
        note = as_int(x.get("note"))
        if not ok and (verdict.lower().startswith(("faux", "erron", "inexact")) or (note is not None and note <= 2)):
            # « Faux » sans extrait de source qui le montre : on n'accuse pas sans preuve
            r_ = raison_inverif(i, x)
            p.update(note=None, verdict="Invérifiable", explication=[r_["texte"]], raison_inverifiable=r_,
                     sources=src([code] + strs(x.get("autres_sources"))))
            log(jid, f"fait {i} : « Faux » sans preuve recopiée, ramené à Invérifiable")
            continue
        if not ok and not verdict.lower().startswith("invérifiable"):
            # verdict sans preuve recopiée d'une source : on ne le présente pas comme établi
            p["sans_preuve"] = True
        def sans_codes(t):  # les codes internes (G6, V12…) ne veulent rien dire pour l'utilisateur
            t = re.sub(r"\s*[\[(]\s*[MCFVOGWPR]\d+(?:\s*,\s*[MCFVOGWPR]\d+)*\s*[\])]", "", t)
            t = re.sub(r"\b(?:la |les )?preuves? [MCFVOGWPR]\d+\b", "la source", t, flags=re.I)
            return re.sub(r"\b[MCFVOGWPR]\d+\b", "la source", t)
        p.update(note=note, verdict=verdict, explication=[sans_codes(e) for e in strs(x.get("explication"))],
                 correction=str(x.get("correction") or "").strip()[:140],
                 pourquoi=str(x.get("pourquoi") or "").strip()[:700],
                 portee=sans_codes(str(x.get("portee") or "").strip())[:500],
                 portee_ok=x.get("portee_ok") if isinstance(x.get("portee_ok"), bool) else None,
                 portee_court=(sans_codes(str(x.get("portee_court") or "").strip())
                               or (court_phrase(sans_codes(str(x.get("portee") or "")), 100) if x.get("portee_ok") is False else ""))[:110],
                 preuve=preuve if ok else "", preuve_source=(src([code]) or [None])[0] if ok else None,
                 sources=src([code] + strs(x.get("autres_sources"))),
                 type_source=pool.get(code, {}).get("type", ""))
        if verdict.lower().startswith("invérifiable"):
            p["raison_inverifiable"] = raison_inverif(i, x)

    base["arguments"] = list(arguments.values())
    non_faits = [i for i in faits_idx if not verdicts.get(i) and i in echec_ia]
    if non_faits or len(faits_idx) < max(2, len(transcript) // 900):
        base["incomplet"] = {
            "faits_non_analyses": len(non_faits),
            "texte": ("L'IA gratuite était saturée pendant ce scan : "
                      + (f"{len(non_faits)} info(s) n'ont pas pu être vérifiées. " if non_faits else "")
                      + ("Peu d'affirmations ont été repérées pour une vidéo aussi longue. " if len(faits_idx) < max(2, len(transcript) // 900) else "")
                      + "Ce résultat est partiel : relance le scan dans quelques minutes.")}
        log(jid, "scan incomplet : " + base["incomplet"]["texte"] + " | refus : " + " ; ".join(f"{k}={v[:70]}" for k, v in list(QUOTA_INFO.items())[-4:]))

    # ---- opinions, autres camps, candidats 2027
    set_job(jid, step="Positions des autres camps", progress=90)
    try:
        v, extra_ctx = fut_ctx.result(timeout=30)
        pool.update(extra_ctx)
    except Exception as e:
        log(jid, "contexte trop long ou échoué : " + str(e)[:200])
        v = {}
    ex_ctx.shutdown(wait=False)
    log(jid, f"chrono : scan terminé à {int(time.time() - t_scan)} s")
    opinions = []
    for o in dicts(v.get("opinions")):
        i = as_int(o.get("index"))
        idee = phrases[i].get("citation", "") if isinstance(i, int) and 0 <= i < len(phrases) else o.get("idee", "")
        if not idee:
            continue
        genre = str(o.get("genre") or (phrases[i].get("genre") if isinstance(i, int) and 0 <= i < len(phrases) else "") or "")
        opinions.append({"idee": idee, "titre": str(o.get("titre") or "")[:80], "genre": genre[:20],
                         "question": o.get("question", ""), "statut": o.get("statut", "Débat ouvert"),
                         "pour": strs(o.get("pour")), "contre": strs(o.get("contre")), "sources": []})
    deja = {o["idee"] for o in opinions}
    for p_ in phrases:  # opinions repérées mais oubliées par le contexte : on les montre quand même
        if p_.get("type") == "opinion" and p_.get("citation") and p_["citation"] not in deja:
            opinions.append({"idee": p_["citation"], "titre": p_.get("titre_court", ""), "genre": str(p_.get("genre") or ""),
                             "question": "", "statut": "Débat ouvert", "pour": [], "contre": [], "sources": []})
    # positions : seulement celles dont la citation figure vraiment dans la source (sinon on n'affiche rien)
    debat = v.get("debat") if isinstance(v.get("debat"), dict) else {}
    positions, vus_qui = [], set()
    for p_ in dicts(v.get("positions")):
        code = str(p_.get("source") or "").strip("[] ")
        cit = str(p_.get("citation") or "").strip()
        qui = str(p_.get("qui") or "").strip()
        if not qui or qui.lower() in vus_qui or code not in pool or not cit:
            continue
        if not sources.preuve_trouvee(cit, [pool[code].get("texte", ""), pool[code].get("titre", "")]):
            log(jid, f"position écartée (citation introuvable dans la source) : {qui}")
            continue
        vus_qui.add(qui.lower())
        pos = str(p_.get("position") or "").strip().capitalize()
        positions.append({"qui": qui, "parti": str(p_.get("parti") or ""), "position": pos if pos in ("Pour", "Contre", "Nuancé") else "Nuancé",
                          "citation": cit[:300], "source": (src([code]) or [None])[0]})
    q_debat = str(debat.get("question") or base.get("question_principale") or "")
    camps = [{"question": q_debat, "position_video": str(debat.get("position_video") or ""),
              "positions": positions}] if (positions or q_debat) else []
    # candidats 2027 : ceux qui ont une position sourcée, puis la liste de ceux sans prise de position trouvée
    noms_c = candidats_2027()
    def _norm(n):
        return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode().lower())
    cands = []
    for nom in noms_c:
        nn = _norm(nom)
        pos_c = next((p_ for p_ in positions if _norm(p_["qui"]) == nn or (len(nn) > 6 and nn in _norm(p_["qui"]))), None)
        if pos_c:
            cands.append({"nom": nom, "parti": pos_c["parti"], "position": pos_c["position"],
                          "resume": pos_c["citation"], "source": pos_c["source"]})
    sans_position = [n for n in noms_c if n not in {c["nom"] for c in cands}]
    rep = v.get("reponse") if isinstance(v.get("reponse"), dict) else {}
    reponse_ = None
    if str(rep.get("texte") or "").strip():
        code_r = str(rep.get("source") or "").strip("[] ")
        reponse_ = {"texte": str(rep["texte"]).strip()[:500], "appui": str(rep.get("appui") or "")[:150],
                    "source": (src([code_r]) or [None])[0] if code_r in pool else None}
    log(jid, f"contexte : {len(dicts(v.get('opinions')))} opinions, {len(dicts(v.get('positions')))} positions, "
             f"réponse={'oui' if reponse_ else 'non'}, {len(dicts(v.get('procedes')))} procédés")
    if not reponse_:
        reponse_ = reponse_de_secours(phrases, arguments)
    procedes = [{"nom": str(x.get("nom") or "")[:40], "exemple": str(x.get("exemple") or "")[:200]}
                for x in dicts(v.get("procedes")) if x.get("nom")][:5]

    notes = [(phrases[i].get("note"), i) for i in faits_idx if phrases[i].get("note") is not None]
    a_verifier = None
    if notes:
        n0, i0 = min(notes)
        if n0 <= 6:
            a_verifier = {"titre": phrases[i0].get("titre_court", ""), "note": n0,
                          "resume": " ".join(phrases[i0].get("explication", []))[:200]}
    base.update(phrases=phrases, opinions=opinions, autres_camps=camps,
                candidats_2027=cands, candidats_sans_position=sans_position,
                reponse=reponse_, procedes=procedes, a_qui_sert=str(v.get("a_qui_sert") or "")[:300],
                a_verifier=a_verifier,
                sources_web=[{"titre": r["titre"], "url": r["url"]} for r in pool.values() if r.get("url")],
                memoire={"retrouves": n_mem},
                preuves={"google": sum(1 for r in pool.values() if r.get("type") == "google"),
                         "officielles": sum(1 for r in pool.values() if r.get("type") in ("officiel", "vote")),
                         "factchecks": sum(1 for r in pool.values() if r.get("type") == "factcheck"),
                         "pages": sum(1 for r in pool.values() if r.get("type") == "web")})
    with LOCK:
        base["modeles"] = list(dict.fromkeys(JOBS.get(jid, {}).get("modeles", [])))
    return base


def memoire_proche(h: dict, texte: str, seuil: float = 0.7) -> bool:
    """Le fait en mémoire dit-il (presque) la même chose que l'affirmation ? Sinon on cherche quand même ailleurs."""
    m1, m2 = sources.mots(texte), sources.mots(h.get("affirmation", ""))
    return bool(m1) and len(m1 & m2) / len(m1) >= seuil


def verifier_info(texte: str, jid: str) -> dict:
    """Fact Check d'une seule affirmation (sans vidéo) : mémoire, sources officielles, web, Google, puis verdict."""
    texte = re.sub(r"\s+", " ", texte or "").strip()[:600]
    set_job(jid, status="running", step="Recherche dans la mémoire de l'appli", progress=10)
    pr = []
    hits = []
    try:
        hits = memoire.chercher([], texte)
    except Exception as e:
        log(jid, "mémoire : " + str(e)[:150])
    for h in hits:
        pr.append({"titre": (h["sources"] or [{}])[0].get("titre", "Mémoire"),
                   "url": (h["sources"] or [{}])[0].get("url", ""), "memoire": h["sources"],
                   "type": "correction" if h.get("origine") in ("correction", "verifie") else "memoire",
                   "texte": f"Déjà vérifié le {h['date']} : « {h['affirmation']} » → {h['verdict']} ({h['note']}/10). "
                            f"{h.get('preuve') or ' '.join(h['explication'])}"})
    forte = any(h.get("origine") in ("correction", "verifie") or (h.get("preuve") and memoire_proche(h, texte)) for h in hits)
    if forte:
        set_job(jid, step="Déjà vérifié : on réutilise la mémoire", progress=45)
    else:
        set_job(jid, step="Données officielles (Assemblée, Insee…)", progress=25)
        try:
            pr += officiel.preuves(texte, texte, [], vote={})
        except Exception as e:
            log(jid, "base : " + str(e)[:150])
        set_job(jid, step="Fact-checks et pages web", progress=40)
        try:
            pr += sources.preuves(texte, texte, [], vote={}, rapport=None)
        except Exception as e:
            log(jid, "web : " + str(e)[:150])
        if not any(x["type"] == "factcheck" for x in pr):
            set_job(jid, step="Recherche Google", progress=55)
            try:
                pr += sources.recherche_google(texte, [], compteur=memoire.compter)
            except Exception as e:
                log(jid, "google : " + str(e)[:150])
    pool, txt = {}, f"[0] « {texte} »"
    prefixe = {"memoire": "M", "correction": "C", "factcheck": "F", "vote": "V", "officiel": "O", "google": "G", "web": "W", "raison": "R"}
    for pv in pr:
        code = prefixe.get(pv.get("type"), "W") + str(len(pool) + 1)
        pool[code] = pv
        txt += f"\n   {code} ({sources.domaine(pv.get('url', '')) or 'mémoire'}) : {pv['titre'][:120]} — {pv['texte'][:1400]}"
    if not pr:
        txt += "\n   (aucune preuve trouvée)"
    log(jid, f"fact check : {len(pr)} preuves, mémoire proche={forte} ; erreurs : {sources.ERRORS[-3:]}")
    sources.ERRORS.clear()
    set_job(jid, step="Lecture des preuves et notation", progress=75)
    try:
        v = llm_json(PROMPT_FAITS.format(today=time.strftime("%d/%m/%Y"),
                                         meta="Vérification d'une affirmation isolée, sans vidéo.",
                                         transcript="(aucune vidéo)", items=txt), jid, attendre=150)
    except RuntimeError as e:
        log(jid, "fact check : IA indisponible : " + str(e)[:150])
        r_ = {"code": "non_analyse", "titre": "Pas pu être analysé",
              "texte": f"{len(pr)} source(s) trouvée(s), mais l'IA qui lit les preuves était indisponible "
                       "(quota gratuit atteint). Ce n'est pas un manque d'information : réessaie plus tard."}
        return {"factcheck": True, "affirmation": texte, "memoire_retrouves": len(hits), "ajoute": 0,
                "fait": {"type": "fait", "citation": texte, "titre_court": texte[:70], "personnes": [],
                         "verdict": "Invérifiable", "note": None, "explication": [r_["texte"]], "raison_inverifiable": r_,
                         "correction": "", "pourquoi": "", "preuve": "", "sans_preuve": False,
                         "sources": [{"titre": p_.get("titre", ""), "url": p_["url"]} for p_ in pr if p_.get("url")][:4]}}
    x = (dicts(v.get("faits")) or [{}])[0]

    def src(codes):
        out = []
        for c in codes or []:
            c = str(c).strip("[] ")
            if c not in pool:
                continue
            for s0 in pool[c].get("memoire") or pool[c].get("liens") or [{"titre": pool[c]["titre"], "url": pool[c].get("url", "")}]:
                if s0.get("url") and s0 not in out and sources.url_utile(s0["url"]):
                    out.append({"titre": s0.get("titre", ""), "url": s0["url"]})
        return out

    def sans_codes(t):
        t = re.sub(r"\s*[\[(]\s*[MCFVOGWPR]\d+(?:\s*,\s*[MCFVOGWPR]\d+)*\s*[\])]", "", t)
        t = re.sub(r"\b(?:la |les )?preuves? [MCFVOGWPR]\d+\b", "la source", t, flags=re.I)
        return re.sub(r"\b[MCFVOGWPR]\d+\b", "la source", t)
    verdict = str(x.get("verdict") or "Invérifiable")
    if verdict.lower().startswith("opinion"):
        return {"factcheck": True, "affirmation": texte, "memoire_retrouves": len(hits), "ajoute": 0,
                "fait": {"type": "opinion", "citation": texte, "titre_court": texte[:70], "personnes": [],
                         "verdict": "Opinion (non notée)", "note": None,
                         "explication": [sans_codes(e) for e in strs(x.get("explication"))] or
                                        ["Ceci est un jugement de valeur : il ne se vérifie pas comme un fait et n'a pas de note."],
                         "correction": "", "pourquoi": "", "preuve": "", "sans_preuve": False,
                         "sources": src([str(x.get("source") or "")] + strs(x.get("autres_sources"))), "type_source": ""}}
    inv = verdict.lower().startswith("invérifiable")
    code = str(x.get("source") or "").strip("[] ")
    preuve = str(x.get("preuve") or "").strip()
    ok = bool(preuve) and sources.preuve_trouvee(preuve, [pool.get(code, {}).get("texte", "")] + [p_["texte"] for p_ in pr])
    n_ = as_int(x.get("note"))
    if not ok and (verdict.lower().startswith(("faux", "erron", "inexact")) or (n_ is not None and n_ <= 2)):
        inv = True  # on n'affiche jamais « Faux » sans l'extrait de source qui le montre
    p = {"type": "fait", "citation": texte, "titre_court": texte[:70], "personnes": [],
         "verdict": "Invérifiable" if inv else libelle(verdict),
         "note": None if inv else calibrer(verdict, as_int(x.get("note"))),
         "explication": [sans_codes(e) for e in strs(x.get("explication"))] or
                        (["Aucune preuve suffisante trouvée."] if inv else []),
         "correction": str(x.get("correction") or "").strip()[:140], "pourquoi": str(x.get("pourquoi") or "").strip()[:700],
         "preuve": preuve if ok else "", "sans_preuve": (not ok and not inv),
         "sources": src([code] + strs(x.get("autres_sources"))), "type_source": pool.get(code, {}).get("type", "")}
    if p["note"] is None:
        lus = [p_ for p_ in pr if p_.get("type") != "raison"]
        p["raison_inverifiable"] = ({"code": "rien_trouve", "titre": "Aucune source trouvée",
                                     "texte": "Les recherches n'ont renvoyé aucune page sur cette affirmation."} if not lus else
                                    {"code": "pas_tranche", "titre": "Sources trouvées, mais pas assez précises",
                                     "texte": f"{len(lus)} source(s) lue(s) : aucune ne confirme ni ne contredit précisément ce fait."})
    ajoute = 0
    try:  # enrichit la base : servira aux prochains scans, mais reste à part des classements
        ajoute = memoire.enregistrer({"phrases": [p]}, "", origine="factcheck")
    except Exception as e:
        log(jid, "base non enregistrée : " + str(e)[:150])
    return {"factcheck": True, "affirmation": texte, "fait": p, "memoire_retrouves": len(hits), "ajoute": ajoute}


def run_factcheck(jid: str, texte: str):
    try:
        res = verifier_info(texte, jid)
        set_job(jid, status="done", step="Terminé", result=res, progress=100)
    except Exception as e:
        import traceback
        log(jid, "ERREUR fact check : " + str(e)[:500] + "\n" + traceback.format_exc()[-800:])
        set_job(jid, status="error", error=str(e)[:300], blocked=False)


def run_refaire_fait(jid: str, sid: str, i: int):
    """Relance la recherche pour UN fait resté invérifiable d'une fiche, et met la fiche à jour si un verdict est trouvé."""
    try:
        res = memoire.scan(sid)
        if not res:
            raise RuntimeError("Fiche introuvable.")
        ph = res.get("phrases") or []
        if not (0 <= i < len(ph)):
            raise RuntimeError("Fait introuvable.")
        p = ph[i]
        r = verifier_info(p.get("citation", ""), jid)
        f = r.get("fait") or {}
        trouve = f.get("note") is not None or f.get("type") == "opinion"
        if trouve:
            p.pop("raison_inverifiable", None)
            for k in ("verdict", "note", "explication", "correction", "pourquoi", "preuve", "sans_preuve", "sources",
                      "type_source", "portee", "portee_ok", "portee_court", "preuve_source"):
                if k in f:
                    p[k] = f[k]
            if f.get("type") == "opinion":
                p["type"] = "opinion"
            res = compute_score(res)
            memoire.enregistrer_scan(sid, res, (res.get("meta") or {}).get("lien", ""))
        else:
            p["raison_inverifiable"] = f.get("raison_inverifiable") or p.get("raison_inverifiable")
            memoire.enregistrer_scan(sid, res, (res.get("meta") or {}).get("lien", ""))
        set_job(jid, status="done", step="Terminé", progress=100,
                result={"trouve": trouve, "fait": f, "scan": sid})
    except Exception as e:
        log(jid, "ERREUR refaire : " + str(e)[:300])
        set_job(jid, status="error", error=str(e)[:300], blocked=False)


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
        try:  # miniature de la vidéo (image extraite par ffmpeg, gratuite)
            mini = workdir / "mini.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "1", "-i", str(video), "-frames:v", "1",
                            "-vf", "scale=360:-2", "-q:v", "6", str(mini)], check=True, timeout=60)
            import base64
            meta["miniature"] = "data:image/jpeg;base64," + base64.b64encode(mini.read_bytes()).decode()
        except Exception as e:
            log(jid, "miniature : " + str(e)[:150])
        data = analyse(video, meta, jid)
        if data.get("__reprise__"):
            ancien = memoire.scan(data["__reprise__"]) or {}
            ancien["reprise_de"] = data["__reprise__"]
            set_job(jid, status="done", step="Déjà scannée : dernier résultat repris", result=ancien, progress=100)
            return
        data["meta"] = meta
        if data.get("politique") is False:
            set_job(jid, status="done", step="Terminé", result=data)
            return
        result = compute_score(data)
        try:
            ajouter_extraits(result, video, jid)
        except Exception as e:
            log(jid, "extraits : " + str(e)[:150])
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
        if msg.startswith("Tous les modèles IA ont échoué"):
            # message compréhensible ; le détail technique reste dans les journaux
            raisons = []
            if "mistral" in msg and ("refusé" in msg or "abonnement" in msg):
                raisons.append("Mistral refuse la clé (offre gratuite à réactiver sur console.mistral.ai)")
            if "gemini" in msg and "quota" in msg:
                raisons.append("le quota gratuit du jour de Gemini est épuisé (il se recharge vers 9 h)")
            if "illisible" in msg:
                raisons.append("Groq a renvoyé une réponse incomplète")
            if "quota" in msg and "openai/" in msg:
                raisons.append("Groq est saturé pour quelques minutes")
            set_job(jid, status="error", blocked=False,
                    error="Les IA gratuites ne répondent pas pour l'instant : "
                          + ("; ".join(raisons) or "quotas atteints") + ". Réessaie dans quelques minutes.",
                    detail=msg[:600])
            return
        set_job(jid, status="error", blocked=blocked,
                error=("Instagram (ou la plateforme) a refusé de donner la vidéo au serveur."
                       if blocked else msg[:400]),
                detail=msg[7:] if blocked else "")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if upload_path:
            shutil.rmtree(upload_path.parent, ignore_errors=True)


def ajouter_extraits(result: dict, video: Path, jid: str):
    """Pour chaque phrase : l'instant où elle est dite (timecode) et une image de la vidéo à ce moment (ffmpeg, gratuit)."""
    segs = SEGMENTS.pop(jid, None) or []
    if not segs:
        return
    import base64
    n_img = 0
    for p in result.get("phrases", []) or []:
        cible = _words(p.get("citation", ""))
        if len(cible) < 3:
            continue
        meilleur = (0.0, None)
        for k in range(len(segs)):
            for w in (1, 2, 3):
                fen = segs[k:k + w]
                if len(fen) < w:
                    continue
                sc = len(cible & _words(" ".join(x["text"] for x in fen))) / len(cible)
                if sc > meilleur[0] + 0.01:
                    meilleur = (sc, fen[0]["start"])
        if meilleur[1] is None or meilleur[0] < 0.4:
            continue
        t = max(0, int(meilleur[1]))
        p["t"] = t
        if n_img < 12:
            try:
                img = video.with_name(f"ex{n_img}.jpg")
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(video), "-frames:v", "1",
                                "-vf", "scale=220:-2", "-q:v", "9", str(img)], check=True, timeout=40)
                p["image"] = "data:image/jpeg;base64," + base64.b64encode(img.read_bytes()).decode()
                n_img += 1
            except Exception as e:
                log(jid, "extrait image : " + str(e)[:100])
    log(jid, f"extraits horodatés : {sum(1 for p in result.get('phrases', []) if p.get('t') is not None)} phrases")


def start_url(url: str, refaire: bool = False) -> str:
    url = (url or "").strip()
    m = re.search(r"https?://\S+", url)
    if not m:
        raise HTTPException(400, "Lien invalide.")
    url = m.group(0)
    if not refaire:  # vidéo déjà analysée cette semaine : on rouvre la fiche, sans rien repayer
        try:
            deja = memoire.scan_recent(url)
            if deja:
                return deja
        except Exception as e:
            print("scan_recent :", e, flush=True)
    jid = new_job(url)
    set_job(jid, refaire=refaire)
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
@app.get("/qui", response_class=HTMLResponse)
def onglets():
    return PAGE


@app.get("/scan")
def scan_get(url: str = "", code: str = "", refaire: int = 0):
    """Utilisé par le raccourci iPhone : ouvre directement la fiche."""
    check_code(code)
    from urllib.parse import quote
    return RedirectResponse(f"/f/{start_url(url, bool(refaire))}?l={quote(url.strip(), safe='')}", status_code=303)


@app.post("/api/scan")
async def scan_post(request: Request):
    body = await request.json()
    check_code(body.get("code", ""))
    return {"id": start_url(body.get("url", ""), bool(body.get("refaire")))}


@app.post("/api/refaire_fait")
async def refaire_fait(request: Request):
    b = await request.json()
    check_code(b.get("code", ""))
    sid = str(b.get("scan") or "")
    i = as_int(b.get("i"))
    if not re.fullmatch(r"[\w-]{4,40}", sid) or i is None:
        raise HTTPException(400, "Demande invalide.")
    jid = new_job("refaire")
    threading.Thread(target=run_refaire_fait, args=(jid, sid, i), daemon=True).start()
    return {"id": jid}


@app.post("/api/factcheck")
async def factcheck_post(request: Request):
    b = await request.json()
    check_code(b.get("code", ""))
    texte = re.sub(r"\s+", " ", str(b.get("texte") or "")).strip()
    if len(texte) < 12:
        raise HTTPException(400, "Écris l'information à vérifier (une phrase complète).")
    jid = new_job("factcheck")
    threading.Thread(target=run_factcheck, args=(jid, texte), daemon=True).start()
    return {"id": jid}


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


@app.post("/api/correction")
async def correction(request: Request):
    b = await request.json()
    check_code(b.get("code", ""))
    sid, idx = b.get("scan", ""), as_int(b.get("index"))
    verdict = str(b.get("verdict") or "").strip()
    if verdict not in ("Vrai", "Plutôt vrai", "Approximatif", "Trompeur", "Faux", "Invérifiable"):
        raise HTTPException(400, "Verdict inconnu.")
    with LOCK:
        res = (JOBS.get(sid) or {}).get("result")
    res = res or memoire.scan(sid)
    if not res or idx is None or not (0 <= idx < len(res.get("phrases", []))):
        raise HTTPException(404, "Scan ou phrase introuvable.")
    p = res["phrases"][idx]
    note = None if verdict == "Invérifiable" else {"Vrai": 10, "Plutôt vrai": 8, "Approximatif": 6,
                                                  "Trompeur": 4, "Faux": 0}[verdict]
    url = str(b.get("source") or "").strip()
    com = str(b.get("commentaire") or "").strip()[:600]
    p.update(verdict=verdict, note=note, corrige=True, sans_preuve=False,
             explication=[com or "Verdict corrigé par l'utilisateur."] + p.get("explication", [])[:1])
    if url.startswith("https://"):
        p["sources"] = [{"titre": "Source de la correction", "url": url}] + p.get("sources", [])
    res = compute_score(res)
    with LOCK:
        if sid in JOBS:
            JOBS[sid]["result"] = res
    memoire.corriger(p.get("personnes") or [], p.get("citation", ""), p.get("titre_court", ""), verdict, note,
                     com, url, (res.get("meta") or {}).get("lien", ""))
    memoire.maj_scan(sid, res)
    return {"ok": True, "result": res}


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


@app.get("/api/diag_pe")
def diag_pe(code: str = "", date: str = "2026-09-16", ref: str = "A10-0200/2026", refresh: int = 0,
            cit: str = "", sujet: str = "gender inequalities in health", personnes: str = "Jordan Bardella,Manon Aubry"):
    check_code(code)
    if cit:
        r = sources.votes_europeens(sujet, [x.strip() for x in personnes.split(",") if x.strip()], date, citation=cit)
        return JSONResponse({"preuves": r, "erreurs": sources.ERRORS[-8:]}, media_type="application/json; charset=utf-8")
    sources.ERRORS.clear()
    votes = sources.releve_seance(date)
    du_rapport = [v for v in votes if ref in v["libelle"]]
    if refresh:
        sources._CACHE.pop(("rapport", ref), None)
    rap = sources.paragraphes_rapport(ref) or {}
    return JSONResponse({"votes_seance": len(votes), "votes_rapport": len(du_rapport),
                         "exemples": [{"libelle": v["libelle"], "totaux": {k: d["nombre"] for k, d in v["res"].items()}}
                                      for v in du_rapport[:12]],
                         "paragraphes": len(rap.get("paras", {})),
                         "para_exemple": {k: v[:160] for k, v in list(rap.get("paras", {}).items())[:4]},
                         "erreurs": sources.ERRORS,
                         "brut_debut": (sources._CACHE.get(("rapport_brut", ref)) or "")[:700],
                         "brut_lignes_16": [l[:200] for l in (sources._CACHE.get(("rapport_brut", ref)) or "").split("\n")
                                            if re.search(r"(^|\W)16\.", l)][:5]},
                        media_type="application/json; charset=utf-8")


@app.on_event("startup")
def _demarrage():
    try:  # nettoyage unique : faits « Faux » déduits à tort du vote final du rapport santé des femmes (16/09/2026)
        officiel._tables()
        if not officiel._kv("nettoyage_196156"):
            memoire._exec("DELETE FROM faits WHERE sources LIKE ? AND verdict NOT LIKE ? "
                          "AND (origine IS NULL OR origine <> ?)", ("%votes/196156%", "Vrai%", "correction"))
            officiel._kv("nettoyage_196156", "1")
    except Exception as e:
        print("nettoyage :", e, flush=True)
    try:  # purge unique de l'historique (07/12/2026) : on garde la dernière vidéo, la mémoire des faits reste
        if not officiel._kv("purge_histo_20261207"):
            n = memoire.purger_historique(1)
            officiel._kv("purge_histo_20261207", "1")
            print(f"historique purgé : {n} scan(s) supprimés", flush=True)
    except Exception as e:
        print("purge historique :", e, flush=True)
    try:  # faits vérifiés à la main (Claude/Gemini, sources officielles) : importés une fois
        import faits_verifies
        cle_ = "faits_verifies_v52"
        if not officiel._kv(cle_):
            n = memoire.enregistrer({"phrases": faits_verifies.FAITS}, "", origine="verifie")
            officiel._kv(cle_, "1")
            print(f"faits vérifiés importés : {n}", flush=True)
    except Exception as e:
        print("faits vérifiés :", e, flush=True)
    try:  # retire de la mémoire les faits notés par l'IA à partir de sites engagés ou partisans
        if not officiel._kv("purge_partisans_v1"):
            rows = memoire._exec("SELECT id, sources FROM faits WHERE origine IS NULL OR origine = 'ia' OR origine = 'factcheck'",
                                 fetch=True) or []
            ids = []
            for rid, src in rows:
                try:
                    urls = [x.get("url", "") for x in json.loads(src or "[]")]
                except Exception:
                    urls = []
                if urls and all(sources.partisan(u) for u in urls):
                    ids.append(rid)
            for rid in ids:
                memoire._exec("DELETE FROM faits WHERE id = ?", (rid,))
            officiel._kv("purge_partisans_v1", "1")
            print(f"mémoire : {len(ids)} faits appuyés sur des sites engagés retirés", flush=True)
    except Exception as e:
        print("purge partisans :", e, flush=True)
    officiel.lancer_sync()  # met à jour la base de scrutins (au plus une fois par jour)

    def _boucle_sync():  # le serveur peut rester éveillé plusieurs jours : on revérifie toutes les 6 h (1 mise à jour/jour max)
        while True:
            time.sleep(6 * 3600)
            try:
                officiel.lancer_sync()
            except Exception:
                pass
    threading.Thread(target=_boucle_sync, daemon=True).start()


@app.get("/api/base")
def api_base(code: str = "", sync: int = 0, q: str = "", personnes: str = ""):
    if sync or q:
        check_code(code)
    if sync:
        officiel.lancer_sync(force=True)
    r = officiel.etat()
    if q:
        r["test"] = officiel.scrutins(q, [x.strip() for x in personnes.split(",") if x.strip()])
        r["discours"] = officiel.discours_theme(q)
        r["erreurs"] = officiel.ETAT["erreurs"][-10:] + sources.ERRORS[-5:]
    return r


@app.get("/api/insee")
def api_insee(code: str = "", ids: str = ""):
    check_code(code)
    return {"series": sources.insee_series([i.strip() for i in ids.split(",") if i.strip()]),
            "erreurs": sources.ERRORS[-3:]}


@app.get("/api/personnalites")
def api_personnalites(code: str = ""):
    check_code(code)
    return {"personnalites": memoire.personnalites()}


@app.get("/api/qui")
def api_qui(code: str = "", theme: str = ""):
    """Onglet « Qui a dit quoi » : votes de l'Assemblée, faits vérifiés et discours officiels sur un thème."""
    check_code(code)
    theme = theme.strip()[:120]
    if len(theme) < 3:
        raise HTTPException(400, "Tape un thème, par exemple « retraites ».")
    from concurrent.futures import ThreadPoolExecutor as _TPE
    with _TPE(max_workers=3) as ex:
        v = ex.submit(officiel.theme, theme)
        f = ex.submit(officiel.faits_theme, theme)
        d = ex.submit(officiel.discours_theme, theme)
        def sur(fu):
            try:
                return fu.result(timeout=40)
            except Exception as e:
                log("qui", "qui : " + str(e)[:200])
                return []
        return {"theme": theme, "votes": sur(v), "faits": sur(f), "discours": sur(d)}


@app.get("/healthz")
def health():
    return {"ok": True}
