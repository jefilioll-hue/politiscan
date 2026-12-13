"""Collecte de preuves pour PolitiScan.

1. Fact-checks déjà publiés (API Google Fact Check : AFP Factuel, Les Décodeurs, CheckNews…)
2. Votes officiels du Parlement européen (HowTheyVote.eu)
3. Recherche ciblée sur des sites officiels (Assemblée, Sénat, Insee, Vie publique, Légifrance…)
4. Lecture du texte complet des pages, puis sélection des passages pertinents
"""
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import httpx

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
FACTCHECK_KEY = (os.environ.get("GOOGLE_FACTCHECK_KEY") or os.environ.get("GEMINI_API_KEY") or "").strip()
ERRORS: list = []

OFFICIELS = ["assemblee-nationale.fr", "senat.fr", "insee.fr", "vie-publique.fr", "legifrance.gouv.fr",
             "interieur.gouv.fr", "europarl.europa.eu", "ec.europa.eu", "data.gouv.fr", "gouvernement.fr",
             "conseil-constitutionnel.fr", "cour-des-comptes.fr", "info.gouv.fr", "ccomptes.fr", "service-public.fr",
             "justice.gouv.fr", "conseil-etat.fr", "hatvp.fr", "arcom.fr", "ined.fr", "banque-france.fr",
             "defenseurdesdroits.fr", "cnil.fr", "elysee.fr", "europa.eu", "oecd.org", "who.int", "un.org",
             "ofii.fr", "ofpra.gouv.fr", "prefecturedepolice.interieur.gouv.fr", "statistiques.justice.gouv.fr"]
FIABLES = ["lemonde.fr", "afp.com", "franceinfo.fr", "francetvinfo.fr", "liberation.fr", "lefigaro.fr",
           "publicsenat.fr", "lcp.fr", "la-croix.com", "ouest-france.fr", "lesechos.fr", "20minutes.fr",
           "wikipedia.org", "euractiv.fr", "howtheyvote.eu", "factuel.afp.com", "tf1info.fr", "bfmtv.com", "leparisien.fr", "radiofrance.fr", "francebleu.fr", "france24.com", "rfi.fr",
           "courrierinternational.com", "les-surligneurs.com", "ipsos.com",
           "ifop.com", "elabe.fr", "contexte.com"]

# Médias engagés ou militants, de tous les bords, et sites de partis : jamais utilisés comme preuve d'un verdict
# (les sites de partis servent seulement à rapporter la raison donnée par un parti, champ « pourquoi »).
PARTISANS = ["bonpote.com", "lvsl.fr", "regards.fr", "contre-attaque.net", "revolutionpermanente.fr",
             "frustrationmagazine.fr", "blast-info.fr", "humanite.fr", "lemediatv.fr", "rapportsdeforce.fr",
             "valeursactuelles.com", "causeur.fr", "frontpopulaire.fr", "bvoltaire.fr", "boulevard-voltaire.fr",
             "breizh-info.com", "fdesouche.com", "ojim.fr", "lincorrect.org", "polemia.com", "epochtimes.fr",
             "francesoir.fr", "europe-israel.org", "lesalonbeige.fr", "riposte-laique.com", "egaliteetreconciliation.fr",
             "rassemblementnational.fr", "lafranceinsoumise.fr", "parti-socialiste.fr", "lesrepublicains.fr",
             "reconquete.app", "parti-renaissance.fr", "eelv.fr", "lesecologistes.fr", "pcf.fr", "horizonsleparti.fr",
             "medium.com", "substack.com", "over-blog.com", "wordpress.com", "blogspot.com"]

STOP = set("le la les un une des du de d l et ou en au aux a à pour par sur dans que qui est sont ce cette ces "
           "son sa ses leur leurs plus moins pas ne avec sans il elle ils elles on nous vous été être fait "
           "tout tous comme mais donc aussi très the of and to in".split())


def norm(t: str) -> str:
    return unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()


def mots(t: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]{3,}", norm(t)) if w not in STOP}


