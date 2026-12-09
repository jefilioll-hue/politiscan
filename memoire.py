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


# mots trop courants dans les vidéos politiques pour prouver que deux affirmations parlent de la même chose
GENERIQUES = set("milliard milliards million millions euros euro france francais francaise francaises francais "
                 "ans annee annees depuis tous tout toute toutes fait faire font dit entre contre mais comme aussi "
                 "tres chaque cent pourcent fois aujourd hui gens pays etat gouvernement".split())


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
    for col in ("origine TEXT", "preuve TEXT"):
        try:
            cur.execute(f"ALTER TABLE faits ADD COLUMN {'IF NOT EXISTS ' if DB_URL else ''}{col}")
        except Exception:
            pass  # colonne déjà présente (SQLite)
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


def enregistrer(result: dict, video: str = "", origine: str = "ia") -> int:
    """Garde les faits tranchés dont la preuve a été retrouvée mot pour mot dans une vraie source."""
    n = 0
    for p in result.get("phrases", []):
        if (p.get("type") != "fait" or p.get("note") is None or not p.get("sources")
                or not p.get("preuve") or p.get("sans_preuve")):
            continue
        noms = [x for x in (p.get("personnes") or []) if isinstance(x, str) and x.strip()] or ["Général"]
        for nom in noms[:3]:
            k = cle(nom)
            aff = (p.get("citation") or "").strip()
            if not k or not aff:
                continue
            row = _exec("SELECT id, origine FROM faits WHERE personne = ? AND affirmation = ?", (k, aff), fetch=True)
            if row and row[0][1] in ("correction", "verifie"):
                continue  # une correction humaine n'est jamais écrasée par l'IA
            data = (p.get("titre_court", ""), p.get("verdict", ""), p.get("note"),
                    json.dumps(p.get("explication", []), ensure_ascii=False),
                    json.dumps(p.get("sources", []), ensure_ascii=False), video, time.time(), origine, p.get("preuve", ""))
            if row:
                _exec("UPDATE faits SET titre=?, verdict=?, note=?, explication=?, sources=?, video=?, cree=?, "
                      "origine=?, preuve=?, vu = vu + 1 WHERE id = ?", data + (row[0][0],))
            else:
                _exec("INSERT INTO faits (personne, nom, affirmation, titre, verdict, note, explication, sources, "
                      "video, cree, origine, preuve) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (k, nom.strip(), aff) + data)
            n += 1
    return n


def _row(r) -> dict:
    return {"personne": r[0], "nom": r[1], "affirmation": r[2], "titre": r[3], "verdict": r[4], "note": r[5],
            "explication": json.loads(r[6] or "[]"), "sources": json.loads(r[7] or "[]"), "video": r[8],
            "date": time.strftime("%d/%m/%Y", time.localtime(r[9] or 0)), "vu": r[10],
            "origine": r[11] if len(r) > 11 else "ia", "preuve": r[12] if len(r) > 12 else ""}


COLS = "personne, nom, affirmation, titre, verdict, note, explication, sources, video, cree, vu, origine, preuve"


def chercher(personnes: list, texte: str, limite: int = 3) -> list:
    """Faits en mémoire proches d'une affirmation : d'abord dans le fichier des personnes citées."""
    cles = [cle(p) for p in personnes if p] or []
    rows = []
    if cles:
        marks = ",".join("?" * len(cles))
        rows = _exec(f"SELECT {COLS} FROM faits WHERE personne IN ({marks})", tuple(cles), fetch=True)
    if len(rows) < 50:
        rows += _exec(f"SELECT {COLS} FROM faits ORDER BY cree DESC LIMIT 300", fetch=True)
    cible = mots(texte) - GENERIQUES
    vus, scores = set(), []
    for r in rows:
        if r[2] in vus:
            continue
        vus.add(r[2])
        commun = len(cible & mots(r[2] + " " + (r[3] or "")))
        bonus = (2 if r[0] in cles else 0) + (3 if r[11] in ("correction", "verifie") else 0)
        # au moins 3 mots porteurs de sens en commun, et une part suffisante de l'affirmation
        if commun >= 3 and commun / max(len(cible), 1) >= 0.25:
            scores.append((commun + bonus, r))
    scores.sort(key=lambda x: -x[0])
    return [_row(r) for _, r in scores[:limite]]


def fichiers() -> list:
    rows = _exec("SELECT personne, MAX(nom), COUNT(*), MAX(cree) FROM faits GROUP BY personne", fetch=True)
    return sorted([{"personne": r[0], "nom": r[1], "faits": r[2]} for r in rows], key=lambda x: -x["faits"])


def fichier(personne: str) -> list:
    rows = _exec(f"SELECT {COLS} FROM faits WHERE personne = ? ORDER BY cree DESC", (cle(personne),), fetch=True)
    return [_row(r) for r in rows]


# ---------------------------------------------------------------- historique des scans
def _scans_table():
    _exec("""CREATE TABLE IF NOT EXISTS scans (
            id TEXT PRIMARY KEY, cree DOUBLE PRECISION, titre TEXT, orateur TEXT, lien TEXT,
            score DOUBLE PRECISION, label TEXT, couleur TEXT, bord TEXT, nb_faits INTEGER,
            nb_faux INTEGER, nb_vrais INTEGER, resultat TEXT)""")


_scans_ok = False


def _ensure():
    global _scans_ok
    if not _scans_ok:
        _scans_table()
        _scans_ok = True


BORDS = ["gauche", "centre", "droite", "neutre"]


def bord_normalise(x: str) -> str:
    v = cle(x or "")
    if "gauche" in v:
        return "gauche"
    if "droite" in v:
        return "droite"
    if "centre" in v:
        return "centre"
    return "neutre"


def enregistrer_scan(sid: str, result: dict, lien: str = ""):
    _ensure()
    sc = result.get("score", {}) or {}
    faits = [p for p in result.get("phrases", []) if p.get("type") == "fait" and p.get("note") is not None]
    faux = sum(1 for p in faits if p["note"] <= 4)
    vrais = sum(1 for p in faits if p["note"] >= 7)
    bord = bord_normalise((result.get("orientation") or {}).get("bord", ""))
    args = (time.time(), result.get("titre", ""), result.get("orateur", ""), lien,
            None if sc.get("insuffisant") else sc.get("valeur"),
            sc.get("label", ""), sc.get("couleur", ""), bord, len(faits), faux, vrais,
            json.dumps(result, ensure_ascii=False))
    if _exec("SELECT id FROM scans WHERE id = ?", (sid,), fetch=True):
        _exec("UPDATE scans SET cree=?, titre=?, orateur=?, lien=?, score=?, label=?, couleur=?, bord=?, "
              "nb_faits=?, nb_faux=?, nb_vrais=?, resultat=? WHERE id=?", args + (sid,))
    else:
        _exec("INSERT INTO scans (cree, titre, orateur, lien, score, label, couleur, bord, nb_faits, nb_faux, "
              "nb_vrais, resultat, id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", args + (sid,))


def scan(sid: str):
    _ensure()
    r = _exec("SELECT resultat FROM scans WHERE id = ?", (sid,), fetch=True)
    return json.loads(r[0][0]) if r else None


def purger_historique(garder: int = 1) -> int:
    """Supprime les scans de l'historique sauf les `garder` plus récents (les faits en mémoire sont conservés)."""
    _ensure()
    rows = _exec("SELECT id FROM scans ORDER BY cree DESC", fetch=True) or []
    anciens = [r[0] for r in rows[garder:]]
    for sid in anciens:
        _exec("DELETE FROM scans WHERE id = ?", (sid,))
    return len(anciens)


def historique(limite: int = 100) -> list:
    _ensure()
    rows = _exec("SELECT id, cree, titre, orateur, lien, score, label, couleur, bord FROM scans "
                 "ORDER BY cree DESC LIMIT ?", (limite,), fetch=True)
    return [{"id": r[0], "date": time.strftime("%d/%m/%Y %H:%M", time.localtime(r[1] or 0)), "titre": r[2],
             "orateur": r[3], "lien": r[4], "score": r[5], "label": r[6], "couleur": r[7], "bord": r[8]}
            for r in rows]


def camps() -> dict:
    _ensure()
    rows = _exec("SELECT bord, score, nb_faits, nb_faux, nb_vrais FROM scans", fetch=True)
    out = {b: {"videos": 0, "notees": 0, "somme": 0.0, "faits": 0, "faux": 0, "vrais": 0} for b in BORDS}
    for b, s, nf, nfx, nv in rows:
        c = out.setdefault(b or "neutre", {"videos": 0, "notees": 0, "somme": 0.0, "faits": 0, "faux": 0, "vrais": 0})
        c["videos"] += 1
        if s is not None:
            c["notees"] += 1
            c["somme"] += s
        c["faits"] += nf or 0
        c["faux"] += nfx or 0
        c["vrais"] += nv or 0
    for c in out.values():
        c["moyenne"] = round(c["somme"] / c["notees"], 1) if c["notees"] else None
        c["pct_faux"] = round(100 * c["faux"] / c["faits"]) if c["faits"] else None
        c["pct_vrais"] = round(100 * c["vrais"] / c["faits"]) if c["faits"] else None
        del c["somme"]
    return out


def corriger(personnes: list, affirmation: str, titre: str, verdict: str, note: int, commentaire: str,
             source_url: str, video: str = "") -> int:
    """Correction humaine : prioritaire sur l'IA, jamais écrasée."""
    sources = [{"titre": "Source de la correction", "url": source_url}] if source_url.startswith("https://") else []
    n = 0
    for nom in ([p for p in personnes if p] or ["Général"])[:3]:
        k = cle(nom)
        expl = json.dumps([commentaire or "Corrigé par l'utilisateur."], ensure_ascii=False)
        row = _exec("SELECT id FROM faits WHERE personne = ? AND affirmation = ?", (k, affirmation), fetch=True)
        args = (titre, verdict, note, expl, json.dumps(sources, ensure_ascii=False), video, time.time(),
                "correction", commentaire)
        if row:
            _exec("UPDATE faits SET titre=?, verdict=?, note=?, explication=?, sources=?, video=?, cree=?, "
                  "origine=?, preuve=? WHERE id=?", args + (row[0][0],))
        else:
            _exec("INSERT INTO faits (personne, nom, affirmation, titre, verdict, note, explication, sources, video, "
                  "cree, origine, preuve) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (k, nom.strip(), affirmation) + args)
        n += 1
    return n


def maj_scan(sid: str, result: dict):
    enregistrer_scan(sid, result, (result.get("meta") or {}).get("lien", ""))


# ---------------------------------------------------------------- compteur d'usage (quotas gratuits)
def compter(cle_: str, n: int = 1) -> int:
    """Incrémente et renvoie le compteur (ex. « google-2026-12 »)."""
    _exec("CREATE TABLE IF NOT EXISTS usage (cle TEXT PRIMARY KEY, n INTEGER)")
    row = _exec("SELECT n FROM usage WHERE cle = ?", (cle_,), fetch=True)
    if row:
        _exec("UPDATE usage SET n = n + ? WHERE cle = ?", (n, cle_))
        return row[0][0] + n
    _exec("INSERT INTO usage (cle, n) VALUES (?, ?)", (cle_, n))
    return n


def lire_compteur(cle_: str) -> int:
    try:
        row = _exec("SELECT n FROM usage WHERE cle = ?", (cle_,), fetch=True)
        return row[0][0] if row else 0
    except Exception:
        return 0


def cle_video(lien: str) -> str:
    """Identifiant stable d'une vidéo (code du reel, id TikTok/YouTube), sans les paramètres de partage."""
    lien = lien or ""
    for motif in (r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", r"tiktok\.com/.*?/video/(\d+)",
                  r"(?:youtu\.be/|v=|shorts/)([A-Za-z0-9_-]{6,})", r"vm\.tiktok\.com/([A-Za-z0-9]+)"):
        m = re.search(motif, lien)
        if m:
            return m.group(1)
    return lien.split("?")[0].rstrip("/")


VERSION_ANALYSE = 1796804126  # les fiches faites avant les dernières corrections ne sont pas réutilisées


def scan_fiable(res) -> bool:
    """Une fiche n'est reprise que si l'IA a pu tout analyser (sinon on refait, au lieu de recopier un scan raté)."""
    if not isinstance(res, dict):
        return False
    ph = res.get("phrases") or []
    if not any(p.get("type") == "fait" for p in ph):
        return False
    if res.get("incomplet"):
        return False
    return not any((p.get("raison_inverifiable") or {}).get("code") == "non_analyse" for p in ph)


def scan_recent(lien: str, jours: int = 7):
    """Dernier scan réussi de la même vidéo (pour ne pas repayer l'analyse)."""
    cle_ = cle_video(lien)
    if not cle_:
        return None
    _ensure()
    rows = _exec("SELECT id, lien, nb_faits FROM scans WHERE cree > ? AND lien LIKE ? ORDER BY cree DESC LIMIT 10",
                 (max(time.time() - jours * 86400, VERSION_ANALYSE), f"%{cle_}%"), fetch=True) or []
    for r in rows:
        if cle_video(r[1]) == cle_ and (r[2] or 0) > 0 and scan_fiable(scan(r[0])):
            return r[0]
    return None


def transcription(lien: str, texte: str | None = None):
    """Transcriptions déjà faites, par vidéo (économise la transcription audio)."""
    cle_ = cle_video(lien)
    if not cle_:
        return None
    _exec("CREATE TABLE IF NOT EXISTS transcriptions (cle TEXT PRIMARY KEY, texte TEXT, cree DOUBLE PRECISION)")
    if texte is None:
        r = _exec("SELECT texte FROM transcriptions WHERE cle = ?", (cle_,), fetch=True)
        return r[0][0] if r else None
    _exec("INSERT INTO transcriptions (cle, texte, cree) VALUES (?, ?, ?) ON CONFLICT (cle) DO UPDATE SET "
          "texte = excluded.texte, cree = excluded.cree", (cle_, texte, time.time()))


def video_similaire(texte: str, sauf: str = "", jours: int = 30):
    """Même vidéo republiée par un autre compte (autre lien, même contenu) : on compare les transcriptions."""
    m1 = mots(texte)
    if len(m1) < 20:
        return None
    _exec("CREATE TABLE IF NOT EXISTS transcriptions (cle TEXT PRIMARY KEY, texte TEXT, cree DOUBLE PRECISION)")
    rows = _exec("SELECT cle, texte FROM transcriptions WHERE cree > ? ORDER BY cree DESC LIMIT 500",
                 (time.time() - jours * 86400,), fetch=True) or []
    meilleur, score_ = None, 0.0
    for c, t in rows:
        if c == sauf or not t:
            continue
        m2 = mots(t)
        if not m2:
            continue
        j = len(m1 & m2) / len(m1 | m2)
        if j > score_:
            meilleur, score_ = c, j
    return meilleur if score_ >= 0.7 else None  # 0,7 : une republication coupée au début reste reconnue


def personnalites(limite: int = 30) -> list:
    """Bilan par personnalité : faits vérifiés, note moyenne, part de faux."""
    rows = _exec("SELECT personne, MAX(nom), COUNT(*), AVG(note), "
                 "SUM(CASE WHEN note <= 4 THEN 1 ELSE 0 END), SUM(CASE WHEN note >= 7 THEN 1 ELSE 0 END) "
                 "FROM faits WHERE note IS NOT NULL AND personne <> '' AND COALESCE(origine, 'ia') <> 'factcheck' "
                 "GROUP BY personne", fetch=True) or []
    out = [{"personne": r[0], "nom": r[1] or r[0], "faits": int(r[2]), "moyenne": round(float(r[3]), 1),
            "faux": int(r[4] or 0), "vrais": int(r[5] or 0)} for r in rows if r[2]]
    return sorted(out, key=lambda x: -x["faits"])[:limite]
