"""Base de connaissances de PolitiScan, remplie à l'avance avec des sources officielles :

1. Tous les scrutins publics de l'Assemblée nationale (16e et 17e législatures) : résultat, vote de
   chaque groupe et de chaque député. Données ouvertes officielles (data.assemblee-nationale.fr),
   téléchargées une fois puis mises à jour chaque jour.
2. Les discours et interviews publiés par vie-publique.fr (service public), qui gardent les mots exacts
   des responsables politiques.
"""
import io
import json
import math
import os
import re
import threading
import time
import zipfile

import httpx

import memoire
import sources

AN = "https://data.assemblee-nationale.fr/static/openData/repository/{leg}"
LEGISLATURES = [int(x) for x in os.environ.get("AN_LEGISLATURES", "16,17").split(",") if x.strip()]
ETAT = {"en_cours": False, "erreurs": [], "derniere": 0.0, "message": ""}
_INDEX = {"lignes": None, "idf": {}, "acteurs": None, "groupes": None}
_LOCK = threading.Lock()


# ---------------------------------------------------------------- stockage
def _tables():
    memoire._exec("""CREATE TABLE IF NOT EXISTS scrutins_an (uid TEXT PRIMARY KEY, leg INTEGER, numero INTEGER,
        date TEXT, titre TEXT, sort TEXT, pour INTEGER, contre INTEGER, abst INTEGER, groupes TEXT, nominatif TEXT)""")
    memoire._exec("CREATE TABLE IF NOT EXISTS base_kv (cle TEXT PRIMARY KEY, val TEXT)")


def _kv(cle, val=None):
    if val is None:
        r = memoire._exec("SELECT val FROM base_kv WHERE cle = ?", (cle,), fetch=True)
        return r[0][0] if r else None
    memoire._exec("INSERT INTO base_kv (cle, val) VALUES (?, ?) ON CONFLICT (cle) DO UPDATE SET val = excluded.val",
                  (cle, val))


def _telecharger(url: str) -> zipfile.ZipFile:
    chemin = "/tmp/" + re.sub(r"[^A-Za-z0-9]+", "_", url)[-80:]
    with httpx.stream("GET", url, timeout=180, follow_redirects=True,
                      headers={"User-Agent": sources.UA}) as r:
        r.raise_for_status()
        with open(chemin, "wb") as f:
            for bloc in r.iter_bytes(1 << 16):
                f.write(bloc)
    return zipfile.ZipFile(chemin)


def _liste(x):
    if not x:
        return []
    return x if isinstance(x, list) else [x]


def _txt(x):
    if isinstance(x, dict):
        return x.get("#text") or ""
    return x or ""


# ---------------------------------------------------------------- synchronisation
def _sync_acteurs(force_historique: bool = False):
    """Noms des députés (PA…) et des groupes (PO…). L'énorme archive historique n'est relue que si la base est vide."""
    acteurs = json.loads(_kv("an_acteurs") or "{}")
    groupes = json.loads(_kv("an_groupes") or "{}")
    leg_courante = max(LEGISLATURES)
    urls = [f"{AN.format(leg=leg_courante)}/amo/deputes_actifs_mandats_actifs_organes/AMO10_deputes_actifs_mandats_actifs_organes.json.zip"]
    if force_historique or len(acteurs) < 500 or len(groupes) < 8:
        urls.append(f"{AN.format(leg=leg_courante)}/amo/tous_acteurs_mandats_organes_xi_legislature/"
                    "AMO30_tous_acteurs_tous_mandats_tous_organes_historique.json.zip")
        urls += [f"{AN.format(leg=leg)}/amo/deputes_actifs_mandats_actifs_organes/AMO10_deputes_actifs_mandats_actifs_organes.json.zip"
                 for leg in LEGISLATURES if leg != leg_courante]
    for url in urls:
        try:
            z = _telecharger(url)
        except Exception as e:
            ETAT["erreurs"].append(f"députés {url.rsplit('/', 1)[-1]} : {str(e)[:150]}")
            continue
        try:
            for nom in z.namelist():
                if not nom.endswith(".json"):
                    continue
                try:
                    d = json.loads(z.read(nom))
                except Exception:
                    continue
                if "acteur" in d:
                    a = d["acteur"]
                    uid = _txt(a.get("uid"))
                    ident = (a.get("etatCivil") or {}).get("ident") or {}
                    if uid:
                        acteurs[uid] = f"{_txt(ident.get('prenom'))} {_txt(ident.get('nom'))}".strip()
                elif "organe" in d:
                    o = d["organe"]
                    if _txt(o.get("codeType")) == "GP":
                        groupes[_txt(o.get("uid"))] = (_txt(o.get("libelleAbrev")) or _txt(o.get("libelleAbrege"))
                                                       or _txt(o.get("libelle")) or "")
        finally:
            _fermer(z)
    _kv("an_acteurs", json.dumps(acteurs, ensure_ascii=False))
    _kv("an_groupes", json.dumps(groupes, ensure_ascii=False))
    return acteurs, groupes


