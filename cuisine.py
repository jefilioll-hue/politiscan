"""« On mange quoi ? » : stockage partagé d'une cuisine, indépendant de PolitiScan.

Une cuisine = une clé secrète longue, contenue dans le lien partagé. La base ne garde que l'empreinte de la clé.
Créer une cuisine demande ACCESS_CODE ; l'utiliser ne demande que le lien.
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import memoire

CODE = os.environ.get("ACCESS_CODE", "").strip()
COLS = {"stock", "liste", "prix", "produits", "recettes", "envies", "semaine", "couple", "gouts", "avis"}
MAX_CUISINES, MAX_DOCS, MAX_TAILLE, MAX_OPS = 10, 3000, 8000, 200
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# la clé voyage dans un en-tête, jamais dans un cookie : toute origine peut appeler sans risque
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"], max_age=86400)
VERROU = threading.RLock()
CACHE: dict = {}
ECHECS: list = []
_pret = False


class Creation(BaseModel):
    code: str = ""


class Abonnement(BaseModel):
    sub: dict
    qui: str = ""
    r: bool = True
    c: bool = True
    essai: bool = True


class Ecriture(BaseModel):
    ops: list
    de: str = ""


def _tables():
    global _pret
    if not _pret:
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_foyers (id TEXT PRIMARY KEY, cree DOUBLE PRECISION)")
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_docs (foyer TEXT, col TEXT, id TEXT, data TEXT, "
                      "PRIMARY KEY (foyer, col, id))")
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_push (endpoint TEXT PRIMARY KEY, foyer TEXT, data TEXT)")
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_meta (k TEXT PRIMARY KEY, v TEXT)")
        _pret = True


def _foyer(cle):
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,64}", cle or ""):
        raise HTTPException(401, "Lien incomplet.")
    fid = hashlib.sha256(cle.encode()).hexdigest()
    with VERROU:
        if fid not in CACHE:
            _tables()
            if not memoire._exec("SELECT id FROM cuisine_foyers WHERE id = ?", (fid,), fetch=True):
                raise HTTPException(401, "Cuisine introuvable.")
            docs = {c: {} for c in COLS}
            for col, i, data in memoire._exec("SELECT col, id, data FROM cuisine_docs WHERE foyer = ?", (fid,), fetch=True) or []:
                if col in docs:
                    docs[col][i] = json.loads(data)
            CACHE[fid] = {"v": secrets.token_hex(6), "docs": docs}
        return fid, CACHE[fid]


@app.post("/creer")
def creer(c: Creation):
    with VERROU:
        t = time.time()
        ECHECS[:] = [x for x in ECHECS if t - x < 900]
        if len(ECHECS) >= 8:
            raise HTTPException(429, "Trop d'essais, réessaie dans un quart d'heure.")
        if not CODE or not secrets.compare_digest(c.code.strip().encode(), CODE.encode()):
            ECHECS.append(t)
            raise HTTPException(403, "Code incorrect.")
        _tables()
        if memoire._exec("SELECT COUNT(*) FROM cuisine_foyers", fetch=True)[0][0] >= MAX_CUISINES:
            raise HTTPException(409, "Nombre maximum de cuisines atteint.")
        cle = secrets.token_urlsafe(24)
        memoire._exec("INSERT INTO cuisine_foyers (id, cree) VALUES (?, ?)", (hashlib.sha256(cle.encode()).hexdigest(), t))
    return {"cle": cle}


@app.get("/etat")
def etat(v: str = "", x_cuisine: str = Header("")):
    _, c = _foyer(x_cuisine)
    with VERROU:
        return {"v": c["v"]} if v == c["v"] else {"v": c["v"], "docs": json.loads(json.dumps(c["docs"]))}


@app.post("/ecrire")
def ecrire(e: Ecriture, x_cuisine: str = Header("")):
    fid, c = _foyer(x_cuisine)
    ops = []
    for o in e.ops[:MAX_OPS + 1]:
        if not (isinstance(o, list) and len(o) == 3 and isinstance(o[0], str) and o[0] in COLS and isinstance(o[1], str)
                and re.fullmatch(r"[a-z0-9-]{1,90}", o[1]) and (o[2] is None or isinstance(o[2], dict))):
            raise HTTPException(422, "Modification illisible.")
        data = None if o[2] is None else json.dumps(o[2], ensure_ascii=False).replace("\\u0000", "")
        if data and len(data) > MAX_TAILLE:
            raise HTTPException(413, "Texte trop long.")
        ops.append((o[0], o[1], data))
    if len(ops) > MAX_OPS:
        raise HTTPException(413, "Trop de modifications d'un coup.")
    ajouts = []
    with VERROU:
        for col, i, data in ops:
            if col == "liste" and data and i not in c["docs"]["liste"]:
                ajouts.append(i)
            if data is None:
                memoire._exec("DELETE FROM cuisine_docs WHERE foyer = ? AND col = ? AND id = ?", (fid, col, i))
                c["docs"][col].pop(i, None)
            else:
                if i not in c["docs"][col] and sum(map(len, c["docs"].values())) >= MAX_DOCS:
                    raise HTTPException(413, "Cuisine pleine.")
                memoire._exec("INSERT INTO cuisine_docs (foyer, col, id, data) VALUES (?, ?, ?, ?) "
                              "ON CONFLICT (foyer, col, id) DO UPDATE SET data = excluded.data", (fid, col, i, data))
                c["docs"][col][i] = json.loads(data)
            c["v"] = secrets.token_hex(6)
    if ajouts:
        _signaler(fid, ajouts, e.de[:1000])
    return {"v": c["v"]}


# --- Rappel de 18 h (notifications) -------------------------------------------------------------
PARIS = ZoneInfo("Europe/Paris")
SERVICES = re.compile(r"(.+\.push\.apple\.com|fcm\.googleapis\.com|.+\.push\.services\.mozilla\.com|.+\.notify\.windows\.com)")
VERROU_R = threading.Lock()
_fait = ""


def _noms(f):
    try:
        return json.loads((Path(__file__).parent / f).read_text("utf-8"))
    except OSError:
        return {}


NOMS, ALIMENTS = _noms("cuisine_noms.json"), _noms("cuisine_ing.json")


def _vapid():
    """Clé d'envoi des notifications : créée une seule fois par le serveur et gardée en base."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    import base64
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    with VERROU:
        _tables()
        r = memoire._exec("SELECT v FROM cuisine_meta WHERE k = 'vapid'", fetch=True)
        if r:
            n = int.from_bytes(base64.urlsafe_b64decode(r[0][0] + "=" * (-len(r[0][0]) % 4)), "big")
            cle = ec.derive_private_key(n, ec.SECP256R1())
        else:
            cle = ec.generate_private_key(ec.SECP256R1())
            memoire._exec("INSERT INTO cuisine_meta (k, v) VALUES ('vapid', ?)",
                          (b64(cle.private_numbers().private_value.to_bytes(32, "big")),))
    pub = cle.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    return b64(cle.private_numbers().private_value.to_bytes(32, "big")), b64(pub)