def domaine(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return (m.group(1).lower().removeprefix("www.") if m else "")


def partisan(url: str) -> bool:
    d = domaine(url)
    return any(d == p or d.endswith("." + p) for p in PARTISANS)


def fiabilite(url: str) -> int:
    """3 officiel, 2 média reconnu, 1 autre, 0 site engagé ou partisan (exclu des preuves)."""
    d = domaine(url)
    if partisan(url):
        return 0
    if any(d.endswith(o) for o in OFFICIELS) or d.endswith(".gouv.fr"):
        return 3
    if any(d.endswith(f) for f in FIABLES):
        return 2
    return 1


# ---------------------------------------------------------------- 1. fact-checks publiés
_FC_OFF = {"jusqu_a": 0.0}


def factchecks(query: str, n: int = 3) -> list:
    import time as _t
    if not FACTCHECK_KEY or _t.time() < _FC_OFF["jusqu_a"]:
        return []
    try:
        r = httpx.get("https://factchecktools.googleapis.com/v1alpha1/claims:search", timeout=15,
                      params={"query": query[:200], "languageCode": "fr", "pageSize": n, "key": FACTCHECK_KEY})
        if r.status_code != 200:
            ERRORS.append(f"factcheck HTTP {r.status_code}")
            if r.status_code in (400, 401, 403):  # clé refusée : inutile de réessayer à chaque fait
                _FC_OFF["jusqu_a"] = _t.time() + 6 * 3600
            return []
        out = []
        for c in r.json().get("claims", [])[:n]:
            for rev in c.get("claimReview", [])[:1]:
                url = rev.get("url", "")
                if url.startswith("https://"):
                    out.append({"titre": f"{rev.get('publisher', {}).get('name', 'Fact-check')} : {rev.get('title', '')}",
                                "url": url, "type": "factcheck",
                                "texte": f"Affirmation vérifiée : « {c.get('text', '')} » "
                                         f"(par {c.get('claimant', 'inconnu')}). "
                                         f"Verdict du fact-checkeur : {rev.get('textualRating', '?')}. "
                                         f"Date : {(rev.get('reviewDate') or '')[:10]}."})
        return out
    except Exception as e:
        ERRORS.append("factcheck : " + str(e)[:120])
        return []


# ---------------------------------------------------------------- 2. votes du Parlement européen
EUROPE = re.compile(r"europ|eurod[eé]put|strasbourg|bruxelles|parlement europ", re.I)


_VOTES = {"t": 0.0, "liste": []}
LIB = {"FOR": "POUR", "AGAINST": "CONTRE", "ABSTENTION": "ABSTENTION", "DID_NOT_VOTE": "n'a pas voté"}


def _liste_votes(jusqu_a: str = "") -> list:
    """Liste des votes, du plus récent au plus ancien, mise en cache 6 h. Remonte jusqu'à la date demandée."""
    import time as _t
    liste = _VOTES["liste"]
    trop_vieux = _t.time() - _VOTES["t"] > 6 * 3600
    plus_ancien = min((v["date"] for v in liste), default="9999")
    if liste and not trop_vieux and (not jusqu_a or plus_ancien <= jusqu_a):
        return liste
    liste, page = [], 1
    while page <= 40:
        try:
            r = httpx.get("https://howtheyvote.eu/api/votes", timeout=20, headers={"User-Agent": UA},
                          params={"page": page, "page_size": 100})
            d = r.json()
        except Exception as e:
            ERRORS.append("howtheyvote liste : " + str(e)[:100])
            break
        for v in d.get("results", []):
            liste.append({"id": v.get("id"), "date": (v.get("timestamp") or "")[:10],
                          "titre": v.get("display_title") or "",
                          "detail": " ".join(str(v.get(k) or "") for k in ("description", "amendment_subject", "reference"))})
        if not d.get("has_next") or not liste:
            break
        if jusqu_a and min(x["date"] for x in liste) < jusqu_a:
            break
        if not jusqu_a and page >= 3:
            break
        page += 1
    if liste:
        _VOTES.update(t=_t.time(), liste=liste)
    return liste


def _decaler(date: str, jours: int) -> str:
    import datetime as dt
    try:
        return (dt.date.fromisoformat(date[:10]) + dt.timedelta(days=jours)).isoformat()
    except ValueError:
        return ""


def _texte_vote(vid, personnes: list) -> dict | None:
    try:
        d = httpx.get(f"https://howtheyvote.eu/api/votes/{vid}", timeout=20, headers={"User-Agent": UA}).json()
    except Exception as e:
        ERRORS.append("howtheyvote vote : " + str(e)[:100])
        return None
    noms = {norm(p).split()[-1] for p in personnes if p and len(p.split()) >= 2}
    partis = {norm(p) for p in personnes if p and len(p.split()) == 1}  # « RN », « LFI »…
    pos, par_parti = [], {}
    for mv in d.get("member_votes", []):
        m = mv.get("member", {})
        lab = LIB.get(mv.get("position"), mv.get("position"))
        if norm(m.get("last_name", "")) in noms:
            pos.append(f"{m.get('first_name', '')} {m.get('last_name', '')} "
                       f"({(m.get('national_party') or {}).get('short_label', '')}) a voté {lab}")
        np_ = m.get("national_party") or {}
        if partis & {norm(np_.get("short_label", "")), norm(np_.get("label", ""))}:
            par_parti.setdefault(np_.get("short_label", ""), {}).setdefault(lab, 0)
            par_parti[np_.get("short_label", "")][lab] += 1
    st = (d.get("stats") or {}).get("total", {})
    jour = (d.get("timestamp") or "")[:10]
    titre = d.get("display_title") or ""
    amend = (f" Amendement n° {d.get('amendment_number')} : {d.get('amendment_subject')}."
             if d.get("amendment_number") else (" Vote sur l'ensemble du texte." if d.get("is_main") else ""))
    partis_txt = " ".join(f"Élus {k} : " + ", ".join(f"{n} {lab}" for lab, n in v.items()) + "."
                          for k, v in par_parti.items())
    return {"vid": vid, "reference": d.get("reference") or "", "date": jour,
            "titre": f"Parlement européen, vote du {jour} : {titre}" + (f" (am. {d.get('amendment_number')})" if d.get("amendment_number") else ""),
            "url": f"https://howtheyvote.eu/votes/{vid}", "type": "vote",
            "texte": f"Vote officiel nominatif du {jour} sur « {titre} ».{amend} "
                     f"Résultat : {d.get('result', '?')} ({st.get('FOR', '?')} pour, {st.get('AGAINST', '?')} contre, "
                     f"{st.get('ABSTENTION', '?')} abstentions). "
                     + ("; ".join(pos) + ". " if pos else "Les personnes citées n'apparaissent pas dans ce vote. ")
                     + partis_txt}


# ---------------------------------------------------------------- 2 bis. relevé officiel du Parlement européen
import threading as _th
_CACHE: dict = {}
_CACHE_LOCK = _th.Lock()


def _cache(cle, fn):
    with _CACHE_LOCK:
        if cle in _CACHE:
            return _CACHE[cle]
    val = fn()
    if val:  # on ne garde pas les échecs en cache
        with _CACHE_LOCK:
            _CACHE[cle] = val
    return val


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def releve_seance(date: str) -> list:
    """Votes nominatifs officiels d'une séance, via l'API Open Data du Parlement européen."""
    def ids(lst):
        return {str(x).rsplit("/", 1)[-1] for x in (lst or [])}

    def charger():
        url = f"https://data.europarl.europa.eu/api/v2/meetings/MTG-PL-{date}/decisions"
        try:
            r = httpx.get(url, timeout=60, follow_redirects=True,
                          headers={"User-Agent": "PolitiScan/1.0", "Accept": "application/ld+json"},
                          params={"format": "application/ld+json"})
            if r.status_code != 200:
                ERRORS.append(f"API PE {date} HTTP {r.status_code}")
                return []
            data = r.json().get("data", [])
        except Exception as e:
            ERRORS.append("API PE : " + str(e)[:120])
            return []
        votes = []
        for d in data:
            if "number_of_votes_favor" not in d and "had_voter_favor" not in d:
                continue
            lab = d.get("activity_label") or {}
            lib = lab.get("fr") or lab.get("en") or ""
            if not lib:
                ref = (d.get("referenceText") or {}).get("en", "")
                head = (d.get("headingLabel") or {}).get("fr", "")
                lib = f"{head} {ref}".strip()
            res = {}
            for cle, k in (("POUR", "favor"), ("CONTRE", "against"), ("ABSTENTION", "abstention")):
                res[cle] = {"nombre": int(d.get(f"number_of_votes_{k}") or len(d.get(f"had_voter_{k}") or [])),
                            "ids": ids(d.get(f"had_voter_{k}"))}
            issue = str(d.get("decision_outcome", "")).rsplit("/", 1)[-1]
            votes.append({"id": d.get("notation_votingId", ""), "libelle": lib, "res": res, "issue": issue})
        return votes
    return _cache(("rcv", date), charger)


def rapport_docx(typ: str, legis: str, annee: str, num: str) -> str:
    """Texte du rapport depuis le portail Open Data du Parlement européen (fichier Word, sans protection anti-robot)."""
    doc_id = f"{typ}-{legis}-{annee}-{num}"
    url = f"https://data.europarl.europa.eu/distribution/reds_iPlRp/{doc_id}/{doc_id}_fr.docx"
    try:
        r = httpx.get(url, timeout=40, follow_redirects=True, headers={"User-Agent": "PolitiScan/1.0"})
        if r.status_code != 200:
            ERRORS.append(f"docx {doc_id} HTTP {r.status_code}")
            return ""
        import io
        import zipfile
        import xml.etree.ElementTree as ET
        W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        xml = zipfile.ZipFile(io.BytesIO(r.content)).read("word/document.xml")
        lignes = []
        for p in ET.fromstring(xml).iter(W + "p"):  # paragraphes, y compris dans les tableaux, dans l'ordre
            t = "".join((e.text or "") if e.tag == W + "t" else ("\t" if e.tag == W + "tab" else "")
                        for e in p.iter() if e.tag in (W + "t", W + "tab"))
            if t.strip():
                lignes.append(t.replace("\t", " ").strip())
        return "\n".join(lignes)
    except Exception as e:
        ERRORS.append(f"docx {doc_id} : " + str(e)[:120])
        return ""


def paragraphes_rapport(reference: str) -> dict:
    """Texte des paragraphes (« 12 ») et considérants (« B ») d'un rapport A10-xxxx/AAAA, en français."""
    m = re.match(r"([AB])(\d+)-(\d+)/(\d{4})", reference or "")
    if not m:
        return {}
    url = f"https://www.europarl.europa.eu/doceo/document/{m.group(1)}-{m.group(2)}-{m.group(4)}-{m.group(3)}_FR.html"

    def charger():
        texte = rapport_docx(m.group(1), m.group(2), m.group(4), m.group(3)) or lire_page(url, secours=True)
        if not texte:
            ERRORS.append(f"rapport {reference} illisible")
            return {}
        paras, cle_cour, attente = {}, None, None
        for brut in texte.split("\n"):
            ligne = re.sub(r"^[>*#\-\s]+", "", brut.replace("**", "").replace("__", "")).strip()
            if ligne.startswith("|"):  # paragraphe présenté en tableau : | 12. | texte |
                cells = [c.strip() for c in ligne.strip("|").split("|")]
                cells = [c for c in cells if c and not re.fullmatch(r":?-{2,}:?", c)]
                if cells and re.fullmatch(r"(\d{1,3}|[A-Z]{1,3})\.?", cells[0]) and len(cells) > 1:
                    cle_cour = cells[0].rstrip(".")
                    paras.setdefault(cle_cour, " ".join(cells[1:]))
                    continue
                ligne = " ".join(cells)
            if attente and ligne:  # numéro seul sur sa ligne, texte à la ligne suivante
                paras.setdefault(attente, ligne)
                cle_cour, attente = attente, None
                continue
            if re.fullmatch(r"(\d{1,3}|[A-Z]{1,3})\.", ligne):
                attente = ligne.rstrip(".")
                continue
            mm = re.match(r"^(\d{1,3}|[A-Z]{1,3})\.\s+(.*)", ligne)
            if mm:
                cle_cour = mm.group(1)
                paras.setdefault(cle_cour, mm.group(2))
            elif cle_cour and ligne and cle_cour in paras and len(paras[cle_cour]) < 1500:
                paras[cle_cour] += " " + ligne
        _CACHE[("rapport_brut", reference)] = texte[:200000]
        return {"url": url, "paras": paras}
    return _cache(("rapport", reference), charger)


def votes_paragraphes(reference: str, date: str, citation: str, cibles: dict, partis: dict, n: int = 4) -> list:
    """Votes paragraphe par paragraphe du rapport, rapprochés de l'affirmation.
    cibles : {id_eurodéputé: "Prénom NOM"} ; partis : {"RN": {ids}}"""
    seance = [v for v in releve_seance(date) if reference in v["libelle"]]
    if not seance:
        return []
    rap = paragraphes_rapport(reference) or {}
    paras = rap.get("paras", {})
    cible = mots(citation)
    scored = []
    for v in seance:
        lib = v["libelle"]
        texte_para = ""
        mp = re.search(r"§\s*(\d+)", lib)
        mc = re.search(r"[Cc]onsid[ée]rant\s+([A-Z]{1,3})", lib)
        if mp:
            texte_para = paras.get(mp.group(1), "")
        elif mc:
            texte_para = paras.get(mc.group(1), "")
        score = len(cible & mots(texte_para + " " + lib))
        scored.append((score, v, texte_para))
    scored.sort(key=lambda x: -x[0])
    out = []
    for score, v, texte_para in scored[:n]:
        if score < 2 and out:
            break
        r = v["res"]
        pour, contre, abst = (r.get(k, {}).get("nombre", 0) for k in ("POUR", "CONTRE", "ABSTENTION"))
        positions = []
        for mid, nom in cibles.items():
            pos = next((k for k, d in r.items() if mid in d["ids"]), "n'a pas voté")
            positions.append(f"{nom} a voté {pos}")
        partis_txt = ""
        for parti, ids_ in partis.items():
            cpt = {k: len(ids_ & d["ids"]) for k, d in r.items() if ids_ & d["ids"]}
            if cpt:
                partis_txt += f" Élus {parti} : " + ", ".join(f"{c} {p}" for p, c in cpt.items()) + "."
        out.append({"titre": f"Parlement européen, vote officiel du {date} : {v['libelle']}",
                    "url": f"https://howtheyvote.eu/votes/{v['id']}" if v.get("id") else rap.get("url", ""),
                    "type": "vote",
                    # l'essentiel (résultat, votes des personnes) d'abord, le texte du paragraphe ensuite
                    "texte": f"Vote séparé officiel du {date}, {v['libelle']} ({v.get('issue', '')}). "
                             + f"Résultat : {pour} pour, {contre} contre, {abst} abstentions. Écart : {abs(pour - contre)} voix. "
                             + "; ".join(positions) + "." + partis_txt + " "
                             + (f"Texte du paragraphe voté : « {texte_para[:700]} »." if texte_para
                                else "Texte du paragraphe indisponible.")})
    return out


def membres(vote_id) -> list:
    """Eurodéputés (id officiel, nom, parti national) d'après un vote HowTheyVote."""
    def charger():
        try:
            d = httpx.get(f"https://howtheyvote.eu/api/votes/{vote_id}", timeout=20, headers={"User-Agent": UA}).json()
        except Exception:
            return []
        out = []
        for mv in d.get("member_votes", []):
            m = mv.get("member", {})
            np_ = m.get("national_party") or {}
            out.append({"id": str(m.get("id")), "nom": f"{m.get('first_name', '')} {m.get('last_name', '')}",
                        "last": norm(m.get("last_name", "")), "parti": np_.get("short_label") or "",
                        "parti_long": norm(np_.get("label", ""))})
        return out
    return _cache(("membres", vote_id), charger)


def votes_europeens(sujet_en: str, personnes: list, date: str = "", n: int = 5, citation: str = "",
                    rapport: dict | None = None) -> list:
    """Votes nominatifs du Parlement européen (HowTheyVote.eu) correspondant au sujet et à la date annoncés."""
    if not sujet_en and not date:
        return []
    cible = mots(sujet_en)
    cands = []
    dates = []
    if date and re.match(r"\d{4}-\d{2}-\d{2}", date):
        # la vidéo dit souvent « le 16 septembre » sans l'année : on essaie aussi les années récentes
        import time as _t
        auj = _t.strftime("%Y-%m-%d")
        an = int(auj[:4])
        dates = [date[:10]] + [f"{a}{date[4:10]}" for a in (an, an - 1) if f"{a}{date[4:10]}" != date[:10]]
        dates = [d for d in dates if d <= auj]
    for d in dates:
        liste = _liste_votes(_decaler(d, -3))
        debut, fin = _decaler(d, -2), _decaler(d, 2)
        for v in liste:
            if debut <= v["date"] <= fin:
                score = len(cible & mots(v["titre"] + " " + v["detail"])) + (2 if v["date"] == d else 0)
                cands.append((score, v["id"]))
    if sujet_en:
        try:
            r = httpx.get("https://howtheyvote.eu/api/votes/search", timeout=15, headers={"User-Agent": UA},
                          params={"q": sujet_en[:150], "page_size": 20})
            for v in r.json().get("results", []):
                sc = len(cible & mots(v.get("display_title", "")))
                if (v.get("timestamp") or "")[:4] >= "2024":
                    sc += 1  # législature en cours
                cands.append((sc, v.get("id")))
        except Exception as e:
            ERRORS.append("howtheyvote recherche : " + str(e)[:100])
    vus, choisis = set(), []
    for sc, vid in sorted(cands, key=lambda x: -x[0]):
        if vid in vus or sc < 1:
            continue
        vus.add(vid)
        choisis.append(vid)
        if len(choisis) >= n:
            break
    with ThreadPoolExecutor(max_workers=4) as ex:
        res = [r for r in ex.map(lambda vid: _texte_vote(vid, personnes), choisis) if r]
    # votes paragraphe par paragraphe du meilleur rapport trouvé (relevé officiel de la séance)
    ref0 = rapport if (rapport and rapport.get("reference")) else (res[0] if res else None)
    if rapport and rapport.get("reference") and not any(r.get("vid") == rapport.get("vid") for r in res):
        res = [rapport] + res
    if ref0 and citation and ref0.get("reference") and ref0.get("date"):
        mbs = membres(ref0["vid"])
        noms = {norm(p).split()[-1] for p in personnes if p and len(p.split()) >= 2}
        partis_cites = {norm(p) for p in personnes if p and len(p.split()) == 1}
        cibles = {m["id"]: m["nom"] for m in mbs if m["last"] in noms}
        partis = {}
        for m in mbs:
            if partis_cites & {norm(m["parti"]), m["parti_long"]} or (m["id"] in cibles and m["parti"]):
                partis.setdefault(m["parti"] or "?", set()).add(m["id"])
        res = votes_paragraphes(ref0["reference"], ref0["date"], citation, cibles, partis) + res[:2]
    return res


def rapport_principal(sujets: list, date: str, personnes: list) -> dict | None:
    """Le texte européen dont parle toute la vidéo (pour chercher chaque affirmation dans ses votes séparés)."""
    sujets = [x for x in sujets if x]
    if not sujets and not date:
        return None
    res = [r for r in votes_europeens(" ".join(sujets)[:200], personnes, date, n=8)
           if r.get("reference") and r.get("date")]
    if not res:
        return None
    import time as _t
    recents = [r for r in res if r.get("date", "") >= str(int(_t.strftime("%Y")) - 2)]
    res = recents or res
    cible = mots(" ".join(sujets))
    # le texte dont le titre recoupe le plus les sujets de toutes les affirmations
    return max(res, key=lambda r: (r.get("date") == date[:10], len(cible & mots(r.get("titre", ""))), r.get("date", "")))


# ---------------------------------------------------------------- 3. recherche web (URLs directes)
def recherche(query: str, n: int = 6, officiel: bool = False) -> list:
    """Recherche Bing (flux RSS gratuit, liens directs vers les articles)."""
    import xml.etree.ElementTree as ET
    lot = 0 if officiel is True else (int(officiel) - 1 if officiel else 0)  # officiel=2, 3… : autres lots de sites
    sites = OFFICIELS[lot * 6:(lot + 1) * 6] or OFFICIELS[:6]
    q = query + (" (" + " OR ".join("site:" + s for s in sites) + ")" if officiel else "")
    out = []
    try:
        r = httpx.get("https://www.bing.com/search", timeout=12, follow_redirects=True,
                      headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"},
                      params={"q": q, "format": "rss", "setlang": "fr", "cc": "FR", "count": n})
        if r.status_code != 200:
            ERRORS.append(f"bing HTTP {r.status_code}")
            return []
        for it in ET.fromstring(r.content).iter("item"):
            url = it.findtext("link") or ""
            if url.startswith("https://"):
                out.append({"titre": it.findtext("title") or "", "url": url,
                            "extrait": re.sub(r"<[^>]+>", "", it.findtext("description") or "")})
            if len(out) >= n:
                break
    except Exception as e:
        ERRORS.append("bing : " + str(e)[:120])
    return out


WIKI_UA = {"User-Agent": "PolitiScan/1.0 (https://github.com/jefilioll-hue/politiscan) httpx"}


def wikipedia(query: str, n: int = 1) -> list:
    try:
        r = httpx.get("https://fr.wikipedia.org/w/api.php", timeout=15, headers=WIKI_UA,
                      params={"action": "query", "list": "search", "srsearch": query, "format": "json",
                              "srlimit": n})
        titres = [x["title"] for x in r.json().get("query", {}).get("search", [])]
        out = []
        for t in titres:
            p = httpx.get("https://fr.wikipedia.org/w/api.php", timeout=15, headers=WIKI_UA,
                          params={"action": "query", "prop": "extracts", "explaintext": 1, "titles": t,
                                  "format": "json"}).json()
            txt = next(iter(p.get("query", {}).get("pages", {}).values()), {}).get("extract", "")
            out.append({"titre": "Wikipédia : " + t, "url": "https://fr.wikipedia.org/wiki/" + t.replace(" ", "_"),
                        "texte_complet": txt})
        return out
    except Exception as e:
        ERRORS.append("wikipedia : " + str(e)[:120])
        return []


# ---------------------------------------------------------------- 4. lecture des pages + passages
def lire_page(url: str, secours: bool = False) -> str:
    try:
        r = httpx.get(url, timeout=12, follow_redirects=True,
                      headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        if r.status_code == 200 and "html" in r.headers.get("content-type", "html"):
            import trafilatura
            t = trafilatura.extract(r.text, include_comments=False, include_tables=True, favor_precision=False) or ""
            if len(t) > 200:
                return t
    except Exception:
        pass
    if secours:  # page protégée contre les robots : lecteur public en secours
        try:
            r = httpx.get("https://r.jina.ai/" + url, timeout=45, headers={"Accept": "text/plain"})
            if r.status_code == 200:
                return r.text
            ERRORS.append(f"lecteur secours HTTP {r.status_code}")
        except Exception as e:
            ERRORS.append("lecteur secours : " + str(e)[:100])
    return ""


def passages(texte: str, cible: set, n: int = 2, taille: int = 420) -> list:
    """Découpe le texte en fenêtres et garde celles qui partagent le plus de mots avec l'affirmation."""
    phrases = re.split(r"(?<=[.!?])\s+|\n+", texte or "")
    fen, cur = [], ""
    for p in phrases:
        if len(cur) + len(p) > taille and cur:
            fen.append(cur.strip())
            cur = cur[-120:]  # chevauchement
        cur += " " + p
    if cur.strip():
        fen.append(cur.strip())
    notes = sorted(((len(cible & mots(f)), f) for f in fen), key=lambda x: -x[0])
    return [f for s, f in notes[:n] if s >= 2]


def url_utile(u: str) -> bool:
    """Écarte les pages qui ne sont pas des sources : blocage anti-robot de Google, redirections techniques."""
    u = (u or "").lower()
    return bool(u) and not any(k in u for k in ("google.com/sorry", "/sorry/index", "accounts.google.",
                                                "consent.google.", "consent.youtube."))


def preuves(citation: str, requete: str, personnes: list, max_pages: int = 3, vote: dict | None = None,
            rapport: dict | None = None, factcheck: bool = True) -> list:
    """Retourne une liste de preuves : {titre, url, type, texte}, les plus fiables d'abord."""
    cible = mots(citation + " " + requete + " " + " ".join(personnes))
    out = []
    if factcheck:
        out += factchecks(citation)
    vote = vote or {}
    if rapport or str(vote.get("parlement", "")).startswith("europ") or (
            EUROPE.search(citation + " " + requete) and vote.get("sujet_en")):
        out += votes_europeens(vote.get("sujet_en") or "", personnes, vote.get("date") or (rapport or {}).get("date", ""),
                               citation=citation + " " + requete, rapport=rapport)

    cands = recherche(requete or citation, n=6, officiel=True) + recherche(requete or citation, n=6)
    vus, uniques = set(), []
    for c in cands:
        if c["url"] in vus or "news.google.com" in c["url"] or not url_utile(c["url"]):
            continue
        vus.add(c["url"])
        if partisan(c["url"]):
            continue
        pert = len(cible & mots(c["titre"] + " " + c["extrait"]))
        if pert >= 2:
            uniques.append((fiabilite(c["url"]) * 10 + pert, c))
    uniques.sort(key=lambda x: -x[0])
    choisis = [c for _, c in uniques[:max_pages]]
    with ThreadPoolExecutor(max_workers=3) as ex:
        textes = list(ex.map(lambda c: lire_page(c["url"]), choisis))
    for c, t in zip(choisis, textes):
        ps = passages(t, cible) if t else []
        texte = " […] ".join(ps) if ps else c["extrait"][:300]
        if texte:
            out.append({"titre": c["titre"], "url": c["url"], "type": "officiel" if fiabilite(c["url"]) == 3 else "web",
                        "texte": texte})
    if len(out) < 3:
        for w in wikipedia(requete or citation):
            ps = passages(w.pop("texte_complet", ""), cible)
            if ps:
                out.append({**w, "type": "web", "texte": " […] ".join(ps)})
    return out[:9]


def preuve_trouvee(citation: str, textes: list) -> bool:
    """La citation de preuve donnée par l'IA figure-t-elle vraiment dans une source ?"""
    c = mots(citation)
    if len(c) < 3:
        return False
    return any(len(c & mots(t)) / len(c) >= 0.7 for t in textes if t)


# ---------------------------------------------------------------- 5. recherche Google via Gemini (quota gratuit mensuel)
GOOGLE_KEY = (os.environ.get("GOOGLE_SEARCH_KEY") or "").strip()  # clé d'un projet avec facturation, séparé
GOOGLE_MODEL = os.environ.get("GEMINI_SEARCH_MODEL", "").strip()  # vide : le plus récent disponible
GOOGLE_MAX_MOIS = int(os.environ.get("GOOGLE_SEARCH_MAX_MOIS", "4500"))
_GOOGLE_OFF = {"jusqu_a": 0.0}

PROMPT_GOOGLE = """Date du jour : {today}. Fais une recherche Google pour vérifier cette affirmation tirée d'une vidéo
politique française : « {citation} » (personnes concernées : {personnes}).
Réponds en français, en 3 à 6 phrases strictement factuelles : ce que disent les sources fiables (institutions,
votes officiels, statistiques publiques, grands médias, fact-checkeurs), avec les chiffres, dates, résultats de vote
et positions exactes. Nomme la source de chaque fait. Si l'affirmation reproche un vote ou une action à une personne
ou à un parti, ajoute la raison que cette personne ou ce parti a donnée publiquement (déclaration, explication de vote,
communiqué), avec qui l'a dit et où. Ne donne PAS de verdict. Si les sources ne permettent pas de trancher, dis-le
clairement."""


_GMOD = {"nom": None}


def _version(n: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", n)
    return float(m.group(1)) if m else 0.0


def modele_google() -> str:
    """Le modèle « flash » le plus récent et stable que la clé de recherche peut utiliser."""
    if _GMOD["nom"]:
        return _GMOD["nom"]
    nom = GOOGLE_MODEL
    try:
        from google import genai
        client = genai.Client(api_key=GOOGLE_KEY, http_options={"timeout": 90000})
        noms = [(m.name or "").replace("models/", "") for m in client.models.list()]
        bons = [n for n in noms if "flash" in n and not any(
            x in n for x in ("lite", "preview", "image", "tts", "audio", "live", "embedding", "thinking", "exp"))]
        bons = [n for n in bons if n not in _GMOD.get("refuses", set())]
        if bons and GOOGLE_MODEL not in bons:
            nom = max(bons, key=_version)
    except Exception as e:
        ERRORS.append("google modèles : " + str(e)[:100])
    _GMOD["nom"] = nom
    print("modèle de recherche Google :", nom, flush=True)
    return nom


REPROCHE = re.compile(r"vot[ée]|vote|contre|refus|rejet|bloqu|s'oppos|abstien|abstenu|mais\b|pourtant|alors que|promet|veut|prétend", re.I)


def raisons(citation: str, requete: str, personnes: list, max_pages: int = 2) -> list:
    """Quand une affirmation reproche un vote ou un acte à une personne/un parti : cherche la raison
    qu'ils ont donnée eux-mêmes (explication de vote, communiqué, interview). Ne sert jamais à noter."""
    if not personnes or not REPROCHE.search(citation):
        return []
    sujet = " ".join((requete or citation).split()[:12])
    q = f"{personnes[0]} explique pourquoi vote contre justification explication de vote {sujet}"
    cible = mots(citation + " " + " ".join(personnes[:2])) | {"explique", "justifie", "raison", "estime", "considère", "dénonce"}
    cands = recherche(q, n=6, officiel=True) + recherche(q, n=6)
    vus, choisis = set(), []
    for c in cands:
        if c["url"] in vus or "news.google.com" in c["url"] or not url_utile(c["url"]):
            continue
        vus.add(c["url"])
        pert = len(cible & mots(c["titre"] + " " + c["extrait"]))
        if pert >= 3:
            choisis.append((fiabilite(c["url"]) * 10 + pert, c))
    choisis = [c for _, c in sorted(choisis, key=lambda x: -x[0])[:max_pages]]
    with ThreadPoolExecutor(max_workers=2) as ex:
        textes = list(ex.map(lambda c: lire_page(c["url"]), choisis))
    out = []
    for c, t in zip(choisis, textes):
        ps = passages(t, cible, n=2, taille=500) if t else []
        texte = " […] ".join(ps) if ps else c["extrait"][:400]
        if texte:
            out.append({"titre": c["titre"], "url": c["url"], "type": "raison", "texte": texte})
    return out


def recherche_ddg(query: str, n: int = 6) -> list:
    """DuckDuckGo (page HTML, gratuite) : second moteur quand Bing ne donne rien."""
    import urllib.parse as up
    out = []
    try:
        r = httpx.post("https://html.duckduckgo.com/html/", data={"q": query, "kl": "fr-fr"}, timeout=12,
                       follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        if r.status_code != 200:
            ERRORS.append(f"ddg HTTP {r.status_code}")
            return []
        for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|$)', r.text, re.S):
            url = m.group(1)
            if "uddg=" in url:
                url = up.unquote(url.split("uddg=")[1].split("&")[0])
            if not url.startswith("https://"):
                continue
            sn = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', m.group(3), re.S)
            out.append({"titre": re.sub(r"<[^>]+>", "", m.group(2)).strip(),
                        "url": url, "extrait": re.sub(r"<[^>]+>", "", sn.group(1)).strip() if sn else ""})
            if len(out) >= n:
                break
    except Exception as e:
        ERRORS.append("ddg : " + str(e)[:120])
    return out


def _requetes(citation: str, personnes: list) -> list:
    """Trois formulations différentes de la même affirmation."""
    c = re.sub(r"\s+", " ", citation).strip()
    chiffres = re.findall(r"\d[\d\s.,]*\s?(?:%|milliards?|millions?|euros?|€)?", c)
    chiffres = [x.strip() for x in chiffres if x.strip()][:3]
    noms = re.findall(r"\b[A-ZÉÈ][\wéèêàç-]{3,}\b", c)[:4]
    mots_cles = [w for w in re.findall(r"[\wéèêàùçô-]{5,}", c) if w.lower() not in
                 {"cette", "leurs", "alors", "toujours", "depuis", "parce", "comme", "entre", "selon"}][:7]
    q1 = c[:180]
    q2 = " ".join(dict.fromkeys(list(personnes[:1]) + noms + chiffres + mots_cles))[:160] + " statistiques officielles chiffres"
    q3 = " ".join(dict.fromkeys(chiffres + mots_cles[:5]))[:140] + " source rapport étude"
    return [q for q in dict.fromkeys([q1, q2, q3]) if len(q) > 12]


def chasse(citation: str, personnes: list, max_pages: int = 5) -> list:
    """Dernier recours gratuit pour un fait resté sans verdict : 3 formulations, 2 moteurs, plus de pages lues."""
    cible = mots(citation + " " + " ".join(personnes))
    import time as _t
    cands = []
    reqs = _requetes(citation, personnes)
    for k, q in enumerate(reqs):  # Bing : quelques requêtes espacées (trop d'un coup = blocage)
        cands += recherche(q, n=8)
        if k == 0:
            cands += recherche(q, n=5, officiel=True)
        _t.sleep(0.6)
    for q in reqs[:2]:  # DuckDuckGo toujours en complément
        cands += recherche_ddg(q, n=8)
        _t.sleep(0.6)
    try:  # Wikipédia en dernier filet
        cands += [{"titre": w.get("titre", ""), "url": w.get("url", ""), "extrait": (w.get("texte_complet") or "")[:400]}
                  for w in wikipedia(reqs[1] if len(reqs) > 1 else citation)]
    except Exception:
        pass
    vus, notes = set(), []
    for c in cands:
        if c["url"] in vus or "news.google.com" in c["url"] or not url_utile(c["url"]):
            continue
        vus.add(c["url"])
        if partisan(c["url"]):
            continue
        pert = len(cible & mots(c["titre"] + " " + c["extrait"]))
        if pert >= 1:
            notes.append((pert * 3 + fiabilite(c["url"]) * 4, c))
    choisis = [c for _, c in sorted(notes, key=lambda x: -x[0])[:max_pages]]
    if not cands:
        ERRORS.append("chasse : aucun résultat des moteurs")
    with ThreadPoolExecutor(max_workers=3) as ex:
        textes = list(ex.map(lambda c: lire_page(c["url"], secours=True), choisis))
    out = []
    for c, t in zip(choisis, textes):
        ps = passages(t, cible, n=3, taille=500) if t else []
        texte = " […] ".join(ps) if ps else (c["extrait"] or "")[:400]
        if texte:
            out.append({"titre": c["titre"], "url": c["url"], "type": "officiel" if fiabilite(c["url"]) == 3 else "web",
                        "texte": texte})
    return out


AN_SITE = "https://www.assemblee-nationale.fr"


def _get_html(url: str, timeout: int = 15) -> str:
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True,
                      headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        return r.text if r.status_code == 200 else ""
    except Exception as e:
        ERRORS.append("an : " + str(e)[:100])
        return ""


def _texte_html(html: str) -> str:
    try:
        import trafilatura
        t = trafilatura.extract(html, include_comments=False, include_tables=False, favor_recall=True) or ""
        if len(t) > 200:
            return t
    except Exception:
        pass
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    import html as _h
    return re.sub(r"[ \t]+", " ", _h.unescape(t))


def _extrait_debat(texte: str, numero_amdt: str = "", final: bool = False, taille: int = 3500) -> str:
    """Le passage du compte rendu qui précède le scrutin : débat sur l'amendement, ou explications de vote."""
    t = re.sub(r"\n\s*\n+", "\n", texte or "")
    fins = [m.start() for m in re.finditer(r"Voici le r[ée]sultat du scrutin|Je mets aux voix", t)]
    debut = -1
    if numero_amdt:
        motif = rf"amendements?\s+(?:n[°o]s?\s*)?(?:[\d\s,et]*\b){numero_amdt}\b|n[°o]s?\s*(?:[\d\s,et]*\b){numero_amdt}\b"
        m = re.search(motif, t, re.I)
        debut = m.start() if m else -1
    if debut < 0 and final:
        m = re.search(r"Explications? de vote|VOTE SUR L.ENSEMBLE|vote sur l.ensemble", t, re.I)
        debut = m.start() if m else -1
    if debut < 0:
        return ""
    fin = next((f for f in fins if f > debut + 200), min(len(t), debut + taille))
    return t[debut:min(fin + 300, debut + taille)].strip()


def debat_scrutin(url_scrutin: str, citation: str = "") -> list:
    """À partir d'une page de scrutin de l'Assemblée : l'exposé de l'amendement (raison de ses auteurs) et le passage
    du compte rendu de séance juste avant le vote (interventions des groupes). Preuves de type « raison »."""
    if "assemblee-nationale.fr" not in (url_scrutin or "") or "/scrutins/" not in url_scrutin:
        return []
    clef = ("debat", url_scrutin)
    if clef in _CACHE:
        return _CACHE[clef]
    html = _get_html(url_scrutin)
    if not html:
        return []
    out = []
    page = _texte_html(html)
    titre_scr = re.search(r"Scrutin public n[°o]\s*\d+[^\n]{0,400}", page)
    titre_scr = titre_scr.group(0).strip() if titre_scr else ""
    m_amdt = re.search(r"amendement n[°o]\s*(\d+)", titre_scr, re.I)
    num = m_amdt.group(1) if m_amdt else ""
    final = bool(re.search(r"l.ensemble", titre_scr, re.I))
    liens = re.findall(r'href="([^"]+)"', html)
    l_cr = next((l for l in liens if "/comptes-rendus/seance/" in l or "crSeanceRedirect" in l), "")
    l_am = next((l for l in liens if "/amendements/" in l), "")
    if l_am:  # exposé sommaire : la raison donnée par les auteurs de l'amendement
        u = l_am if l_am.startswith("http") else AN_SITE + l_am
        ta = _texte_html(_get_html(u))
        m = re.search(r"Expos[ée] sommaire\s*(.{80,1800}?)(?:\n\s*\n|Partager|Imprimer|$)", ta, re.S | re.I)
        auteurs = re.search(r"pr[ée]sent[ée] par\s*([^\n]{3,200})", ta, re.I)
        if m:
            out.append({"titre": f"Exposé de l'amendement n°{num}" + (f" ({auteurs.group(1).strip()[:120]})" if auteurs else ""),
                        "url": u, "type": "raison",
                        "texte": "Raison donnée par les auteurs de l'amendement : " + re.sub(r"\s+", " ", m.group(1)).strip()[:1500]})
    if l_cr:  # compte rendu de séance : ce qu'ont dit les groupes juste avant le vote
        u = l_cr if l_cr.startswith("http") else AN_SITE + l_cr
        ext = _extrait_debat(_texte_html(_get_html(u, timeout=25)), num, final)
        if ext:
            out.append({"titre": "Compte rendu de la séance (débat avant le vote)", "url": u, "type": "raison",
                        "texte": "Débat en séance juste avant ce scrutin (les orateurs sont annoncés par « La parole est à… ») : "
                                 + re.sub(r"\s+", " ", ext)[:3500]})
    _CACHE[clef] = out
    return out


def recherche_google(citation: str, personnes: list, compteur=None) -> list:
    """Une requête Gemini avec l'outil Google Search ; renvoie la synthèse sourcée comme preuve."""
    import time as _t
    if not GOOGLE_KEY or _t.time() < _GOOGLE_OFF["jusqu_a"]:
        return []
    mois = _t.strftime("google-%Y-%m")
    if compteur and compteur(mois, 0) >= GOOGLE_MAX_MOIS:
        ERRORS.append("google : quota mensuel atteint")
        return []
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=GOOGLE_KEY, http_options={"timeout": 90000})
        r = None
        for essai in range(3):  # 503 « forte demande » : souvent passager, on réessaie
            try:
                r = client.models.generate_content(
                    model=modele_google(),
                    contents=PROMPT_GOOGLE.format(today=_t.strftime("%d/%m/%Y"), citation=citation[:400],
                                                  personnes=", ".join(personnes) or "non précisées"),
                    config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]))
                break
            except Exception as e503:
                if essai < 2 and any(x in str(e503) for x in ("503", "UNAVAILABLE", "overloaded")):
                    _t.sleep(6 * (essai + 1))
                    continue
                raise
        gm = r.candidates[0].grounding_metadata if r.candidates else None
        if compteur:  # compte les vraies requêtes Google lancées (une question peut en déclencher plusieurs)
            compteur(mois, max(1, len(getattr(gm, "web_search_queries", None) or [])))
        texte = (r.text or "").strip()
        liens = []
        for ch in (getattr(gm, "grounding_chunks", None) or [])[:5]:
            if ch.web and ch.web.uri:
                liens.append({"titre": ch.web.title or "", "url": ch.web.uri})
        if not texte or not liens:
            return []

        def vrai_lien(l):  # les liens Google sont des redirections : on récupère l'adresse réelle
            try:
                rr = httpx.get(l["url"], timeout=10, follow_redirects=True, headers={"User-Agent": UA})
                u = str(rr.url)
                if not url_utile(u):  # page anti-robot de Google : la vraie adresse est dans « continue= »
                    from urllib.parse import urlparse, parse_qs
                    u = (parse_qs(urlparse(u).query).get("continue") or [""])[0]
                    for h in getattr(rr, "history", []) or []:
                        hu = str(h.url)
                        if not u and url_utile(hu) and "vertexaisearch" not in hu:
                            u = hu
                return {"titre": l["titre"], "url": u or l["url"]}
            except Exception:
                return l
        with ThreadPoolExecutor(max_workers=5) as ex:
            liens = list(ex.map(vrai_lien, liens))
        liens = [l for l in liens if not partisan(l["url"])]
        if not liens:
            ERRORS.append("google : uniquement des sources engagées, ignorées")
            return []
        return [{"titre": f"Recherche Google : {', '.join(l['titre'] for l in liens[:3])}",
                 "url": liens[0]["url"], "type": "google", "texte": texte[:1500], "liens": liens}]
    except Exception as e:
        m = str(e)
        if "404" in m or "NOT_FOUND" in m:  # modèle retiré : on en choisit un autre au prochain appel
            _GMOD.setdefault("refuses", set()).add(_GMOD.get("nom") or "")
            _GMOD["nom"] = None
        elif any(x in m for x in ("429", "RESOURCE_EXHAUSTED", "403", "PERMISSION", "billing", "FAILED_PRECONDITION")):
            _GOOGLE_OFF["jusqu_a"] = _t.time() + 3600  # désactivé 1 h (quota ou facturation non activée)
        ERRORS.append("google : " + m[:160])
        return []


