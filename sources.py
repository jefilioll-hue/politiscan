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
             "conseil-constitutionnel.fr", "cour-des-comptes.fr", "info.gouv.fr"]
FIABLES = ["lemonde.fr", "afp.com", "franceinfo.fr", "francetvinfo.fr", "liberation.fr", "lefigaro.fr",
           "publicsenat.fr", "lcp.fr", "la-croix.com", "ouest-france.fr", "lesechos.fr", "20minutes.fr",
           "wikipedia.org", "euractiv.fr", "howtheyvote.eu", "factuel.afp.com", "tf1info.fr", "bfmtv.com"]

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


def fiabilite(url: str) -> int:
    d = domaine(url)
    if any(d.endswith(o) for o in OFFICIELS):
        return 3
    if any(d.endswith(f) for f in FIABLES):
        return 2
    return 1


# ---------------------------------------------------------------- 1. fact-checks publiés
def factchecks(query: str, n: int = 3) -> list:
    if not FACTCHECK_KEY:
        return []
    try:
        r = httpx.get("https://factchecktools.googleapis.com/v1alpha1/claims:search", timeout=15,
                      params={"query": query[:200], "languageCode": "fr", "pageSize": n, "key": FACTCHECK_KEY})
        if r.status_code != 200:
            ERRORS.append(f"factcheck HTTP {r.status_code}")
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


def votes_europeens(sujet_en: str, personnes: list, date: str = "", n: int = 4) -> list:
    """Votes par appel nominal (HowTheyVote.eu, intitulés en anglais) et position des personnes citées."""
    if not sujet_en:
        return []
    out = []
    try:
        r = httpx.get("https://howtheyvote.eu/api/votes/search", timeout=15, headers={"User-Agent": UA},
                      params={"q": sujet_en[:150], "page_size": 10})
        if r.status_code != 200:
            ERRORS.append(f"howtheyvote HTTP {r.status_code}")
            return []
        res = r.json().get("results") or []
        if date:  # les votes à la date annoncée d'abord
            res.sort(key=lambda v: 0 if (v.get("timestamp") or "")[:10] == date[:10] else 1)
        noms = [norm(p).split()[-1] for p in personnes if p and len(p.split()) >= 2]
        LIB = {"FOR": "POUR", "AGAINST": "CONTRE", "ABSTENTION": "ABSTENTION", "DID_NOT_VOTE": "ne pas voter"}
        for v in res[:n]:
            vid = v.get("id")
            d = httpx.get(f"https://howtheyvote.eu/api/votes/{vid}", timeout=15, headers={"User-Agent": UA}).json()
            pos = []
            for mv in d.get("member_votes", []):
                m = mv.get("member", {})
                if norm(m.get("last_name", "")) in noms:
                    pos.append(f"{m.get('first_name', '')} {m.get('last_name', '')} a voté "
                               f"{LIB.get(mv.get('position'), mv.get('position'))}")
            st = d.get("stats", {}).get("total", {})
            jour = (d.get("timestamp") or "")[:10]
            titre = d.get("display_title") or v.get("display_title", "")
            out.append({"titre": f"Parlement européen, vote du {jour} : {titre}",
                        "url": f"https://howtheyvote.eu/votes/{vid}", "type": "vote",
                        "texte": f"Vote officiel du {jour} sur « {titre} » "
                                 f"({d.get('description') or d.get('reference') or ''}). "
                                 f"Résultat : {d.get('result', '?')} ({st.get('FOR', '?')} pour, "
                                 f"{st.get('AGAINST', '?')} contre, {st.get('ABSTENTION', '?')} abstentions). "
                                 + ("; ".join(pos) + "." if pos else "Les personnes citées n'apparaissent pas dans ce vote.")})
    except Exception as e:
        ERRORS.append("howtheyvote : " + str(e)[:120])
    return out


# ---------------------------------------------------------------- 3. recherche web (URLs directes)
def recherche(query: str, n: int = 6, officiel: bool = False) -> list:
    """Recherche Bing (flux RSS gratuit, liens directs vers les articles)."""
    import xml.etree.ElementTree as ET
    q = query + (" (" + " OR ".join("site:" + s for s in OFFICIELS[:6]) + ")" if officiel else "")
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
def lire_page(url: str) -> str:
    try:
        r = httpx.get(url, timeout=12, follow_redirects=True,
                      headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"})
        if r.status_code != 200 or "html" not in r.headers.get("content-type", "html"):
            return ""
        import trafilatura
        return trafilatura.extract(r.text, include_comments=False, include_tables=True, favor_precision=True) or ""
    except Exception:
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


def preuves(citation: str, requete: str, personnes: list, max_pages: int = 3, vote: dict | None = None) -> list:
    """Retourne une liste de preuves : {titre, url, type, texte}, les plus fiables d'abord."""
    cible = mots(citation + " " + requete + " " + " ".join(personnes))
    out = []
    out += factchecks(citation)
    vote = vote or {}
    if str(vote.get("parlement", "")).startswith("europ") or EUROPE.search(citation + " " + requete):
        out += votes_europeens(vote.get("sujet_en") or "", personnes, vote.get("date") or "")

    cands = recherche(requete or citation, n=6, officiel=True) + recherche(requete or citation, n=6)
    vus, uniques = set(), []
    for c in cands:
        if c["url"] in vus or "news.google.com" in c["url"]:
            continue
        vus.add(c["url"])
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
    return out[:8]


def preuve_trouvee(citation: str, textes: list) -> bool:
    """La citation de preuve donnée par l'IA figure-t-elle vraiment dans une source ?"""
    c = mots(citation)
    if len(c) < 3:
        return False
    return any(len(c & mots(t)) / len(c) >= 0.7 for t in textes if t)
