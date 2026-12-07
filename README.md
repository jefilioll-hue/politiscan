# PolitiScan

Fiche de vérification d'une vidéo politique (Instagram, TikTok, YouTube) : faits notés sur 10,
opinions, ce qu'en pensent les autres camps, candidats 2027, transcription.

Moteur 100 % gratuit : transcription Groq Whisper, recherche DuckDuckGo + Wikipédia,
analyse par Gemini Flash-Lite puis Groq (bascule automatique quand un quota est atteint).

Déploiement : Render, runtime Docker, offre gratuite.

Variables d'environnement :
- `GROQ_API_KEY` : clé gratuite créée sur https://console.groq.com/keys (transcription + IA)
- `GEMINI_API_KEY` : optionnel, clé gratuite https://aistudio.google.com/apikey (IA prioritaire)
- `ACCESS_CODE` : code à saisir pour lancer un scan (évite que d'autres utilisent ta clé)
- `GEMINI_MODELS`, `GROQ_MODELS` : optionnels, listes de modèles séparés par des virgules
- `INSTAGRAM_COOKIES` : optionnel, cookies Instagram au format Netscape si Instagram bloque le serveur

Routes : `/` accueil · `/scan?url=…&code=…` (raccourci iPhone) · `POST /api/upload` (fichier vidéo, champ `mode=raccourci` pour recevoir l'adresse de la fiche en texte).
