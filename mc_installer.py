import os
import re
import shutil
import time
import httpx
import xml.etree.ElementTree as ET

CACHE_VERSIONS = {}
CACHE_TTL_SECONDS = 1800

def parse_mc_version_tuple(v_str: str):
    clean = re.sub(r"[^\d\.]", "", v_str.split()[0])
    parts = []
    for part in clean.split("."):
        try:
            parts.append(int(part))
        except ValueError:
            parts.append(0)
    return tuple(parts)

async def fetch_vanilla_versions():
    url = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(url)
        if res.status_code != 200:
            return []
        data = res.json()
        releases = [v["id"] for v in data.get("versions", []) if v.get("type") == "release"]
        return releases

async def fetch_neoforge_versions():
    url = "https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml"
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(url)
        if res.status_code != 200:
            return []
        root = ET.fromstring(res.text)
        versioning = root.find("versioning")
        if versioning is None:
            return []
        versions_elem = versioning.find("versions")
        if versions_elem is None:
            return []
        all_versions = [v.text for v in versions_elem.findall("version") if v.text]
        all_versions.reverse()
        return all_versions

async def fetch_forge_versions():
    url = "https://files.minecraftforge.net/net/minecraftforge/forge/promotions_slim.json"
    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.get(url)
        if res.status_code != 200:
            return []
        data = res.json()
        promos = data.get("promos", {})
        mc_map = {}
        for promo_key, forge_build in promos.items():
            if promo_key in ("latest", "recommended") or "-" not in promo_key:
                continue
            mc_ver, promo_type = promo_key.rsplit("-", 1)
            if mc_ver not in mc_map:
                mc_map[mc_ver] = {}
            mc_map[mc_ver][promo_type] = forge_build

        sorted_mc = sorted(mc_map.keys(), key=parse_mc_version_tuple, reverse=True)
        results = []
        for mc in sorted_mc:
            if "recommended" in mc_map[mc]:
                results.append(f"{mc} ({mc_map[mc]['recommended']})")
            elif "latest" in mc_map[mc]:
                results.append(f"{mc} ({mc_map[mc]['latest']} - latest)")
        return results

async def fetch_sponge_versions():
    base = "https://dl-api.spongepowered.org/v2/groups/org.spongepowered/artifacts/spongevanilla/versions"
    async with httpx.AsyncClient(timeout=15.0) as client:
        for params in ({"recommended": "true", "limit": 25}, {"limit": 25}):
            res = await client.get(base, params=params)
            if res.status_code != 200:
                continue
            data = res.json()
            versions = list(data.get("artifacts", {}).keys())
            if versions:
                return versions
        return []

async def get_loader_versions(loader: str):
    loader = loader.lower().strip()
    now = time.time()
    cached = CACHE_VERSIONS.get(loader)
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]

    versions = []
    try:
        if loader == "vanilla":
            versions = await fetch_vanilla_versions()
        elif loader == "neoforge":
            versions = await fetch_neoforge_versions()
        elif loader == "forge":
            versions = await fetch_forge_versions()
        elif loader == "sponge":
            versions = await fetch_sponge_versions()
        if versions:
            CACHE_VERSIONS[loader] = (now, versions)
    except Exception as e:
        print(f"[ERREUR] Échec récupération versions {loader}: {e}")
        return cached[1] if cached else []
    return versions

async def _resolve_sponge_download_url(client: httpx.AsyncClient, version: str) -> str:
    clean_version = version.strip()
    meta_url = f"https://dl-api.spongepowered.org/v2/groups/org.spongepowered/artifacts/spongevanilla/versions/{clean_version}"
    res = await client.get(meta_url)
    if res.status_code == 200:
        assets = res.json().get("assets", [])
        for preferred_classifier in ("universal", ""):
            for asset in assets:
                if (
                    asset.get("classifier", "") == preferred_classifier
                    and asset.get("extension") == "jar"
                    and asset.get("downloadUrl")
                ):
                    return asset["downloadUrl"]
    return f"https://repo.spongepowered.org/repository/maven-releases/org/spongepowered/spongevanilla/{clean_version}/spongevanilla-{clean_version}-universal.jar"