def _envoyer(sub, titre, texte, genre="ce-soir"):
    from pywebpush import WebPushException, webpush
    try:
        webpush({"endpoint": sub["endpoint"], "keys": sub["keys"]}, json.dumps({"t": titre, "b": texte, "g": genre}, ensure_ascii=False), vapid_private_key=_vapid()[0],
                vapid_claims={"sub": "https://on-mange-quoi-75vb.onrender.com"}, ttl=7200, timeout=15)
        return True
    except WebPushException as e:
        if e.response is not None and e.response.status_code in (404, 410):
            memoire._exec("DELETE FROM cuisine_push WHERE endpoint = ?", (sub["endpoint"],))
    except Exception:
        pass
    return False


# --- Articles ajoutés aux courses : un seul message pour tout ce qui arrive en 20 secondes, jamais au téléphone qui ajoute
ATTENTE: dict = {}
DELAI = 20


def _signaler(fid, ids, de):
    with VERROU:
        neuf = fid not in ATTENTE
        ATTENTE.setdefault(fid, {}).update({i: de for i in ids})
    if neuf:
        t = threading.Timer(DELAI, _prevenir, (fid,))
        t.daemon = True
        t.start()


def _texte_courses(docs, ids):
    noms = docs["couple"].get("noms") or {}
    par = {str(docs["liste"][i].get("par") or "") for i in ids}
    qui = str(noms.get(par.pop()) or "") if len(par) == 1 else ""
    l = [str(ALIMENTS.get(i) or (docs["produits"].get(i) or {}).get("nom") or i.removeprefix("x-").replace("-", " ")) for i in ids]
    return (f"{qui} a ajouté aux courses" if qui else "Ajouté aux courses",
            ", ".join(l[:5]) + (f" et {len(l) - 5} autre{'s' if len(l) > 6 else ''}" if len(l) > 5 else ""))


def _prevenir(fid):
    try:
        with VERROU:
            att = ATTENTE.pop(fid, {})
            docs = json.loads(json.dumps(CACHE[fid]["docs"])) if fid in CACHE else None
        if not docs:
            return
        for (data,) in memoire._exec("SELECT data FROM cuisine_push WHERE foyer = ?", (fid,), fetch=True) or []:
            s = json.loads(data)
            ids = [i for i, de in att.items() if i in docs["liste"] and de != s["endpoint"]]
            if ids and s.get("c", True):
                _envoyer(s, *_texte_courses(docs, ids), "courses")
    except Exception as e:
        print("cuisine, courses :", type(e).__name__, flush=True)