def _fermer(z):
    try:
        fn = z.filename
        z.close()
        if fn and os.path.exists(fn):
            os.remove(fn)
    except Exception:
        pass


def _ligne_scrutin(s: dict, leg: int, fallback_uid: str = ""):
    synth = (s.get("syntheseVote") or {}).get("decompte") or {}
    groupes, nominatif = [], {"P": [], "C": [], "A": [], "N": []}
    org = ((s.get("ventilationVotes") or {}).get("organe") or {}).get("groupes") or {}
    for g in _liste(org.get("groupe")):
        v = g.get("vote") or {}
        dv = v.get("decompteVoix") or {}
        groupes.append([_txt(g.get("organeRef")), _txt(v.get("positionMajoritaire")),
                        int(_txt(dv.get("pour")) or 0), int(_txt(dv.get("contre")) or 0),
                        int(_txt(dv.get("abstentions")) or 0)])
        dn = v.get("decompteNominatif") or {}
        for cle_json, lettre in (("pours", "P"), ("contres", "C"), ("abstentions", "A"), ("nonVotants", "N")):
            for vt in _liste((dn.get(cle_json) or {}).get("votant")):
                ref = str(_txt((vt or {}).get("acteurRef")))
                if ref.startswith("PA"):
                    nominatif[lettre].append(ref[2:])
    titre = str(_txt(s.get("titre")) or _txt((s.get("objet") or {}).get("libelle")) or "")
    uid = _txt(s.get("uid")) or fallback_uid
    return (uid, leg, int(_txt(s.get("numero")) or 0), str(_txt(s.get("dateScrutin"))), titre[:600],
            str(_txt((s.get("sort") or {}).get("code"))), int(_txt(synth.get("pour")) or 0),
            int(_txt(synth.get("contre")) or 0), int(_txt(synth.get("abstentions")) or 0), json.dumps(groupes),
            ";".join(k + ":" + ",".join(v) for k, v in nominatif.items() if v))


def _sync_scrutins():
    connus = {r[0] for r in memoire._exec("SELECT uid FROM scrutins_an", fetch=True) or []}
    ajoutes = 0
    leg_courante = max(LEGISLATURES)
    sql = """INSERT INTO scrutins_an (uid, leg, numero, date, titre, sort, pour, contre, abst, groupes, nominatif)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (uid) DO NOTHING"""
    for leg in sorted(LEGISLATURES, reverse=True):  # la législature en cours d'abord
        if leg < leg_courante:
            nb = (memoire._exec("SELECT COUNT(*) FROM scrutins_an WHERE leg = ?", (leg,), fetch=True) or [[0]])[0][0]
            if nb >= 3000:
                continue  # législature close déjà importée
        try:
            z = _telecharger(f"{AN.format(leg=leg)}/loi/scrutins/Scrutins.json.zip")
        except Exception as e:
            ETAT["erreurs"].append(f"scrutins {leg} : {str(e)[:150]}")
            continue
        try:
            lot = []
            for nom in z.namelist():
                uid = nom.rsplit("/", 1)[-1].replace(".json", "")
                if not nom.endswith(".json") or uid in connus:
                    continue
                try:
                    raw = json.loads(z.read(nom))
                    s = raw.get("scrutin") or raw
                    lot.append(_ligne_scrutin(s, leg, uid))
                except Exception as e:
                    ETAT["erreurs"].append(f"{uid} : {str(e)[:80]}")
                    continue
                if len(lot) >= 100:
                    ajoutes += _inserer(sql, lot)
                    lot = []
                    ETAT["message"] = f"législature {leg} : {ajoutes} scrutins ajoutés"
            ajoutes += _inserer(sql, lot)
        finally:
            _fermer(z)
    return ajoutes


def _inserer(sql, lot):
    if not lot:
        return 0
    with memoire._LOCK:
        c = memoire.conn()
        cur = c.cursor()
        cur.executemany(memoire._q(sql), lot)
        if not memoire.DB_URL:
            c.commit()
    return len(lot)