async def setup_server_files(server_dir: str, loader: str, version: str, rcon_port: int, server_port: int, rcon_pass: str, ram_max: str = "4G"):
    loader = (loader or "").lower().strip()
    if loader not in ("vanilla", "neoforge", "forge", "sponge"):
        raise ValueError(f"Chargeur Minecraft non supporté : {loader}")

    existed_before = os.path.exists(server_dir)
    os.makedirs(server_dir, exist_ok=True)
    logs_dir = os.path.join(server_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)

    try:
        # 1. Validation EULA
        with open(os.path.join(server_dir, "eula.txt"), "w", encoding="utf-8") as f:
            f.write("eula=true\n")

        # 2. Configuration server.properties synchronisée
        props_path = os.path.join(server_dir, "server.properties")
        props_content = f"""enable-rcon=true
rcon.port={int(rcon_port)}
rcon.password={rcon_pass}
server-port={int(server_port)}
broadcast-rcon-to-ops=true
difficulty=easy
gamemode=survival
motd=GOAT Managed Server
"""
        with open(props_path, "w", encoding="utf-8") as f:
            f.write(props_content)

        # 3. Log initial
        initial_log = os.path.join(logs_dir, "latest.log")
        if not os.path.exists(initial_log):
            with open(initial_log, "w", encoding="utf-8") as f:
                f.write(f"[GOAT] Serveur {loader} {version} initialisé sur port {server_port} (RCON: {rcon_port}) avec {ram_max} RAM.\n")

        # 4. Fichier user_jvm_args.txt pour Forge / NeoForge modernes
        user_jvm_path = os.path.join(server_dir, "user_jvm_args.txt")
        with open(user_jvm_path, "w", encoding="utf-8") as f:
            f.write(f"# Paramètres de mémoire gérés par GOAT Panel\n-Xmx{ram_max}\n")

        # 5. Téléchargement et génération du lanceur .bat
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            if loader == "vanilla":
                manifest_res = await client.get("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json")
                if manifest_res.status_code != 200:
                    raise ValueError(f"Impossible de joindre le manifest Mojang (HTTP {manifest_res.status_code}).")
                manifest = manifest_res.json()
                entry = next((v for v in manifest.get("versions", []) if v["id"] == version), None)
                if not entry:
                    raise ValueError(f"Version Vanilla {version} non trouvée.")

                pkg_res = await client.get(entry["url"])
                if pkg_res.status_code != 200:
                    raise ValueError(f"Impossible de récupérer les métadonnées Vanilla {version} (HTTP {pkg_res.status_code}).")
                pkg_data = pkg_res.json()
                server_dl = (pkg_data.get("downloads") or {}).get("server")
                if not server_dl or not server_dl.get("url"):
                    raise ValueError(f"Aucun serveur officiel disponible pour Minecraft {version}.")
                dl_url = server_dl["url"]

                jar_dest = os.path.join(server_dir, "server.jar")
                async with client.stream("GET", dl_url) as stream:
                    if stream.status_code != 200:
                        raise ValueError(f"Échec du téléchargement de server.jar (HTTP {stream.status_code}).")
                    with open(jar_dest, "wb") as f:
                        async for chunk in stream.aiter_bytes():
                            f.write(chunk)

                with open(os.path.join(server_dir, "run.bat"), "w", encoding="utf-8") as f:
                    f.write(f"@echo off\ncd /d \"%~dp0\"\njava -Xmx{ram_max} -jar server.jar nogui\npause\n")

            elif loader == "neoforge":
                clean_version = version.strip()
                installer_url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{clean_version}/neoforge-{clean_version}-installer.jar"
                installer_path = os.path.join(server_dir, "neoforge-installer.jar")

                async with client.stream("GET", installer_url) as stream:
                    if stream.status_code != 200:
                        raise ValueError(f"Impossible de télécharger l'installeur NeoForge {clean_version} (HTTP {stream.status_code})")
                    with open(installer_path, "wb") as f:
                        async for chunk in stream.aiter_bytes():
                            f.write(chunk)

                # Lanceur dédié : installe une seule fois, réapplique -Xmx, puis délègue au run.bat généré
                # par NeoForge. Ne jamais appeler ce fichier lui-même (boucle infinie).
                with open(os.path.join(server_dir, "goat_launch.bat"), "w", encoding="utf-8") as f:
                    f.write(f"""@echo off
cd /d "%~dp0"
if exist "neoforge-installed.txt" goto run
echo [GOAT] Installation silencieuse de NeoForge en cours...
java -jar neoforge-installer.jar --installServer
if errorlevel 1 (
    echo [GOAT] ERREUR : l'installation de NeoForge a echoue. Verifie que Java 21+ est installe.
    goto end
)
echo -Xmx{ram_max}> "user_jvm_args.txt"
type nul > "neoforge-installed.txt"
:run
if not exist "run.bat" (
    echo [GOAT] ERREUR : run.bat introuvable apres l'installation de NeoForge.
    goto end
)
call run.bat nogui
:end
pause
""")

            elif loader == "forge":
                match = re.search(r"^([\d\.]+)\s*\(([\d\.]+)", version.strip())
                if match:
                    forge_full = f"{match.group(1)}-{match.group(2)}"
                else:
                    forge_full = version.strip()

                forge_url = f"https://maven.minecraftforge.net/net/minecraftforge/forge/{forge_full}/forge-{forge_full}-installer.jar"
                installer_path = os.path.join(server_dir, "forge-installer.jar")

                async with client.stream("GET", forge_url) as stream:
                    if stream.status_code != 200:
                        raise ValueError(f"Impossible de télécharger l'installeur Forge {forge_full} (HTTP {stream.status_code})")
                    with open(installer_path, "wb") as f:
                        async for chunk in stream.aiter_bytes():
                            f.write(chunk)

                with open(os.path.join(server_dir, "goat_launch.bat"), "w", encoding="utf-8") as f:
                    f.write(f"""@echo off
cd /d "%~dp0"
if exist "forge-installed.txt" goto run
echo [GOAT] Installation silencieuse de Forge en cours...
java -jar forge-installer.jar --installServer
if errorlevel 1 (
    echo [GOAT] ERREUR : l'installation de Forge a echoue. Verifie la version de Java installee.
    goto end
)
echo -Xmx{ram_max}> "user_jvm_args.txt"
type nul > "forge-installed.txt"
:run
if exist "run.bat" (
    call run.bat nogui
    goto end
)
if exist "server.jar" (
    java -Xmx{ram_max} -jar server.jar nogui
    goto end
)
echo [GOAT] ERREUR : aucun lanceur run.bat ou server.jar genere par Forge.
:end
pause
""")

            elif loader == "sponge":
                sponge_url = await _resolve_sponge_download_url(client, version)
                jar_dest = os.path.join(server_dir, "server.jar")
                async with client.stream("GET", sponge_url) as stream:
                    if stream.status_code != 200:
                        raise ValueError(f"Impossible de télécharger SpongeVanilla {version} (HTTP {stream.status_code})")
                    with open(jar_dest, "wb") as f:
                        async for chunk in stream.aiter_bytes():
                            f.write(chunk)

                with open(os.path.join(server_dir, "run.bat"), "w", encoding="utf-8") as f:
                    f.write(f"@echo off\ncd /d \"%~dp0\"\njava -Xmx{ram_max} -jar server.jar nogui\npause\n")
    except Exception:
        if not existed_before and os.path.isdir(server_dir):
            shutil.rmtree(server_dir, ignore_errors=True)
        raise