def _a_finir(docs, jour):
    demain = (datetime.strptime(jour, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    l = sorted((str(s.get("d")), str(ALIMENTS.get(k) or s.get("nom") or "")) for k, s in docs["stock"].items() if s.get("d") in (jour, demain))
    return " À finir d'ici demain : " + ", ".join(n for _, n in l[:4]) + "." if l else ""


def _message(docs, jour):
    sem = docs["semaine"]
    m = sem.get(jour + "-soir") or sem.get(jour) or {}
    if m.get("da") and m.get("db"):
        return None
    noms = docs["couple"].get("noms") or {}
    qui = str(noms.get(m.get("qui")) or "")
    r = str(m.get("r") or "")
    plat = NOMS.get(r) or str((docs["recettes"].get(r) or {}).get("n") or "")
    if not plat:
        return "Ce soir, on mange quoi ?", "Rien de prévu pour l'instant. Choisissez un plat en deux minutes."
    if m.get("de"):
        return f"Ce soir : {plat}", "C'est déjà prêt : il reste à bien réchauffer."
    return f"Ce soir : {plat}", f"C'est {qui} qui cuisine." if qui else "Qui cuisine ? À vous de voir."


def rappeler():
    """Un envoi par foyer et par jour, entre 18 h et 21 h, quel que soit le nombre d'appels."""
    global _fait
    t = datetime.now(PARIS)
    jour = t.strftime("%Y-%m-%d")
    if not 18 <= t.hour < 21 or _fait == jour:
        return 0
    n = 0
    with VERROU_R:
        if _fait == jour:
            return 0
        _tables()
        for (fid,) in memoire._exec("SELECT DISTINCT foyer FROM cuisine_push", fetch=True) or []:
            k = "rappel-" + fid
            r = memoire._exec("SELECT v FROM cuisine_meta WHERE k = ?", (k,), fetch=True)
            if r and r[0][0] == jour:
                continue
            memoire._exec("INSERT INTO cuisine_meta (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (k, jour))
            docs = {c: {} for c in COLS}
            for col, i, data in memoire._exec("SELECT col, id, data FROM cuisine_docs WHERE foyer = ?", (fid,), fetch=True) or []:
                if col in docs:
                    docs[col][i] = json.loads(data)
            msg = _message(docs, jour)
            if msg:
                msg = (msg[0], msg[1] + _a_finir(docs, jour))
                for (data,) in memoire._exec("SELECT data FROM cuisine_push WHERE foyer = ?", (fid,), fetch=True) or []:
                    s = json.loads(data)
                    if s.get("r", True):
                        n += _envoyer(s, *msg)
        _fait = jour
    return n


def _horloge():
    while True:
        time.sleep(30)
        try:
            rappeler()
        except Exception as e:
            print("cuisine, rappel :", type(e).__name__, flush=True)


threading.Thread(target=_horloge, daemon=True).start()


@app.get("/cle-push")
def cle_push(x_cuisine: str = Header("")):
    _foyer(x_cuisine)
    return {"cle": _vapid()[1]}


def _sub(a):
    u = urlparse(str(a.sub.get("endpoint") or ""))
    k = a.sub.get("keys") or {}
    if u.scheme != "https" or not SERVICES.fullmatch(u.hostname or "") or not (isinstance(k, dict) and k.get("p256dh") and k.get("auth")):
        raise HTTPException(422, "Notifications non prises en charge par ce téléphone.")
    return {"endpoint": a.sub["endpoint"], "keys": {"p256dh": str(k["p256dh"])[:200], "auth": str(k["auth"])[:100]}}


@app.post("/abonner")
def abonner(a: Abonnement, x_cuisine: str = Header("")):
    fid, _ = _foyer(x_cuisine)
    s = {**_sub(a), "r": a.r, "c": a.c}
    if memoire._exec("SELECT COUNT(*) FROM cuisine_push WHERE foyer = ? AND endpoint <> ?", (fid, s["endpoint"]), fetch=True)[0][0] >= 8:
        raise HTTPException(409, "Trop de téléphones abonnés.")
    memoire._exec("INSERT INTO cuisine_push (endpoint, foyer, data) VALUES (?, ?, ?) ON CONFLICT (endpoint) DO UPDATE SET "
                  "foyer = excluded.foyer, data = excluded.data", (s["endpoint"], fid, json.dumps(s)))
    return {"ok": not a.essai or _envoyer(s, "Notifications activées", "Le plat du soir à 18 h, et les articles ajoutés aux courses.")}


@app.post("/desabonner")
def desabonner(a: Abonnement, x_cuisine: str = Header("")):
    fid, _ = _foyer(x_cuisine)
    memoire._exec("DELETE FROM cuisine_push WHERE foyer = ? AND endpoint = ?", (fid, str(a.sub.get("endpoint") or "")))
    return {"ok": True}


@app.post("/rappel")
def rappel():
    # ouvert à tous sans risque : rien n'est renvoyé et l'envoi reste limité à une fois par jour après 18 h
    rappeler()
    return {"ok": True}