def synchroniser(force: bool = False):
    """Met à jour la base (au plus une fois par jour). Tourne en tâche de fond."""
    if ETAT["en_cours"]:
        return
    ETAT["en_cours"] = True
    try:
        _tables()
        derniere = float(_kv("an_sync") or 0)
        ETAT["derniere"] = derniere
        if not force and time.time() - derniere < 86400:
            return
        ETAT["erreurs"] = []
        ETAT["message"] = "téléchargement des scrutins"
        n = _sync_scrutins()  # les votes d'abord : c'est le plus utile si le serveur est interrompu
        ETAT["message"] = "téléchargement des députés"
        _sync_acteurs()
        if not ETAT["erreurs"] or n:
            _kv("an_sync", str(time.time()))
            ETAT["derniere"] = time.time()
        ETAT["message"] = f"terminé : {n} nouveaux scrutins"
        try:
            mx = memoire._exec("SELECT MAX(date), COUNT(*) FROM scrutins_an", fetch=True) or [[None, 0]]
            print(f"[base] mise à jour : {n} nouveaux scrutins ; dernier scrutin en base : {mx[0][0]} ({mx[0][1]} au total) ; "
                  f"erreurs : {ETAT['erreurs'][-3:]}", flush=True)
        except Exception:
            pass
        with _LOCK:
            _INDEX["lignes"] = None  # on recharge l'index à la prochaine recherche
    except Exception as e:
        ETAT["erreurs"].append("sync : " + str(e)[:200])
    finally:
        ETAT["en_cours"] = False
        for f in os.listdir("/tmp"):
            if f.endswith("_zip"):
                try:
                    os.remove("/tmp/" + f)
                except Exception:
                    pass


def verifier_fraicheur(date: str):
    """Vote plus récent que la base, ou base non mise à jour depuis 6 h : mise à jour en arrière-plan
    (au plus une fois par quart d'heure), pour ce scan si elle finit à temps, sinon pour les suivants."""
    try:
        if ETAT["en_cours"]:
            return
        ligne = memoire._exec("SELECT MAX(date) FROM scrutins_an", fetch=True) or [[None]]
        dernier = str(ligne[0][0] or "")[:10]
        trop_vieux = time.time() - float(_kv("an_sync") or 0) > 6 * 3600
        plus_recent = bool(date) and str(date)[:10] > dernier
        if (plus_recent or trop_vieux) and time.time() - float(_kv("an_sync_force") or 0) > 900:
            _kv("an_sync_force", str(time.time()))
            print(f"[base] rafraîchissement des scrutins (vote du {date or '?'}, dernier en base : {dernier})", flush=True)
            lancer_sync(force=True)
    except Exception as e:
        print("[base] fraîcheur :", str(e)[:120], flush=True)


def lancer_sync(force: bool = False):
    threading.Thread(target=synchroniser, args=(force,), daemon=True).start()


# ---------------------------------------------------------------- recherche
def _racine(w: str) -> str:
    w = w[:-1] if len(w) > 4 and w[-1] in "sx" else w
    return w[:8]


def _racines(t: str) -> set:
    return {_racine(w) for w in memoire.mots(t) if not w.isdigit()}


def _index():
    with _LOCK:
        if _INDEX["lignes"] is not None:
            return _INDEX
        rows = memoire._exec("SELECT uid, leg, numero, date, titre, sort, pour, contre, abst FROM scrutins_an",
                             fetch=True) or []
        lignes, df = [], {}
        for r in rows:
            rc = _racines(r[4])
            lignes.append((r, rc))
            for w in rc:
                df[w] = df.get(w, 0) + 1
        n = max(1, len(lignes))
        _INDEX["lignes"] = lignes
        _INDEX["idf"] = {w: math.log(n / c) for w, c in df.items()}
        _INDEX["acteurs"] = json.loads(_kv("an_acteurs") or "{}")
        _INDEX["groupes"] = json.loads(_kv("an_groupes") or "{}")
        return _INDEX


def _date_fr(d: str) -> str:
    try:
        a, m, j = d[:10].split("-")
        return f"{j}/{m}/{a}"
    except Exception:
        return d


POS = {"P": "pour", "C": "contre", "A": "abstention", "N": "non-votant"}


