# 🐐 Genius Open Admin Tool (GOAT)

![Version](https://img.shields.io/badge/version-Pre--Alpha-amber)
![Python](https://img.shields.io/badge/python-3.11+-blue)
![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)
![License](https://img.shields.io/badge/license-MIT-emerald)

> **« Projet amateur visant à faciliter l'administration de serveurs Minecraft et à la rendre accessible. »**

GOAT est un panel local sous Windows pour déployer, administrer et superviser des
serveurs **Minecraft Java Edition**. Pas d'abonnement, pas de compte à créer, pas de
télémétrie : une interface web, un mot de passe, et toutes vos instances au même endroit.

---

## 🚀 Fonctionnalités

- **Déploiement automatisé :** téléchargement des versions et chargeurs officiels
  (**Vanilla, Forge, NeoForge, Sponge**), validation de l'EULA et génération de
  `server.properties`.
- **Import de serveurs existants :** un dossier déjà installé sur le disque peut être
  repris sans réinstallation (chemin absolu).
- **Console temps réel :** logs JVM diffusés par WebSocket et commandes RCON
  interactives.
- **Éditeur `server.properties` :** édition avec recherche intégrée et synchronisation
  automatique des ports et du mot de passe RCON.
- **Supervision :** métriques CPU/RAM de la machine et des processus JVM, avec
  graphiques dynamiques.
- **Python Toolbox :** exécution de scripts maison, sauvegardes de mondes, inventaire
  de dossiers, le tout depuis le navigateur.
- **Accès protégé :** mot de passe unique, session signée, panel fermé par défaut au
  réseau local.
- **Guide intégré :** une page `/guide.html` accompagne la prise en main.

---

## 📦 Téléchargement

Les installeurs Windows sont publiés dans les
[releases GitHub](https://github.com/Thox6w7/GOAT---Genius-Open-Admin-Tool/releases).

Télécharge
[`GOAT_Setup_PreAlpha.exe`](https://github.com/Thox6w7/GOAT---Genius-Open-Admin-Tool/releases/download/v0.1.0-prealpha/GOAT_Setup_PreAlpha.exe),
puis lance-le. Les fichiers existants (`servers.json`, `servers/`, `backups/`) ne sont
pas écrasés par une mise à jour.

> L'installeur n'est pas signé : Windows SmartScreen peut afficher un avertissement au
> premier lancement. Le code source reste disponible pour compiler soi-même.

---

## 🛠️ Installation & lancement (développement)

```bash
# Cloner le dépôt
git clone https://github.com/Thox6w7/GOAT---Genius-Open-Admin-Tool.git
cd GOAT---Genius-Open-Admin-Tool

# Créer et activer l'environnement virtuel
python -m venv .venv
.venv\Scripts\activate

# Installer les dépendances
pip install -r requirements.txt

# Lancer l'application en mode dev
python main.py
```

Le panel écoute sur `http://localhost:8000`. Au premier lancement, la page de connexion
propose de définir le mot de passe du panel (8 caractères minimum, stocké haché en
PBKDF2-SHA256 dans `auth.json`).

### Accès depuis le réseau local

```bat
:: SERVER_HOST n'est pas défini par défaut : écoute locale uniquement.
:: Pour ouvrir le panel au réseau, indique ici l'interface d'écoute à exposer.
set SERVER_HOST=<interface-reseau>
set SERVER_PORT=8000
python main.py
```

L'authentification reste obligatoire. La configuration initiale du mot de passe doit
être faite depuis la machine hôte (premier démarrage en local), puis le panel est
accessible depuis les autres appareils du réseau.

---

## 🟩 Minecraft (Java Edition)

L'onglet **Minecraft** (`/minecraft.html`) gère les serveurs Java, moddés ou non.

- **Création en 1 clic :** choix du chargeur (**Vanilla, Forge, NeoForge, Sponge**), de
  la version et de la RAM. Les listes de versions sont récupérées depuis les API
  officielles (`GET /api/mc/remote-versions`) ; `eula=true` est écrit automatiquement et
  `server.properties` est prérempli (ports, RCON, mot de passe).
- **Ports automatiques :** les ports de jeu et RCON sont incrémentés pour éviter les
  collisions entre plusieurs instances.
- **RAM :** la valeur `-Xmx` est appliquée au lanceur et peut être modifiée depuis
  l'interface (`POST /api/mc/servers/ram`).
- **Import :** un serveur existant est ajouté via son chemin absolu, avec détection de
  `run.bat` ou `server.jar` (`POST /api/mc/servers/import`).
- **Console :** logs JVM en direct par WebSocket et commandes RCON
  (`POST /api/mc/command`). La difficulté se change directement
  (`POST /api/mc/difficulty`).
- **Éditeur `server.properties` :** lecture et écriture avec recherche intégrée
  (`GET` / `POST /api/mc/properties`).
- **Arrêt :** arrêt propre par RCON, ou arrêt d'urgence (*panic*) qui tue le processus
  si le serveur ne répond plus.
- **Sauvegardes :** le script `backup_world.py` de la Toolbox crée une archive ZIP
  horodatée du dossier `world`.

---

## 📊 Dashboard

Le **Dashboard** (`/dashboard.html`) affiche en temps réel l'utilisation CPU et la
mémoire de la machine hôte ainsi que des serveurs Minecraft (globalement ou par instance),
avec des graphiques dynamiques alimentés par le WebSocket `/ws/telemetry`.

---

## 🧰 Python Toolbox

L'onglet **Python Toolbox** (`/toolbox.html`) liste automatiquement les fichiers `.py`
présents dans `scripts/` et permet de les exécuter sans passer par un terminal.

- **Liste des scripts :** `GET /api/scripts` renvoie le nom, la taille, la date de
  modification et la description extraite de la docstring (sans exécuter le script).
- **Sélection des dossiers :** `GET /api/fs/directories` renvoie les mondes Minecraft,
  les serveurs enregistrés et les dossiers du panel. L'interface les propose dans deux
  menus déroulants : le premier remplit le premier argument du script sélectionné
  (limité aux mondes pour `backup_world.py`), le second alimente le chemin de
  l'inventaire. La saisie manuelle d'un chemin reste toujours possible.
- **Exécution :** `POST /api/scripts/run` avec `{"script_name": "...", "args": ["..."]}`.
  Les arguments sont saisis un par ligne dans l'interface et transmis dans l'ordre.
  Le script s'exécute depuis la racine du panel ; `stdout`, `stderr` et le code de
  sortie sont affichés dans la console.
- **Limites :** 32 arguments maximum, 1 024 caractères par argument, 8 192 au total,
  délai de 5 minutes (variable `GOAT_SCRIPT_TIMEOUT`) et 1 Mo de sortie conservé par
  flux (variable `GOAT_SCRIPT_MAX_OUTPUT`). Le processus est tué si le délai expire.
- **Inventaire :** `GET /api/fs/export-listing?target_dir=<chemin>` génère un fichier
  texte (50 000 entrées maximum) téléchargeable depuis l'onglet.

Scripts fournis :

```bash
# Sauvegarde ZIP de <panel>/backups/backup_<serveur>_<date>.zip
python scripts/backup_world.py [id_serveur|dossier_serveur|dossier_world]

# Liste le contenu d'un dossier (défaut : racine du panel)
python scripts/list_contents.py [chemin]
```

Sans argument, `backup_world.py` choisit le premier serveur de `servers.json` ayant un
dossier `world/`. Avec un argument, la cible doit exister : le script s'arrête en erreur
(code 1) au lieu de sauvegarder un autre serveur. Un chemin pointant directement sur le
dossier `world/` d'un serveur connu conserve le nom de ce serveur dans l'archive.

---

## 🔐 Sécurité

- Mot de passe haché (PBKDF2-HMAC-SHA256, 310 000 itérations) + sel aléatoire.
- Session sans état : cookie `HttpOnly` signé HMAC-SHA256, valable 7 jours.
- Limitation des tentatives de connexion (10 essais / 5 minutes / IP).
- Vérification d'origine sur les requêtes mutantes et les WebSockets (anti-CSRF).
- Les mots de passe RCON ne sont jamais renvoyés par l'API :
  `GET /api/mc/servers` les occulte (seul `has_rcon_pass` est exposé).
- Suppression disque limitée au dossier `servers/` : un serveur importé ailleurs est
  retiré du panel mais ses fichiers ne sont jamais effacés.
- `servers.json` est écrit de façon atomique (fichier temporaire + `os.replace`).

Fichiers sensibles, ignorés par git : `auth.json`, `secret.key`, `servers.json`,
`servers/`.

### Changer le mot de passe

```bash
curl -X POST http://localhost:8000/api/auth/password \
  -H "Content-Type: application/json" \
  -H "Cookie: goat_session=<ton cookie>" \
  -d "{\"current\":\"ancien\",\"new\":\"nouveau-mot-de-passe\"}"
```

Le changement invalide toutes les sessions existantes.

### Mot de passe oublié

Panel arrêté, supprime `auth.json` (et éventuellement `secret.key`) : le prochain
démarrage reproposera la configuration initiale. Aucune donnée de serveur n'est
touchée.

---

## 🧱 Structure

| Fichier | Rôle |
| --- | --- |
| `main.py` | API FastAPI, WebSockets, authentification, gestion des instances |
| `security.py` | Hachage du mot de passe et sessions signées |
| `mc_installer.py` | Téléchargement et installation Minecraft (Vanilla/Forge/NeoForge/Sponge) |
| `config.py` | Hôte, port et chemins |
| `public/` | Interface web (HTML + Tailwind) |
| `scripts/` | Scripts de la Python Toolbox |
| `servers/` | Instances gérées par le panel (ignoré par git) |
| `build_exe.py` / `installer.iss` | Build PyInstaller et installeur Inno Setup |

---

## 📄 Licence

MIT — projet amateur, fourni sans garantie.