# ---------------------------------------------------------------- 6. chiffres officiels de l'Insee (API BDM, gratuite)
def insee_series(idbanks: list, n: int = 4) -> list:
    """Dernières valeurs de séries Insee (API BDM SDMX, gratuite et sans clé), avec leur titre officiel."""
    import xml.etree.ElementTree as ET
    if not idbanks:
        return []
    clef = ("insee", tuple(idbanks), n)
    if clef in _CACHE:
        return _CACHE[clef]
    try:
        r = httpx.get("https://bdm.insee.fr/series/sdmx/data/SERIES_BDM/" + "+".join(idbanks),
                      params={"lastNObservations": n}, timeout=20, headers={"User-Agent": UA})
        if r.status_code != 200:
            ERRORS.append(f"insee HTTP {r.status_code}")
            return []
        out = []
        for s in ET.fromstring(r.content).iter():
            if not s.tag.endswith("Series"):
                continue
            obs = [(o.get("TIME_PERIOD"), o.get("OBS_VALUE")) for o in s if o.tag.endswith("Obs")]
            obs = sorted([o for o in obs if o[1] not in (None, "NaN")], reverse=True)
            out.append({"idbank": s.get("IDBANK"), "titre": s.get("TITLE_FR") or "", "unite": s.get("UNIT_MEASURE") or "",
                        "valeurs": obs})
        _CACHE[clef] = out
        return out
    except Exception as e:
        ERRORS.append("insee : " + str(e)[:120])
        return []