def scrutins(texte: str, personnes: list, date: str = "", n: int = 2) -> list:
    """Les scrutins de l'Assemblée qui correspondent le mieux à l'affirmation, avec les votes des groupes
    et des personnes citées."""
    try:
        ix = _index()
    except Exception as e:
        ETAT["erreurs"].append("index : " + str(e)[:150])
        return []
    if not ix["lignes"]:
        return []
    if re.search(r"\b(?:[3-9]|\d{2,})\s+amendements?|chaque\s+amendement|tous\s+les\s+amendements", texte, re.I):
        n = max(n, 5)  # une série d'amendements : on montre plusieurs scrutins
    notes = _classer(ix, texte, date)
    seuil = 5.5 if (date and notes and str(notes[0][1][3])[:7] == str(date)[:7]) else 7.0
    if notes and notes[0][0] >= seuil:
        return _formater(ix, notes, personnes, n)
    # Les titres officiels des amendements ne disent pas leur sujet (« amendement n° 40 de Mme Sas… ») :
    # avec une date précise, on donne les scrutins de ce jour-là, et l'IA les relie aux articles de presse.
    if date and len(str(date)) >= 10 and re.search(r"amendement|vot|scrutin|rejet|adopt", texte, re.I):
        jour = [(1.0, r) for r, _ in ix["lignes"] if str(r[3])[:10] == str(date)[:10]]
        if jour:
            return _formater(ix, jour[:8], personnes, 8)
    return []


# mots trop généraux pour reconnaître un vote précis
GENERIQUES = {_r for _r in ("vote", "voter", "votes", "contre", "pour", "abstention", "abstenu", "assemblee", "depute",
                            "deputes", "groupe", "amendement", "rassemblement", "national", "insoumis", "francais",
                            "france", "marine", "pen", "bardella", "jordan", "fois", "toujours", "jamais", "propose",
                            "proposition", "texte", "mesure", "mesures", "article")}


def _classer(ix, texte, date="", final_seul=False, mini=2):
    cible = _racines(texte) - {_racine(w) for w in GENERIQUES}
    idf = ix["idf"]
    notes = []
    for r, rc in ix["lignes"]:
        commun = cible & rc
        if len(commun) < mini:
            continue
        score = sum(idf.get(w, 0) for w in commun)
        if str(r[4]).lower().startswith("l'ensemble"):
            score *= 1.4  # le vote final d'un texte compte plus qu'un amendement
        if date and r[3][:7] == date[:7]:
            score *= 1.5
        if final_seul and not str(r[4]).lower().startswith(("l'ensemble", "la motion", "la proposition", "le projet")):
            continue
        notes.append((score, r))
    notes.sort(key=lambda x: -x[0])
    return notes


def _groupes(ix, uid):
    detail = memoire._exec("SELECT groupes, nominatif FROM scrutins_an WHERE uid = ?", (uid,), fetch=True)
    if not detail:
        return [], {}
    gs = [{"nom": ix["groupes"].get(ref) or ref, "position": pos or "", "pour": p_, "contre": c_, "abst": a_}
          for ref, pos, p_, c_, a_ in json.loads(detail[0][0] or "[]")]
    positions = {}
    for bloc in (detail[0][1] or "").split(";"):
        if ":" in bloc:
            lettre, ids = bloc.split(":", 1)
            for i in ids.split(","):
                positions[i] = POS.get(lettre, lettre)
    return gs, positions


def theme(texte: str, n: int = 6) -> list:
    """Les votes finaux de l'Assemblée sur un thème, avec la position de chaque groupe (onglet « Qui a dit quoi »)."""
    ix = _index()
    notes = _classer(ix, texte, final_seul=True, mini=1 if len(_racines(texte)) < 3 else 2)
    if not notes:
        return []
    haut = notes[0][0]
    out = []
    for score, r in notes[:n]:
        if score < 0.45 * haut:
            break
        uid, leg, numero, date_s, titre, sort, pour, contre, abst = r
        gs, _ = _groupes(ix, uid)
        gs = [g for g in gs if g["pour"] + g["contre"] + g["abst"] > 0]
        out.append({"numero": numero, "date": _date_fr(date_s), "titre": titre, "sort": sort, "pour": pour,
                    "contre": contre, "abst": abst, "groupes": gs,
                    "url": f"https://www.assemblee-nationale.fr/dyn/{leg}/scrutins/{numero}"})
    return out


