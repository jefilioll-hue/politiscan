# PolitiScan

Fiche de vérification d'une vidéo politique (Instagram, TikTok, YouTube) : faits notés sur 10,
opinions, ce qu'en pensent les autres camps, candidats 2027, transcription. Moteur : Gemini avec recherche Google.

Déploiement : Render, runtime Docker, offre gratuite.

Variables d'environnement :
- `GEMINI_API_KEY` : clé créée sur https://aistudio.google.com/apikey
- `ACCESS_CODE` : code à saisir pour lancer un scan (évite que d'autres utilisent ta clé)
- `GEMINI_MODEL` : optionnel, `gemini-flash-latest` par défaut
- `INSTAGRAM_COOKIES` : optionnel, cookies Instagram au format Netscape si Instagram bloque le serveur

Routes : `/` accueil · `/scan?url=…&code=…` (raccourci iPhone) · `POST /api/upload` (fichier vidéo, champ `mode=raccourci` pour recevoir l'adresse de la fiche en texte).
