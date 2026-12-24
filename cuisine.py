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

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

import memoire

CODE = os.environ.get("ACCESS_CODE", "").strip()
COLS = {"stock", "liste", "prix", "produits", "recettes", "envies", "semaine", "couple"}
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


class Ecriture(BaseModel):
    ops: list


def _tables():
    global _pret
    if not _pret:
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_foyers (id TEXT PRIMARY KEY, cree DOUBLE PRECISION)")
        memoire._exec("CREATE TABLE IF NOT EXISTS cuisine_docs (foyer TEXT, col TEXT, id TEXT, data TEXT, "
                      "PRIMARY KEY (foyer, col, id))")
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
    with VERROU:
        for col, i, data in ops:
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
    return {"v": c["v"]}