def _vie_publique(texte: str, n: int = 8) -> list:
    """Moteur de recherche de vie-publique.fr (discours publics), puis Bing en secours."""
    out = []
    try:
        r = httpx.get("https://www.vie-publique.fr/discours", params={"search_api_fulltext": texte}, timeout=15,
                      follow_redirects=True, headers={"User-Agent": sources.UA, "Accept-Language": "fr-FR"})
        if r.status_code == 200:
            vus = set()
            motif = r'<a[^>]+href="(?:https://www\.vie-publique\.fr)?(/discours/\d+[^"#?]*)"[^>]*>(.*?)</a>'
            for href, inner in re.findall(motif, r.text, re.S):
                titre = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
                if href in vus or len(titre) < 15:
                    continue
                vus.add(href)
                out.append({"titre": titre[:220], "url": "https://www.vie-publique.fr" + href, "extrait": ""})
            if not out:
                i = r.text.find("/discours/")
                ETAT["erreurs"].append(f"vie-publique : 0 lien ({len(r.text)} car.) "
                                       + r.text[max(0, i - 200):i + 200].replace("\n", " "))
        else:
            ETAT["erreurs"].append(f"vie-publique HTTP {r.status_code}")
    except Exception as e:
        ETAT["erreurs"].append("vie-publique : " + str(e)[:120])
    if not out:
        out = [c for c in sources.recherche(f"vie-publique.fr discours {texte}", n=10) if "/discours/" in c["url"]]
    return out[:n]


def discours_theme(texte: str, n: int = 6) -> list:
    return [{"titre": c["titre"], "url": c["url"], "extrait": c.get("extrait", "")[:300]} for c in _vie_publique(texte, n)]


def _formater(ix, notes, personnes, n):
    acteurs = ix["acteurs"]
    cles_personnes = {memoire.cle(p): p for p in personnes if p}
    ids_personnes = {uid[2:]: nom for uid, nom in acteurs.items() if memoire.cle(nom) in cles_personnes}
    out = []
    haut = notes[0][0]
    for score, r in [x for x in notes[:n] if x[0] >= 0.7 * haut]:  # on écarte les résultats nettement moins proches
        uid, leg, numero, date_s, titre, sort, pour, contre, abst = r
        gs, positions = _groupes(ix, uid)
        groupes_txt = [f"{g['nom']} : {g['position'] or '?'} ({g['pour']} pour, {g['contre']} contre, {g['abst']} abst.)"
                       for g in gs]
        perso = [f"{nom} : {positions.get(i, 'absent(e) ou n’a pas pris part au vote')}"
                 for i, nom in ids_personnes.items()] if gs else []
        texte_preuve = (f"Scrutin public n°{numero} de l'Assemblée nationale ({leg}e législature) du {_date_fr(date_s)} "
                        f"sur {titre}. Résultat : {sort} — {pour} pour, {contre} contre, {abst} abstentions. "
                        f"Vote par groupe : {' ; '.join(groupes_txt)}.")
        if perso:
            texte_preuve += " Vote des personnes citées : " + " ; ".join(perso) + "."
        out.append({"titre": f"Assemblée nationale — scrutin n°{numero} du {_date_fr(date_s)}",
                    "url": f"https://www.assemblee-nationale.fr/dyn/{leg}/scrutins/{numero}",
                    "type": "vote", "texte": texte_preuve[:2500]})
    return out


def discours(citation: str, requete: str, personnes: list) -> list:
    """Discours et interviews officiels (vie-publique.fr) des personnes citées sur ce sujet."""
    if not personnes:
        return []
    cible = sources.mots(citation + " " + requete)
    out = []
    for p in personnes[:2]:
        res = _vie_publique(f"{p} {requete or citation[:120]}", n=8)
        res = [c for c in res if memoire.cle(p).split("-")[-1] in memoire.cle(c["titre"] + " " + c.get("extrait", ""))]
        for c in res[:1]:
            t = sources.lire_page(c["url"])
            ps = sources.passages(t, cible | sources.mots(p)) if t else []
            if ps:
                out.append({"titre": "Discours officiel (vie-publique.fr) : " + c["titre"][:150], "url": c["url"],
                            "type": "officiel", "texte": " […] ".join(ps)})
    return out


VOTE_NATIONAL = re.compile(r"vot|assembl|d[ée]put|loi\b|lois\b|amendement|projet de loi|proposition de loi|"
                           r"motion|censure|h[ée]micycle|parlement|rejet[ée]|oppos[ée]|adopt[ée]|scrutin", re.I)


