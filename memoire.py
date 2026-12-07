"""Mémoire de PolitiScan : faits déjà vérifiés avec une vraie source, classés par personne.

Avec DATABASE_URL (Postgres, ex. Neon gratuit), la mémoire est permanente.
Sans, elle utilise un fichier SQLite local, effacé quand le serveur redémarre.
"""
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata

DB_URL = os.environ.get("DATABASE_URL", "").strip()
_LOCK = threading.Lock()
_conn = None

STOP = set("le la les un une des du de d l et ou en au aux a à pour par sur dans que qui est sont ce cette ces "
           "son sa ses leur leurs plus moins pas ne avec sans il elle ils elles on nous vous a été être".split())


def cle(nom: str) -> str:
    """« Jordan Bardella » -> « jordan-bardella »."""
    n = unicodedata.normalize("NFKD", nom or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", n).strip("-")


def mots(t: str) -> set:
    n = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z0-9]{3,}", n) if w not in STOP}


def _q(sql: str) -> str:
    return sql.replace("?", "%s") if DB_URL else sql


def conn():
    global _conn
    if _conn is not None:
        return _conn
    if DB_URL:
        import psycopg
        _conn = psycopg.connect(DB_URL, autocommit=True)
        serial = "SERIAL PRIMARY KEY"
    else:
        _conn = sqlite3.connect("/tmp/memoire.db", check_same_thread=False)
        serial = "INTEGER PRIMARY KEY AUTOINCREMENT"
    cur = _conn.cursor()
    cur.execute(f"""CREATE TABLE IF NOT EXISTS faits (
        id {serial}, personne TEXT, nom TEXT, affirmation TEXT, titre TEXT, verdict TEXT,
        note INTEGER, explication TEXT, sources TEXT, video TEXT, cree DOUBLE PRECISION, vu INTEGER DEFAULT 1)""")
    cur.execute("CREATE INDEX IF NOT EXISTS faits_personne ON faits (personne)")
    if not DB_URL:
        _conn.commit()
    return _conn


def _exec(sql, args=(), fetch=False):
    global _conn
    with _LOCK:
        for essai in range(2):
            try:
                cur = conn().cursor()
                cur.execute(_q(sql), args)
                rows = cur.fetchall() if fetch else None
                if not DB_URL:
                    _conn.commit()
                return rows
            except Exception:
                if essai == 1 or not DB_URL:
                    raise
                _conn = None  # connexion Postgres perdue (base en veille) : on se reconnecte


def permanente() -> bool:
    return bool(DB_URL)


def enregistrer(result: dict, video: str = "") -> int:
    """Garde les faits tranchés (pas « Invérifiable ») qui ont au moins une vraie source."""
    n = 0
    for p in result.get("phrases", []):
        if p.get("type") != "fait" or p.get("note") is None or not p.get("sources"):
            continue
        noms = [x for x in (p.get("personnes") or []) if isinstance(x, str) and x.strip()] or ["Général"]
        for nom in noms[:3]:
            k = cle(nom)
            aff = (p.get("citation") or "").strip()
            if not k or not aff:
                continue
            row = _exec("SELECT id FROM faits WHERE personne = ? AND affirmation = ?", (k, aff), fetch=True)
            data = (p.get("titre_court", ""), p.get("verdict", ""), p.get("note"),
                    json.dumps(p.get("explication", []), ensure_ascii=False),
                    json.dumps(p.get("sources", []), ensure_ascii=False), video, time.time())
            if row:
                _exec("UPDATE faits SET titre=?, verdict=?, note=?, explication=?, sources=?, video=?, cree=?, "
                      "vu = vu + 1 WHERE id = ?", data + (row[0][0],))
            else:
                _exec("INSERT INTO faits (personne, nom, affirmation, titre, verdict, note, explication, sources, "
                      "video, cree) VALUES (?,?,?,?,?,?,?,?,?,?)", (k, nom.strip(), aff) + data)
            n += 1
    return n


def _row(r) -> dict:
    return {"personne": r[0], "nom": r[1], "affirmation": r[2], "titre": r[3], "verdict": r[4], "note": r[5],
            "explication": json.loads(r[6] or "[]"), "sources": json.loads(r[7] or "[]"), "video": r[8],
            "date": time.strftime("%d/%m/%Y", time.localtime(r[9] or 0)), "vu": r[10]}


COLS = "personne, nom, affirmation, titre, verdict, note, explication, sources, video, cree, vu"


def chercher(personnes: list, texte: str, limite: int = 3) -> list:
    """Faits en mémoire proches d'une affirmation : d'abord dans le fichier des personnes citées."""
    cles = [cle(p) for p in personnes if p] or []
    rows = []
    if cles:
        marks = ",".join("?" * len(cles))
        rows = _exec(f"SELECT {COLS} FROM faits WHERE personne IN ({marks})", tuple(cles), fetch=True)
    if len(rows) < 50:
        rows += _exec(f"SELECT {COLS} FROM faits ORDER BY cree DESC LIMIT 300", fetch=True)
    cible = mots(texte)
    vus, scores = set(), []
    for r in rows:
        if r[2] in vus:
            continue
        vus.add(r[2])
        commun = len(cible & mots(r[2] + " " + (r[3] or "")))
        bonus = 2 if r[0] in cles else 0
        if commun >= 3 or (commun >= 2 and bonus):
            scores.append((commun + bonus, r))
    scores.sort(key=lambda x: -x[0])
    return [_row(r) for _, r in scores[:limite]]


def fichiers() -> list:
    rows = _exec("SELECT personne, MAX(nom), COUNT(*), MAX(cree) FROM faits GROUP BY personne", fetch=True)
    return sorted([{"personne": r[0], "nom": r[1], "faits": r[2]} for r in rows], key=lambda x: -x["faits"])


def fichier(personne: str) -> list:
    rows = _exec(f"SELECT {COLS} FROM faits WHERE personne = ? ORDER BY cree DESC", (cle(personne),), fetch=True)
    return [_row(r) for r in rows]
