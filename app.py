"""PolitiScan : fiche de vérification d'une vidéo politique (Instagram, TikTok, YouTube).

Variables d'environnement :
  GEMINI_API_KEY     (obligatoire) clé Google AI Studio
  ACCESS_CODE        (conseillé)   code demandé pour lancer un scan
  GEMINI_MODEL       (optionnel)   défaut : gemini-flash-latest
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

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest").strip()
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


def compute_score(result: dict) -> dict:
    notes = []
    for p in result.get("phrases", []):
        n = p.get("note")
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
        "match_filter": yt_dlp.utils.match_filter_func(f"duration < {MAX_SECONDS + 1} | !duration"),
    }
    cookies = os.environ.get("INSTAGRAM_COOKIES", "").strip()
    if cookies:
        cpath = workdir / "cookies.txt"
        cpath.write_text(cookies if cookies.startswith("# Netscape") else "# Netscape HTTP Cookie File\n" + cookies)
        opts["cookiefile"] = str(cpath)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [f for f in workdir.glob("video.*")]
    if not files:
        raise RuntimeError("trop_longue" if info and (info.get("duration") or 0) > MAX_SECONDS else "aucun fichier")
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


# ---------------------------------------------------------------- analyse Gemini
PROMPT = """Tu es l'équipe de vérification d'une application de décryptage de vidéos politiques françaises.
Regarde et écoute TOUTE la vidéo jointe (paroles, textes et graphiques à l'écran). Si c'est un enregistrement
d'écran d'un téléphone, ignore l'interface de l'application et analyse seulement la vidéo qui est lue.

Informations connues sur la publication (peuvent être vides) :
{meta}

Travail demandé :
1. Transcris fidèlement ce qui est dit.
2. Découpe le propos en phrases-clés (5 à 12). Pour chacune, classe-la :
   - "fait" : affirmation vérifiable (chiffre, date, événement, citation, loi…)
   - "opinion" : jugement, prédiction ou valeur, non vérifiable comme vrai/faux
   - "hors_note" : formule de liaison, appel à s'abonner, etc.
3. Pour chaque "fait", UTILISE LA RECHERCHE GOOGLE pour le vérifier avec des sources fiables
   (institutions, instituts de sondage, presse reconnue, ministère de l'Intérieur, INSEE, Légifrance…).
   Donne une note de 1 à 10 (10 = parfaitement exact) et un verdict parmi :
   "Exact", "Globalement exact", "Approximatif", "Trompeur", "Inexact", "Invérifiable".
   Si les preuves manquent, dis-le et mets "Invérifiable" avec note null.
4. Pour les opinions : formule la question de fond, dis si le débat est ouvert ou s'il y a un consensus,
   et donne les arguments sourcés pour et contre quand ils existent.
5. "Ce qu'en pensent les autres" : pour la ou les 1-2 grandes questions politiques de la vidéo,
   donne les positions de responsables politiques de bords différents (gauche, centre, droite, RN…)
   avec ce qu'ils ont réellement dit, et une source. Sois équilibré : au moins 3 bords différents.
6. "Candidats 2027" : position des principaux candidats déclarés ou pressentis à la présidentielle 2027
   sur la question principale, uniquement si c'est documenté (sinon liste vide).
Reste strictement neutre : tu ne juges pas la personne, seulement l'exactitude des phrases.

Réponds UNIQUEMENT avec un objet JSON valide (pas de texte autour, pas de ```), de cette forme :
{{
 "politique": true,
 "titre": "la phrase la plus marquante de la vidéo, entre 8 et 20 mots",
 "orateur": "nom de la personne qui parle, ou 'Voix non identifiée'",
 "format": "ex : Analyse politique face caméra sur les sondages",
 "resume": "3 phrases",
 "transcription": "texte complet",
 "phrases": [
   {{"citation": "phrase exacte ou quasi exacte", "titre_court": "5 à 8 mots", "type": "fait",
     "note": 7, "verdict": "Globalement exact",
     "explication": ["point 1", "point 2"],
     "sources": [{{"titre": "Média, « titre », date", "url": "https://..."}}]}}
 ],
 "opinions": [
   {{"idee": "citation", "question": "question aux experts", "statut": "Débat ouvert",
     "pour": ["argument sourcé"], "contre": ["argument sourcé"],
     "sources": [{{"titre": "...", "url": "https://..."}}]}}
 ],
 "autres_camps": [
   {{"question": "question politique", "positions": [
     {{"qui": "Nom", "parti": "Parti", "position": "Pour|Contre|Autre idée",
       "resume": "ce qu'il/elle a dit", "source": {{"titre": "...", "url": "https://..."}}}}]}}
 ],
 "candidats_2027": [
   {{"nom": "Nom", "parti": "Parti", "position": "Pour|Contre|Autre idée", "resume": "..."}}
 ],
 "a_verifier": {{"titre": "titre court de la phrase la plus problématique", "resume": "1 phrase"}}
}}
Si la vidéo n'est pas politique, renvoie {{"politique": false, "resume": "..."}}.
"""


def extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("Réponse IA illisible")
    return json.loads(text[start:end + 1])


def analyse(video: Path, meta: dict, jid: str) -> dict:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    set_job(jid, step="Envoi de la vidéo à l'IA")
    f = client.files.upload(file=str(video), config={"mime_type": "video/mp4"})
    for _ in range(90):
        f = client.files.get(name=f.name)
        state = getattr(f.state, "name", str(f.state))
        if state == "ACTIVE":
            break
        if state == "FAILED":
            raise RuntimeError("L'IA n'a pas pu lire la vidéo.")
        time.sleep(2)

    set_job(jid, step="Transcription et vérification des faits (environ 1 minute)")
    meta_txt = json.dumps({k: v for k, v in meta.items() if v}, ensure_ascii=False)
    resp = None
    for attempt in range(2):
        try:
            resp = client.models.generate_content(
                model=MODEL,
                contents=[f, PROMPT.format(meta=meta_txt)],
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
            data = extract_json(resp.text or "")
            break
        except (ValueError, json.JSONDecodeError):
            if attempt == 1:
                raise RuntimeError("L'IA a renvoyé une réponse illisible. Relance le scan.")
    try:
        client.files.delete(name=f.name)
    except Exception:
        pass

    # Sources réellement consultées par la recherche Google
    web = []
    try:
        gm = resp.candidates[0].grounding_metadata
        for ch in (gm.grounding_chunks or []):
            if ch.web and ch.web.uri:
                web.append({"titre": ch.web.title or ch.web.uri, "url": ch.web.uri})
    except Exception:
        pass
    data["sources_web"] = web
    return data


def run_job(jid: str, url: str | None = None, upload_path: Path | None = None, meta: dict | None = None):
    workdir = Path(tempfile.mkdtemp(prefix="scan_"))
    try:
        meta = meta or {}
        if url:
            set_job(jid, status="running", step="Récupération de la vidéo")
            try:
                video, meta = download(url, workdir)
            except Exception as e:
                msg = str(e)
                if "trop_longue" in msg:
                    raise RuntimeError(f"Vidéo trop longue (maximum {MAX_SECONDS // 60} minutes).")
                raise RuntimeError("BLOQUE:" + msg[:300])
        else:
            video = upload_path
        set_job(jid, status="running", step="Préparation de la vidéo")
        video = shrink(video)
        data = analyse(video, meta, jid)
        data["meta"] = meta
        if data.get("politique") is False:
            set_job(jid, status="done", step="Terminé", result=data)
            return
        set_job(jid, status="done", step="Terminé", result=compute_score(data))
    except Exception as e:
        msg = str(e)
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
        if not j:
            return JSONResponse({"status": "missing"}, status_code=404)
        return dict(j)


@app.get("/api/config")
def config():
    return {"code_requis": bool(ACCESS_CODE), "modele": MODEL}


@app.get("/healthz")
def health():
    return {"ok": True}