# séries Insee vérifiées (titre officiel contrôlé, série toujours mise à jour)
INSEE = [  # identifiants vérifiés sur insee.fr le 07/12/2026 (séries « arrêtées » ignorées automatiquement)
    (re.compile(r"ch[oô]m", re.I), "001688527"),  # Taux de chômage au sens du BIT - Ensemble - France hors Mayotte - CVS
    (re.compile(r"inflation|prix\b|vie ch[eè]re|pouvoir d.achat|co[uû]t de la vie", re.I), "011814056"),  # IPC base 2025 hors tabac
    (re.compile(r"\bPIB\b|croissance|r[ée]cession", re.I), "011779995"),  # PIB annuel en volume, base 2020
    (re.compile(r"\bPIB\b|croissance|r[ée]cession", re.I), "011794860"),  # PIB trimestriel en volume, CVS-CJO
    (re.compile(r"emplois?\b|salari[ée]s|cr[ée]ations? d.emplois?", re.I), "001796852"),  # emploi salarié trimestriel, CVS
    (re.compile(r"marges? des entreprises|profits? des entreprises|taux de marge", re.I), "011793883"),  # taux de marge des SNF
    (re.compile(r"\bSMIC\b|salaire minimum", re.I), "000879877"),  # montant mensuel brut du SMIC (35 h)
    (re.compile(r"\bdette\b", re.I), "010777608"),  # dette publique au sens de Maastricht, en % du PIB
    (re.compile(r"solde migratoire|immigration nette|immigr[ée]s? (?:arriv|entr)", re.I), "001002693"),  # solde migratoire évalué
    (re.compile(r"naissances?|natalit[ée]|f[ée]condit[ée]", re.I), "000436391"),  # naissances vivantes par mois
    (re.compile(r"loyers?|\bIRL\b", re.I), "001515333"),  # indice de référence des loyers
]


def chiffres_insee(texte: str) -> list:
    out = []
    for motif, idbank in INSEE:
        if not motif.search(texte):
            continue
        for s in sources.insee_series([idbank], n=8):
            if "arrêtée" in s["titre"] or not s["valeurs"]:
                continue
            vals = " ; ".join(f"{p} : {v.replace('.', ',')}" for p, v in s["valeurs"][:8])
            out.append({"titre": "Insee — " + s["titre"][:120],
                        "url": f"https://www.insee.fr/fr/statistiques/serie/{idbank}", "type": "officiel",
                        "texte": f"Série officielle Insee « {s['titre']} » (unité : {s['unite']}). "
                                 f"Dernières valeurs, de la plus récente à la plus ancienne : {vals}."})
    return out


def preuves(citation: str, requete: str, personnes: list, vote: dict | None = None) -> list:
    vote = vote or {}
    out = []
    texte = citation + " " + requete
    try:
        out += chiffres_insee(texte)
    except Exception as e:
        ETAT["erreurs"].append("insee : " + str(e)[:120])
    if str(vote.get("parlement", "")).startswith("nation") or (
            VOTE_NATIONAL.search(texte) and not str(vote.get("parlement", "")).startswith("europ")):
        out += scrutins(texte, personnes, vote.get("date") or "")
    try:
        out += discours(citation, requete, personnes)
    except Exception as e:
        ETAT["erreurs"].append("discours : " + str(e)[:120])
    return out


def etat() -> dict:
    try:
        n = memoire._exec("SELECT leg, COUNT(*), MIN(date), MAX(date) FROM scrutins_an GROUP BY leg", fetch=True) or []
    except Exception:
        n = []
    return {"scrutins": [{"legislature": r[0], "nombre": r[1], "du": r[2], "au": r[3]} for r in n],
            "deputes": len(json.loads(_kv("an_acteurs") or "{}")) if n else 0,
            "en_cours": ETAT["en_cours"], "message": ETAT["message"],
            "derniere_maj": time.strftime("%d/%m/%Y %H:%M", time.localtime(ETAT["derniere"])) if ETAT["derniere"] else None,
            "erreurs": ETAT["erreurs"][-10:]}


def faits_theme(texte: str, limite: int = 12) -> list:
    """Faits déjà vérifiés (mémoire) sur ce thème, toutes personnes confondues."""
    cible = _racines(texte)
    rows = memoire._exec(f"SELECT {memoire.COLS} FROM faits ORDER BY cree DESC LIMIT 2000", fetch=True) or []
    besoin = 1 if len(cible) < 3 else 2
    notes = []
    for r in rows:
        commun = len(cible & _racines(r[2] + " " + (r[3] or "")))
        if commun >= besoin:
            notes.append((commun, r))
    notes.sort(key=lambda x: -x[0])
    return [memoire._row(r) for _, r in notes[:limite]]
