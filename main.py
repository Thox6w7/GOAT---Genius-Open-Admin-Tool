import asyncio
import ast
import json
import os
import re
import glob
import shutil
import stat
import threading
import psutil
import subprocess
import sys
from datetime import datetime
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from mcrcon import MCRcon

import config
import mc_installer
import security

app = FastAPI(title="Genius Open Admin Tool (GOAT) API", version="pre-alpha")

SERVERS_FILE = os.path.join(config.BASE_DIR, "servers.json")
SERVERS_DIR = os.path.join(config.BASE_DIR, "servers")
os.makedirs(SERVERS_DIR, exist_ok=True)
UNREGISTERED_MARKER = ".goat-unregistered"

LOADERS = {"vanilla", "forge", "neoforge", "sponge"}
RAM_RE = re.compile(r"^[1-9]\d{0,4}[MG]$")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z ._()+\-]{0,63}$")
MAX_LISTING_ENTRIES = 50_000
SCRIPT_TIMEOUT_SECONDS = int(os.getenv("GOAT_SCRIPT_TIMEOUT", "300"))
SCRIPT_MAX_OUTPUT_BYTES = int(os.getenv("GOAT_SCRIPT_MAX_OUTPUT", "1000000"))
SCRIPT_MAX_ARGS = 32
SCRIPT_MAX_ARG_LENGTH = 1024
SCRIPT_MAX_TOTAL_ARGS_LENGTH = 8192

active_log_sockets = {}
_servers_lock = threading.RLock()


# --- 0. AUTHENTIFICATION & GARDE-FOUS HTTP ---
PUBLIC_PATHS = {
    "/login.html",
    "/favicon.ico",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/setup",
    "/api/auth/logout",
}


def client_is_local(request: Request):
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


def same_origin(request: Request) -> bool:
    host = request.headers.get("host", "")
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
    if sec_fetch_site == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin:
        return urlparse(origin).netloc == host
    referer = request.headers.get("referer")
    if referer:
        return urlparse(referer).netloc == host
    return True


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(request):
        return JSONResponse(
            {"status": "error", "message": "Origine non autorisée."}, status_code=403
        )

    path = request.url.path
    if path in PUBLIC_PATHS:
        return await call_next(request)

    if security.valid_session(request.cookies.get(security.SESSION_COOKIE)):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse(
            {"status": "error", "code": "unauthorized", "message": "Authentification requise."},
            status_code=401,
        )

    if path == "/" or path.endswith(".html"):
        return RedirectResponse(f"/login.html?next={quote(path)}", status_code=303)

    return JSONResponse(
        {"status": "error", "code": "unauthorized", "message": "Authentification requise."},
        status_code=401,
    )


def ws_authorized(websocket: WebSocket) -> bool:
    if not security.valid_session(websocket.cookies.get(security.SESSION_COOKIE)):
        return False
    origin = websocket.headers.get("origin")
    if origin and urlparse(origin).netloc != websocket.headers.get("host", ""):
        return False
    return True


class LoginPayload(BaseModel):
    password: str


class PasswordChangePayload(BaseModel):
    current: str
    new: str


def _set_session_cookie(response, request: Request):
    response.set_cookie(
        key=security.SESSION_COOKIE,
        value=security.issue_session(),
        max_age=security.SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )
    return response


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "setup": security.password_is_set(),
        "authenticated": security.valid_session(request.cookies.get(security.SESSION_COOKIE)),
        "local": client_is_local(request),
    }


@app.post("/api/auth/setup")
def auth_setup(payload: LoginPayload, request: Request):
    if security.password_is_set():
        return JSONResponse(
            {"status": "error", "message": "Un mot de passe est déjà configuré."}, status_code=409
        )
    if not client_is_local(request):
        return JSONResponse(
            {
                "status": "error",
                "message": "La configuration initiale doit se faire depuis la machine qui héberge le panel.",
            },
            status_code=403,
        )
    ok, message = security.set_password(payload.password)
    if not ok:
        return JSONResponse({"status": "error", "message": message}, status_code=400)
    response = JSONResponse({"status": "ok", "message": message})
    return _set_session_cookie(response, request)


@app.post("/api/auth/login")
def auth_login(payload: LoginPayload, request: Request):
    ip = request.client.host if request.client else "unknown"
    if not security.password_is_set():
        return JSONResponse(
            {"status": "error", "code": "setup_required", "message": "Aucun mot de passe configuré."},
            status_code=409,
        )
    if security.too_many_attempts(ip):
        return JSONResponse(
            {"status": "error", "message": "Trop de tentatives. Réessaie dans quelques minutes."},
            status_code=429,
        )
    if not security.verify_password(payload.password):
        security.record_failure(ip)
        return JSONResponse(
            {"status": "error", "message": "Mot de passe incorrect."}, status_code=401
        )
    security.clear_failures(ip)
    response = JSONResponse({"status": "ok"})
    return _set_session_cookie(response, request)


@app.post("/api/auth/logout")
def auth_logout():
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(security.SESSION_COOKIE, path="/")
    return response


@app.get("/favicon.ico")
def get_favicon():
    ico_path = os.path.join(config.BASE_DIR, "GOAT.ico")
    if os.path.isfile(ico_path):
        return FileResponse(ico_path, media_type="image/x-icon")
    return Response(status_code=204)


@app.post("/api/auth/password")
def auth_change_password(payload: PasswordChangePayload, request: Request):
    ip = request.client.host if request.client else "unknown"
    if security.too_many_attempts(ip):
        return JSONResponse(
            {"status": "error", "message": "Trop de tentatives. Réessaie dans quelques minutes."},
            status_code=429,
        )
    if not security.verify_password(payload.current):
        security.record_failure(ip)
        return JSONResponse(
            {"status": "error", "message": "Mot de passe actuel incorrect."}, status_code=401
        )
    ok, message = security.set_password(payload.new)
    if not ok:
        return JSONResponse({"status": "error", "message": message}, status_code=400)
    security.clear_failures(ip)
    security.rotate_secret()
    response = JSONResponse({"status": "ok", "message": message})
    return _set_session_cookie(response, request)


# --- 0.1 OUTILS SYSTEME ---
def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def is_within(child: str, parent: str) -> bool:
    try:
        child_abs = _norm_path(child)
        parent_abs = _norm_path(parent)
        return os.path.commonpath([child_abs, parent_abs]) == parent_abs
    except ValueError:
        return False


def is_drive_root(path: str) -> bool:
    abs_path = os.path.abspath(path)
    return os.path.dirname(abs_path) == abs_path


def slugify_folder_name(name: str, prefix: str = "") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_\-]", "_", name.lower()).strip("_-")
    if not slug:
        slug = "server"
    return f"{prefix}{slug}" if prefix else slug


def parse_mc_properties(content: str) -> dict:
    props = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return props


def read_mc_properties_file(server_dir: str) -> dict:
    props_path = os.path.join(server_dir, "server.properties")
    if not os.path.isfile(props_path):
        return {}
    try:
        with open(props_path, "r", encoding="utf-8", errors="replace") as f:
            return parse_mc_properties(f.read())
    except OSError:
        return {}


def valid_ram(value: str) -> bool:
    return bool(RAM_RE.match((value or "").strip()))


def remove_readonly(func, path, excinfo):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def scan_server_processes():
    """Retourne les processus Java Minecraft indexés par dossier de travail (cwd)."""
    found = {}
    for proc in psutil.process_iter(["pid", "name", "cwd"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "java" in name:
                cwd = proc.info.get("cwd") or ""
                if cwd:
                    found[os.path.abspath(cwd).lower()] = proc
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def server_process(server_dir: str, scanned=None):
    if not server_dir:
        return None
    base = os.path.abspath(server_dir).lower()
    scanned = scanned if scanned is not None else scan_server_processes()
    return scanned.get(base)


def public_server(srv: dict, scanned=None) -> dict:
    data = {k: v for k, v in srv.items() if k != "rcon_pass"}
    server_dir = srv.get("server_dir") or ""
    scanned = scanned if scanned is not None else scan_server_processes()
    is_up = server_process(server_dir, scanned) is not None
    if not server_dir or not os.path.isdir(server_dir):
        data["status"] = "missing"
    else:
        data["status"] = "online" if is_up else "stopped"
    data["has_rcon_pass"] = bool(srv.get("rcon_pass"))
    return data


def kill_server_processes(server_dir):
    base = os.path.abspath(server_dir)
    for proc in psutil.process_iter(["pid", "name", "cwd"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cwd = proc.info.get("cwd") or ""
            if "java" in name and cwd and is_within(cwd, base):
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def apply_ram_to_server_files(server_dir: str, ram_max: str):
    if not os.path.isdir(server_dir) or not valid_ram(ram_max):
        return

    jvm_args_path = os.path.join(server_dir, "user_jvm_args.txt")
    if os.path.exists(jvm_args_path):
        try:
            with open(jvm_args_path, "r", encoding="utf-8") as f:
                content = f.read()
            if "-Xmx" in content:
                content = re.sub(r"-Xmx\s*\d+[kKmMgG]?", f"-Xmx{ram_max}", content)
            else:
                content += f"\n-Xmx{ram_max}\n"
            with open(jvm_args_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception:
            pass

    for bat_file in glob.glob(os.path.join(server_dir, "*.bat")):
        try:
            with open(bat_file, "r", encoding="utf-8", errors="ignore") as f:
                bat_content = f.read()
            if "-Xmx" in bat_content:
                new_bat = re.sub(r"-Xmx\s*\d+[kKmMgG]?", f"-Xmx{ram_max}", bat_content)
                with open(bat_file, "w", encoding="utf-8") as f:
                    f.write(new_bat)
        except Exception:
            pass


def find_server_executable(target_dir):
    if not os.path.isdir(target_dir):
        return None, None, None

    priority_bats = ["goat_launch.bat", "run.bat", "start.bat", "launch.bat", "server.bat"]
    for b in priority_bats:
        full_path = os.path.join(target_dir, b)
        if os.path.isfile(full_path):
            return "bat", full_path, target_dir

    for entry in os.scandir(target_dir):
        if entry.is_file() and entry.name.lower().endswith(".bat"):
            return "bat", entry.path, target_dir

    priority_jars = ["server.jar", "forge.jar", "neoforge.jar", "paper.jar"]
    for j in priority_jars:
        full_path = os.path.join(target_dir, j)
        if os.path.isfile(full_path):
            return "jar", full_path, target_dir

    for entry in os.scandir(target_dir):
        if entry.is_file() and entry.name.lower().endswith(".jar") and not entry.name.lower().endswith("-installer.jar"):
            return "jar", entry.path, target_dir

    return None, None, None


def server_log_paths(srv: dict):
    server_dir = srv.get("server_dir") or ""
    return [os.path.join(server_dir, "logs", "latest.log")]


def load_servers():
    servers = []
    if os.path.exists(SERVERS_FILE):
        try:
            with open(SERVERS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                for s in saved:
                    if s.get("game", "minecraft") != "minecraft":
                        continue
                    s_dir = os.path.abspath(s.get("server_dir", ""))
                    if "ram_max" not in s:
                        s["ram_max"] = "4G"
                    # Un dossier temporairement inaccessible ne doit pas effacer
                    # la configuration du serveur (mot de passe RCON, ports...).
                    if os.path.isdir(s_dir):
                        s.pop("missing", None)
                    else:
                        s["missing"] = True
                    servers.append(s)
        except Exception:
            servers = []

    if os.path.exists(SERVERS_DIR):
        known_dirs = {_norm_path(s.get("server_dir", "")) for s in servers if s.get("server_dir")}
        for entry in os.scandir(SERVERS_DIR):
            if entry.is_dir():
                if os.path.exists(os.path.join(entry.path, UNREGISTERED_MARKER)):
                    continue
                srv_id = f"srv-{entry.name}"
                entry_norm = _norm_path(entry.path)
                existing = next(
                    (
                        s for s in servers
                        if s.get("id") == srv_id
                        or (s.get("server_dir") and _norm_path(s.get("server_dir")) == entry_norm)
                    ),
                    None,
                )
                if not existing and entry_norm not in known_dirs:
                    props = read_mc_properties_file(entry.path)
                    used_rcon = {int(s.get("rcon_port", 25575)) for s in servers}
                    try:
                        next_rcon = int(props.get("rcon.port", 0))
                    except ValueError:
                        next_rcon = 0
                    if not (1 <= next_rcon <= 65535):
                        next_rcon = 25575
                        while next_rcon in used_rcon:
                            next_rcon += 1
                    try:
                        srv_port = int(props.get("server-port", 0))
                    except ValueError:
                        srv_port = 0
                    if not (1 <= srv_port <= 65535):
                        srv_port = 25565 + (next_rcon - 25575)

                    servers.append({
                        "id": srv_id,
                        "name": entry.name.replace("_", " ").capitalize(),
                        "rcon_host": "127.0.0.1",
                        "rcon_port": next_rcon,
                        "server_port": srv_port,
                        "rcon_pass": props.get("rcon.password") or config.RCON_PASSWORD,
                        "server_dir": os.path.abspath(entry.path),
                        "ram_max": "4G",
                        "status": "ready"
                    })
                    known_dirs.add(entry_norm)
                elif existing:
                    existing["server_dir"] = os.path.abspath(entry.path)

    save_servers(servers)
    return servers


def save_servers(servers):
    tmp = f"{SERVERS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(servers, f, indent=4)
        os.replace(tmp, SERVERS_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


servers_db = load_servers()


class CommandPayload(BaseModel):
    server_id: str
    command: str


class ServerStartPayload(BaseModel):
    server_id: str
    server_dir: str = ""


class ServerActionPayload(BaseModel):
    server_id: str


class DifficultyPayload(BaseModel):
    server_id: str
    difficulty: str


class ScriptPayload(BaseModel):
    script_name: str
    args: list[str] = []


class AutoInstallPayload(BaseModel):
    name: str
    loader: str
    version: str
    rcon_pass: str = "nexus_pass"
    ram_max: str = "4G"


class ImportServerPayload(BaseModel):
    name: str
    server_dir: str
    rcon_port: int = 25575
    rcon_pass: str = "nexus_pass"
    ram_max: str = "4G"


class PropertiesSavePayload(BaseModel):
    server_id: str
    content: str


class RamUpdatePayload(BaseModel):
    server_id: str
    ram_max: str


# --- 1. GESTION DES SERVEURS, IMPORT, RAM & SUPPRESSION ---
def _listening_ports():
    ports = set()
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr:
                ports.add(int(conn.laddr.port))
    except Exception:
        pass
    return ports


@app.get("/api/mc/servers")
def get_servers():
    global servers_db
    with _servers_lock:
        servers_db = load_servers()
        snapshot = [dict(s) for s in servers_db]
    scanned = scan_server_processes()
    return [public_server(s, scanned) for s in snapshot]


@app.post("/api/mc/servers/ram")
def update_server_ram(payload: RamUpdatePayload):
    global servers_db
    if not valid_ram(payload.ram_max):
        return {"status": "error", "message": "Format RAM invalide (exemples : 4G, 8192M)."}
    with _servers_lock:
        srv = next((s for s in servers_db if s["id"] == payload.server_id), None)
        if not srv:
            return {"status": "error", "message": "Serveur introuvable."}

        srv["ram_max"] = payload.ram_max.strip()
        apply_ram_to_server_files(srv.get("server_dir", ""), srv["ram_max"])
        save_servers(servers_db)
        srv_name = srv["name"]

    return {"status": "ok", "message": f"RAM allouée fixée à {payload.ram_max.strip()} pour {srv_name}."}


def _forbidden_import_dirs():
    protected = [config.BASE_DIR, os.environ.get("SystemRoot", r"C:\Windows")]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        value = os.environ.get(env)
        if value:
            protected.append(value)
    return [os.path.abspath(p) for p in protected if p]


def _clear_unregistered_marker(target_dir: str):
    marker = os.path.join(target_dir, UNREGISTERED_MARKER)
    if os.path.exists(marker):
        try:
            os.remove(marker)
        except OSError:
            pass


@app.post("/api/mc/servers/import")
def import_server(payload: ImportServerPayload):
    global servers_db
    name = (payload.name or "").strip()
    if not name or len(name) > 64 or "\n" in name or "\r" in name:
        return {"status": "error", "message": "Nom de serveur invalide (1 à 64 caractères, sans retour à la ligne)."}

    target_dir = os.path.abspath(payload.server_dir.strip().strip('"').strip("'"))

    if not os.path.isdir(target_dir):
        return {"status": "error", "message": f"Dossier introuvable sur le disque : {target_dir}"}

    if is_drive_root(target_dir):
        return {"status": "error", "message": "Impossible d'importer la racine d'un disque."}

    # Autorise la réimportation d'un sous-dossier explicitement retiré dans servers/,
    # tout en bloquant la racine du panel et les dossiers système protégés.
    is_own_server_subdir = (
        is_within(target_dir, SERVERS_DIR)
        and _norm_path(target_dir) != _norm_path(SERVERS_DIR)
    )
    if not is_own_server_subdir:
        for protected in _forbidden_import_dirs():
            if is_within(target_dir, protected):
                return {
                    "status": "error",
                    "message": f"Import refusé : {target_dir} se trouve dans un dossier protégé ({protected}).",
                }

    exec_type, target_file, _ = find_server_executable(target_dir)
    if not exec_type:
        return {"status": "error", "message": f"Aucun fichier run.bat ou server.jar trouvé dans : {target_dir}"}

    if not valid_ram(payload.ram_max):
        return {"status": "error", "message": "Format RAM invalide (exemples : 4G, 8192M)."}
    if not (1 <= int(payload.rcon_port) <= 65535):
        return {"status": "error", "message": "Port RCON invalide (1 à 65535)."}
    if not (4 <= len(payload.rcon_pass) <= 64) or "\r" in payload.rcon_pass or "\n" in payload.rcon_pass:
        return {"status": "error", "message": "Mot de passe RCON invalide (4 à 64 caractères)."}

    folder_name = slugify_folder_name(name)
    srv_id = f"srv-imp-{folder_name}"
    target_norm = _norm_path(target_dir)

    props = read_mc_properties_file(target_dir)
    try:
        detected_port = int(props.get("server-port", 0))
    except ValueError:
        detected_port = 0
    server_port = detected_port if 1 <= detected_port <= 65535 else 25565

    with _servers_lock:
        if any(
            s.get("id") == srv_id
            or (s.get("server_dir") and _norm_path(s.get("server_dir")) == target_norm)
            for s in servers_db
        ):
            return {"status": "error", "message": "Ce nom ou ce dossier de serveur est déjà enregistré dans le panel."}

        for s in servers_db:
            if int(s.get("rcon_port", 0)) == int(payload.rcon_port):
                return {
                    "status": "error",
                    "message": f"Le port RCON {payload.rcon_port} est déjà utilisé par {s['name']}. Modifie rcon.port dans server.properties puis réessaie.",
                }

        _clear_unregistered_marker(target_dir)
        apply_ram_to_server_files(target_dir, payload.ram_max.strip())

        new_srv = {
            "id": srv_id,
            "name": name,
            "loader": "imported",
            "version": "custom",
            "rcon_host": "127.0.0.1",
            "rcon_port": int(payload.rcon_port),
            "server_port": server_port,
            "rcon_pass": payload.rcon_pass,
            "server_dir": target_dir,
            "ram_max": payload.ram_max.strip(),
            "status": "ready"
        }

        servers_db.append(new_srv)
        save_servers(servers_db)

    return {"status": "ok", "server": public_server(new_srv)}


@app.delete("/api/mc/servers/{server_id}")
async def delete_server(server_id: str, delete_files: bool = False):
    global servers_db
    with _servers_lock:
        srv = next((s for s in servers_db if s["id"] == server_id), None)
        if not srv:
            return {"status": "error", "message": f"Serveur introuvable : {server_id}"}
        srv = dict(srv)

    target_dir = os.path.abspath(srv.get("server_dir", ""))

    if server_id in active_log_sockets:
        for ws in list(active_log_sockets.get(server_id, set())):
            try:
                await ws.close()
            except Exception:
                pass

    def _graceful_rcon_shutdown():
        try:
            with MCRcon(srv["rcon_host"], srv["rcon_pass"], port=srv["rcon_port"], timeout=2) as mcr:
                mcr.command("save-all")
                mcr.command("stop")
        except Exception:
            pass

    if delete_files or await asyncio.to_thread(server_process, target_dir) is not None:
        await asyncio.to_thread(_graceful_rcon_shutdown)

        for _ in range(12):
            if await asyncio.to_thread(server_process, target_dir) is None:
                break
            await asyncio.sleep(0.25)

        if os.path.isdir(target_dir) and await asyncio.to_thread(server_process, target_dir) is not None:
            await asyncio.to_thread(kill_server_processes, target_dir)

        for _ in range(20):
            if await asyncio.to_thread(server_process, target_dir) is None:
                break
            await asyncio.sleep(0.25)

    deleted_from_disk = False
    disk_note = ""
    inside_servers = (
        bool(target_dir)
        and is_within(target_dir, SERVERS_DIR)
        and _norm_path(target_dir) != _norm_path(SERVERS_DIR)
    )
    if delete_files and os.path.isdir(target_dir):
        if not inside_servers:
            disk_note = " Fichiers conservés : ce dossier est hors de servers/."
        else:
            try:
                await asyncio.to_thread(shutil.rmtree, target_dir, onerror=remove_readonly)
                deleted_from_disk = True
            except Exception as e:
                return {"status": "error", "message": f"Erreur suppression disque : {str(e)}"}
    elif not delete_files and inside_servers and os.path.isdir(target_dir):
        # Empêche load_servers() de réenregistrer automatiquement un serveur volontairement retiré.
        try:
            with open(os.path.join(target_dir, UNREGISTERED_MARKER), "w", encoding="utf-8") as f:
                f.write(f"Retiré du panel le {datetime.now().isoformat(timespec='seconds')}\n")
        except OSError:
            pass

    with _servers_lock:
        servers_db = [s for s in servers_db if s["id"] != server_id]
        save_servers(servers_db)

    detail = " et fichiers supprimés du disque." if deleted_from_disk else " (conservé sur le disque)."
    return {"status": "ok", "message": f"Serveur {srv['name']} retiré{detail}{disk_note}"}


# --- 2. EDITION DE SERVER.PROPERTIES ---
@app.get("/api/mc/properties")
def get_properties(server_id: str):
    with _servers_lock:
        srv = next((s for s in servers_db if s["id"] == server_id), None)
        srv = dict(srv) if srv else None
    if not srv or not srv.get("server_dir"):
        return {"status": "error", "message": "Serveur introuvable"}

    props_file = os.path.join(srv["server_dir"], "server.properties")
    if not os.path.exists(props_file):
        return {"status": "error", "message": "Fichier server.properties introuvable dans ce serveur."}

    try:
        with open(props_file, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return {"status": "ok", "content": content}
    except Exception as e:
        return {"status": "error", "message": f"Impossible de lire le fichier : {str(e)}"}


@app.post("/api/mc/properties")
def save_properties(payload: PropertiesSavePayload):
    global servers_db
    if len(payload.content) > 1_000_000:
        return {"status": "error", "message": "Contenu trop volumineux (1 Mo max)."}

    with _servers_lock:
        srv = next((s for s in servers_db if s["id"] == payload.server_id), None)
        if not srv or not srv.get("server_dir"):
            return {"status": "error", "message": "Serveur introuvable"}

        props_file = os.path.join(srv["server_dir"], "server.properties")
        try:
            with open(props_file, "w", encoding="utf-8") as f:
                f.write(payload.content)
        except Exception as e:
            return {"status": "error", "message": f"Erreur écriture : {str(e)}"}

        # Synchronise les ports et le mot de passe RCON dans servers.json.
        parsed = parse_mc_properties(payload.content)
        updated = False
        if "server-port" in parsed:
            try:
                p = int(parsed["server-port"])
                if 1 <= p <= 65535 and srv.get("server_port") != p:
                    srv["server_port"] = p
                    updated = True
            except ValueError:
                pass
        if "rcon.port" in parsed:
            try:
                rp = int(parsed["rcon.port"])
                if 1 <= rp <= 65535 and srv.get("rcon_port") != rp:
                    srv["rcon_port"] = rp
                    updated = True
            except ValueError:
                pass
        if "rcon.password" in parsed and parsed["rcon.password"] != srv.get("rcon_pass"):
            srv["rcon_pass"] = parsed["rcon.password"]
            updated = True
        if updated:
            save_servers(servers_db)

    return {"status": "ok", "message": "server.properties enregistré avec succès !"}


# --- 3. TELECHARGEMENT & VERSIONS DISTANTES ---
@app.get("/api/mc/remote-versions")
async def get_remote_versions(loader: str):
    if loader.lower() not in LOADERS:
        return {"status": "error", "message": f"Loader inconnu : {loader}", "versions": []}
    versions = await mc_installer.get_loader_versions(loader)
    return {"loader": loader, "versions": versions}


@app.post("/api/mc/servers/install")
async def install_server(payload: AutoInstallPayload):
    global servers_db
    name = (payload.name or "").strip()
    loader = (payload.loader or "").lower().strip()
    version = (payload.version or "").strip()
    ram_max = (payload.ram_max or "").strip()

    if not name or len(name) > 64 or "\n" in name or "\r" in name:
        return {"status": "error", "message": "Nom de serveur invalide (1 à 64 caractères)."}
    if loader not in LOADERS:
        return {"status": "error", "message": f"Loader inconnu : {payload.loader}"}
    if not VERSION_RE.match(version) or ".." in version:
        return {"status": "error", "message": "Version invalide."}
    if not valid_ram(ram_max):
        return {"status": "error", "message": "Format RAM invalide (exemples : 4G, 8192M)."}
    if not (4 <= len(payload.rcon_pass) <= 64) or "\r" in payload.rcon_pass or "\n" in payload.rcon_pass:
        return {"status": "error", "message": "Mot de passe RCON invalide (4 à 64 caractères)."}

    folder_name = slugify_folder_name(name)
    srv_id = f"srv-{folder_name}"
    server_path = os.path.abspath(os.path.join(SERVERS_DIR, folder_name))
    server_norm = _norm_path(server_path)

    busy_ports = _listening_ports()
    with _servers_lock:
        servers_db = load_servers()
        if any(
            s.get("id") == srv_id
            or (s.get("server_dir") and _norm_path(s.get("server_dir")) == server_norm)
            for s in servers_db
        ):
            return {"status": "error", "message": f"Un serveur nommé {name} existe déjà."}
        if os.path.isdir(server_path) and os.listdir(server_path):
            return {"status": "error", "message": f"Le dossier {server_path} existe déjà et n'est pas vide."}

        taken_ports = set(busy_ports)
        for s in servers_db:
            for key in ("rcon_port", "server_port"):
                try:
                    taken_ports.add(int(s.get(key)))
                except (TypeError, ValueError):
                    continue

        offset = 0
        while (25575 + offset) in taken_ports or (25565 + offset) in taken_ports:
            offset += 1
        new_rcon_port = 25575 + offset
        new_server_port = 25565 + offset

    try:
        await mc_installer.setup_server_files(
            server_dir=server_path,
            loader=loader,
            version=version,
            rcon_port=new_rcon_port,
            server_port=new_server_port,
            rcon_pass=payload.rcon_pass,
            ram_max=ram_max
        )

        new_srv = {
            "id": srv_id,
            "name": name,
            "loader": loader,
            "version": version,
            "rcon_host": "127.0.0.1",
            "rcon_port": new_rcon_port,
            "server_port": new_server_port,
            "rcon_pass": payload.rcon_pass,
            "server_dir": server_path,
            "ram_max": ram_max,
            "status": "ready"
        }
        with _servers_lock:
            servers_db = [s for s in servers_db if s.get("id") != srv_id]
            servers_db.append(new_srv)
            save_servers(servers_db)

        return {"status": "ok", "server": public_server(new_srv)}
    except Exception as e:
        return {"status": "error", "message": f"Échec création : {str(e)}"}


# --- 4. COMMANDES RCON & PROCESSUS ---
def _resolve_server(server_id: str):
    with _servers_lock:
        srv = next((s for s in servers_db if s["id"] == server_id), None)
        srv = dict(srv) if srv else None
    if not srv:
        return None, {"status": "error", "message": f"Serveur introuvable : {server_id}"}
    return srv, None


def _run_rcon(srv: dict, command: str, timeout: int = 5):
    with MCRcon(srv["rcon_host"], srv["rcon_pass"], port=srv["rcon_port"], timeout=timeout) as mcr:
        return mcr.command(command)


def _run_rcon_save_and_stop(srv: dict, timeout: int = 5):
    with MCRcon(srv["rcon_host"], srv["rcon_pass"], port=srv["rcon_port"], timeout=timeout) as mcr:
        save_res = mcr.command("save-all")
        try:
            stop_res = mcr.command("stop")
        except Exception:
            # Certains serveurs ferment immédiatement le socket RCON à la réception de stop.
            stop_res = "signal d'arrêt transmis (connexion fermée par le serveur)"
    return save_res, stop_res


@app.post("/api/mc/command")
def send_command(payload: CommandPayload):
    srv, error = _resolve_server(payload.server_id)
    if error:
        return error

    if len(payload.command) > 1000 or "\r" in payload.command or "\n" in payload.command:
        return {"status": "error", "message": "Commande invalide."}

    try:
        return {"status": "ok", "response": _run_rcon(srv, payload.command)}
    except Exception as e:
        return {"status": "error", "message": f"Échec RCON ({srv['name']}): {str(e)}"}


CREATE_NEW_CONSOLE = 0x00000010


@app.post("/api/mc/start")
async def start_server(payload: ServerStartPayload):
    global servers_db
    with _servers_lock:
        servers_db = load_servers()

    srv, error = _resolve_server(payload.server_id)
    if error:
        return error

    target_dir = os.path.abspath(srv.get("server_dir") or "")
    if not srv.get("server_dir") or not os.path.isdir(target_dir):
        return {"status": "error", "message": "Répertoire du serveur introuvable."}

    if payload.server_dir and _norm_path(payload.server_dir) != _norm_path(target_dir):
        return {"status": "error", "message": "Dossier non autorisé : utilise le serveur enregistré."}

    if await asyncio.to_thread(server_process, target_dir) is not None:
        return {"status": "error", "message": f"{srv['name']} est déjà en cours d'exécution."}

    exec_type, target_file, work_dir = find_server_executable(target_dir)
    if not exec_type:
        return {"status": "error", "message": f"Aucun .bat ou .jar trouvé dans : {target_dir}"}

    ram_max = srv.get("ram_max", "4G")
    if not valid_ram(ram_max):
        ram_max = "4G"

    try:
        if exec_type == "bat":
            subprocess.Popen(
                ["cmd.exe", "/d", "/c", target_file],
                cwd=work_dir,
                creationflags=CREATE_NEW_CONSOLE
            )
        else:
            subprocess.Popen(
                ["java", f"-Xmx{ram_max}", "-jar", os.path.basename(target_file), "nogui"],
                cwd=work_dir,
                creationflags=CREATE_NEW_CONSOLE
            )

        return {
            "status": "ok",
            "message": f"Serveur lancé : [{os.path.basename(target_file)}] dans {work_dir}"
        }
    except Exception as e:
        return {"status": "error", "message": f"Erreur système : {str(e)}"}


@app.post("/api/mc/stop")
def stop_server(payload: ServerActionPayload):
    srv, error = _resolve_server(payload.server_id)
    if error:
        return error

    try:
        _, res = _run_rcon_save_and_stop(srv)
        return {"status": "ok", "response": f"Sauvegarde et arrêt demandés (/save-all + /stop) : {res}"}
    except Exception as e:
        return {
            "status": "error",
            "message": f"Échec envoi /stop via RCON : {str(e)}",
            "hint": "Si le serveur est bloqué, utilise l'arrêt d'urgence (panic)."
        }


@app.post("/api/mc/difficulty")
def set_difficulty(payload: DifficultyPayload):
    srv, error = _resolve_server(payload.server_id)
    if error:
        return error

    diff = payload.difficulty.lower().strip()
    if diff not in ("peaceful", "easy", "normal", "hard"):
        return {"status": "error", "message": "Difficulté invalide."}

    try:
        res = _run_rcon(srv, f"difficulty {diff}")
        return {"status": "ok", "response": res}
    except Exception as e:
        return {"status": "error", "message": f"Erreur RCON : {str(e)}"}


@app.post("/api/mc/panic")
def panic_stop(payload: ServerActionPayload):
    srv, error = _resolve_server(payload.server_id)
    if error:
        return error

    try:
        _, res = _run_rcon_save_and_stop(srv)
        return {"status": "ok", "response": f"Arrêt d'urgence exécuté : {res}"}
    except Exception as e:
        target_dir = srv.get("server_dir") or ""
        if target_dir and os.path.isdir(target_dir) and server_process(target_dir) is not None:
            kill_server_processes(target_dir)
            return {
                "status": "ok",
                "response": f"RCON indisponible ({str(e)}), process du serveur tué de force."
            }
        return {"status": "error", "message": f"Erreur panic : {str(e)}"}


# --- 5. EXECUTION DE SCRIPTS TOOLBOX ---
def _script_description(script_path: str) -> str:
    """Extrait la première ligne utile de la docstring du script (sans l'exécuter)."""
    try:
        with open(script_path, "r", encoding="utf-8-sig") as f:
            source = f.read(262144)
        tree = ast.parse(source)
        docstring = ast.get_docstring(tree) or ""
        for line in docstring.splitlines():
            line = line.strip()
            if line:
                return line[:240]
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
        pass
    return ""


def _script_public_info(name: str, stat_result) -> dict:
    return {
        "name": name,
        "size": stat_result.st_size,
        "modified": datetime.fromtimestamp(stat_result.st_mtime).isoformat(timespec="seconds"),
        "description": _script_description(os.path.join(config.SCRIPTS_DIR, name)),
    }


@app.get("/api/scripts")
def list_scripts():
    scripts = []
    try:
        entries = list(os.scandir(config.SCRIPTS_DIR))
    except OSError as exc:
        return JSONResponse(
            {"status": "error", "message": f"Dossier scripts inaccessible : {exc}"},
            status_code=500,
        )

    for entry in entries:
        if not entry.name.lower().endswith(".py") or not entry.is_file():
            continue
        try:
            scripts.append(_script_public_info(entry.name, entry.stat()))
        except OSError:
            continue

    scripts.sort(key=lambda item: item["name"].lower())
    return {"status": "ok", "scripts": scripts}


async def _read_limited(stream, limit: int):
    """Lit un flux en ne conservant que les `limit` premiers octets."""
    chunks = []
    kept = 0
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if kept < limit:
            remaining = limit - kept
            chunks.append(chunk[:remaining])
            kept += min(len(chunk), remaining)
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


@app.post("/api/scripts/run")
async def run_script(payload: ScriptPayload):
    raw_name = payload.script_name.strip()
    if (not raw_name or raw_name != os.path.basename(raw_name)
            or "/" in raw_name or "\\" in raw_name or "\x00" in raw_name
            or not raw_name.lower().endswith(".py")):
        return {"status": "error", "message": "Nom de script invalide. Seuls les fichiers .py du dossier scripts/ sont autorisés."}

    if len(payload.args) > SCRIPT_MAX_ARGS:
        return {"status": "error", "message": f"Trop d'arguments (maximum {SCRIPT_MAX_ARGS})."}
    for arg in payload.args:
        if "\x00" in arg:
            return {"status": "error", "message": "Un argument contient un caractère interdit."}
        if len(arg) > SCRIPT_MAX_ARG_LENGTH:
            return {"status": "error", "message": f"Un argument dépasse {SCRIPT_MAX_ARG_LENGTH} caractères."}
    if sum(len(arg) for arg in payload.args) > SCRIPT_MAX_TOTAL_ARGS_LENGTH:
        return {"status": "error", "message": f"Total des arguments trop long (maximum {SCRIPT_MAX_TOTAL_ARGS_LENGTH} caractères)."}

    script_path = os.path.join(config.SCRIPTS_DIR, raw_name)
    if not os.path.isfile(script_path) or not is_within(script_path, config.SCRIPTS_DIR):
        return {"status": "error", "message": f"Script {raw_name} introuvable."}

    if not getattr(sys, "frozen", False):
        python_bin = sys.executable
    else:
        python_bin = shutil.which("python") or shutil.which("py")
        if not python_bin:
            return {
                "status": "error",
                "message": "Aucun interpréteur Python trouvé dans le PATH. Installe Python 3 pour exécuter les scripts Toolbox.",
            }
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    try:
        proc = await asyncio.create_subprocess_exec(
            python_bin, script_path, *payload.args,
            cwd=config.BASE_DIR,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        return {"status": "error", "message": f"Erreur système: {exc}"}

    stdout_task = asyncio.create_task(_read_limited(proc.stdout, SCRIPT_MAX_OUTPUT_BYTES))
    stderr_task = asyncio.create_task(_read_limited(proc.stderr, SCRIPT_MAX_OUTPUT_BYTES))
    timed_out = False

    try:
        await asyncio.wait_for(proc.wait(), timeout=SCRIPT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
    except Exception as exc:
        for task in (stdout_task, stderr_task):
            task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        return {"status": "error", "message": f"Erreur système: {exc}"}

    try:
        stdout, stdout_truncated = await asyncio.wait_for(stdout_task, timeout=5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        stdout_task.cancel()
        stdout, stdout_truncated = b"", True
    try:
        stderr, stderr_truncated = await asyncio.wait_for(stderr_task, timeout=5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        stderr_task.cancel()
        stderr, stderr_truncated = b"", True
    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    result = {
        "status": "timeout" if timed_out else "ok",
        "exit_code": proc.returncode if proc.returncode is not None else -1,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
    }
    if timed_out:
        result["message"] = f"Script interrompu après {SCRIPT_TIMEOUT_SECONDS} secondes."
    else:
        result["success"] = proc.returncode == 0
    return result


# --- 6. DOSSIERS PROPOSÉS DANS LA TOOLBOX ---
def _panel_relative_path(path: str) -> str:
    """Retourne un chemin relatif au panel quand c'est possible."""
    try:
        relative = os.path.relpath(path, config.BASE_DIR)
    except ValueError:
        return os.path.abspath(path)
    if relative == ".":
        return "."
    if relative == ".." or relative.startswith(".." + os.sep):
        return os.path.abspath(path)
    return relative.replace(os.sep, "/")


@app.get("/api/fs/directories")
def list_directories():
    groups = [
        {"id": "worlds", "label": "Mondes Minecraft", "directories": []},
        {"id": "servers", "label": "Serveurs", "directories": []},
        {"id": "panel", "label": "Dossiers du panel", "directories": []},
    ]
    groups_by_id = {group["id"]: group for group in groups}
    seen = set()

    def add(group_id, path, label, kind, game="", server_id="", has_world=False):
        if not path:
            return
        absolute = os.path.abspath(path)
        if not os.path.isdir(absolute):
            return
        key = os.path.normcase(absolute)
        if key in seen:
            return
        seen.add(key)
        groups_by_id[group_id]["directories"].append({
            "path": _panel_relative_path(absolute),
            "absolute_path": absolute,
            "label": label,
            "kind": kind,
            "game": game,
            "server_id": server_id,
            "has_world": has_world,
        })

    add("panel", config.BASE_DIR, "Racine du panel", "panel")
    for folder, label in (
        ("servers", "Dossier des serveurs"),
        ("backups", "Sauvegardes"),
        ("logs", "Logs"),
        ("scripts", "Scripts"),
    ):
        add("panel", os.path.join(config.BASE_DIR, folder), label, "system")

    with _servers_lock:
        servers_snapshot = [dict(s) for s in servers_db]

    for srv in servers_snapshot:
        server_dir = srv.get("server_dir") or ""
        if not server_dir or not os.path.isdir(server_dir):
            continue
        name = srv.get("name") or srv.get("id") or os.path.basename(server_dir)
        world = os.path.join(server_dir, "world")
        has_world = os.path.isdir(world)
        if has_world:
            add("worlds", world, f"{name} — monde", "world",
                server_id=srv.get("id", ""), has_world=True)
        add("servers", server_dir, f"{name} — serveur", "server",
            server_id=srv.get("id", ""), has_world=has_world)

    # Dossiers créés dans servers/ mais pas encore enregistrés dans servers.json.
    if os.path.isdir(SERVERS_DIR):
        try:
            entries = sorted(os.scandir(SERVERS_DIR), key=lambda e: e.name.lower())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir():
                continue
            if os.path.exists(os.path.join(entry.path, UNREGISTERED_MARKER)):
                continue
            world = os.path.join(entry.path, "world")
            has_world = os.path.isdir(world)
            if has_world:
                add("worlds", world, f"{entry.name} — monde", "world", has_world=True)
            add("servers", entry.path, f"{entry.name} — serveur", "server", has_world=has_world)

    for group in groups:
        if group["id"] == "panel":
            group["directories"].sort(
                key=lambda item: (item["kind"] != "panel", item["label"].lower())
            )
        else:
            group["directories"].sort(key=lambda item: item["label"].lower())

    visible_groups = [group for group in groups if group["directories"]]
    return {
        "status": "ok",
        "base_dir": config.BASE_DIR,
        "total": sum(len(group["directories"]) for group in visible_groups),
        "groups": visible_groups,
    }


# --- 7. EXPORT DU LISTING DE DOSSIER (FICHIER TEXTE) ---
@app.get("/api/fs/export-listing")
def export_folder_listing(target_dir: str = "."):
    cleaned_dir = target_dir.strip(' "\'')

    if not cleaned_dir or cleaned_dir == ".":
        resolved_path = os.path.abspath(getattr(config, "BASE_DIR", os.getcwd()))
    elif os.path.isabs(cleaned_dir):
        resolved_path = os.path.abspath(cleaned_dir)
    else:
        base = getattr(config, "BASE_DIR", os.getcwd())
        resolved_path = os.path.abspath(os.path.join(base, cleaned_dir))

    if not os.path.exists(resolved_path) or not os.path.isdir(resolved_path):
        return PlainTextResponse(
            f"Erreur 404 : Dossier introuvable.\n\n"
            f"Chemin demande : {target_dir}\n"
            f"Chemin résolu  : {resolved_path}\n"
            f"BASE_DIR       : {getattr(config, 'BASE_DIR', 'Non defini')}\n",
            status_code=404
        )

    folder_name = os.path.basename(resolved_path) or "racine"
    lines = [
        "============================================================",
        f"  INVENTAIRE DU DOSSIER : {resolved_path}",
        f"  DATE : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "============================================================\n"
    ]

    total_files = 0
    total_dirs = 0
    truncated = False

    try:
        for root, dirs, files in os.walk(resolved_path):
            dirs.sort(key=str.lower)
            rel_root = os.path.relpath(root, resolved_path)
            depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
            indent = "    " * depth

            if rel_root != ".":
                dname = os.path.basename(root)
                lines.append(f"{indent}[DIR]  {dname}/")
                total_dirs += 1

            sub_indent = "    " * (depth + (0 if rel_root == "." else 1))
            for f in sorted(files):
                file_path = os.path.join(root, f)
                try:
                    size_bytes = os.path.getsize(file_path)
                    if size_bytes >= 1024 * 1024:
                        size_str = f"{size_bytes / (1024*1024):.2f} Mo"
                    elif size_bytes >= 1024:
                        size_str = f"{size_bytes / 1024:.1f} Ko"
                    else:
                        size_str = f"{size_bytes} o"
                except OSError:
                    size_str = "N/A"

                lines.append(f"{sub_indent}[FILE] {f} ({size_str})")
                total_files += 1

                if total_files + total_dirs >= MAX_LISTING_ENTRIES:
                    truncated = True
                    break

            if truncated:
                break

        lines.append("\n------------------------------------------------------------")
        if truncated:
            lines.append(f"INVENTAIRE TRONQUÉ à {MAX_LISTING_ENTRIES} entrées.")
        lines.append(f"TOTAL : {total_dirs} dossiers, {total_files} fichiers.")
        lines.append("============================================================")

    except PermissionError:
        lines.append("\n[Erreur : Accès refusé à certains sous-dossiers]")

    content = "\n".join(lines)
    safe_folder = re.sub(r"[^A-Za-z0-9._\-]", "_", folder_name).strip("._-") or "racine"
    filename = f"inventaire_{safe_folder}.txt"

    return PlainTextResponse(
        content,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        }
    )


# --- 8. WEBSOCKET TELEMETRIE ---
async def _watch_client_close(websocket: WebSocket):
    try:
        while True:
            await websocket.receive()
    except Exception:
        return


def _snapshot_servers():
    with _servers_lock:
        return [dict(s) for s in servers_db]


@app.websocket("/ws/telemetry")
async def ws_telemetry(websocket: WebSocket, server_id: str = ""):
    if not ws_authorized(websocket):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    watcher = asyncio.create_task(_watch_client_close(websocket))
    mc_proc = None
    tracked_procs = {}
    cpu_cores = psutil.cpu_count() or 1
    scan_tick = 0

    server_dir = ""
    if server_id:
        srv = next((s for s in _snapshot_servers() if s["id"] == server_id), None)
        if srv:
            server_dir = srv.get("server_dir") or ""

    try:
        while not watcher.done():
            machine_cpu = psutil.cpu_percent(interval=None)
            ram = psutil.virtual_memory()

            mc_ram_mb = 0.0
            mc_cpu_percent = 0.0
            mc_running = False
            running_count = 0

            if server_id:
                if not server_dir and scan_tick % 3 == 0:
                    srv = next((s for s in _snapshot_servers() if s["id"] == server_id), None)
                    if srv:
                        server_dir = srv.get("server_dir") or ""

                if mc_proc is not None:
                    try:
                        if not mc_proc.is_running() or mc_proc.status() == psutil.STATUS_ZOMBIE:
                            mc_proc = None
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        mc_proc = None

                if mc_proc is None and server_dir and scan_tick % 2 == 0:
                    mc_proc = await asyncio.to_thread(server_process, server_dir)
                    if mc_proc is not None:
                        try:
                            mc_proc.cpu_percent(interval=None)
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            mc_proc = None

                if mc_proc is not None:
                    try:
                        mc_running = True
                        running_count = 1
                        mc_ram_mb = round(mc_proc.memory_info().rss / (1024 * 1024), 1)
                        raw_mc_cpu = mc_proc.cpu_percent(interval=None)
                        mc_cpu_percent = round(raw_mc_cpu / cpu_cores, 1)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        mc_proc = None
                        mc_running = False
                        running_count = 0
            else:
                # Mode global (Dashboard) : agrège tous les serveurs Minecraft actifs.
                if scan_tick % 3 == 0:
                    snapshot = _snapshot_servers()
                    scanned = await asyncio.to_thread(scan_server_processes)
                    active_pids = set()
                    for srv in snapshot:
                        proc = server_process(srv.get("server_dir") or "", scanned)
                        if proc is not None:
                            active_pids.add(proc.pid)
                            if proc.pid not in tracked_procs:
                                try:
                                    proc.cpu_percent(interval=None)
                                    tracked_procs[proc.pid] = proc
                                except (psutil.NoSuchProcess, psutil.AccessDenied):
                                    pass
                    for pid in list(tracked_procs.keys()):
                        if pid not in active_pids:
                            tracked_procs.pop(pid, None)

                total_ram_bytes = 0
                total_cpu_raw = 0.0
                for pid, proc in list(tracked_procs.items()):
                    try:
                        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                            tracked_procs.pop(pid, None)
                            continue
                        total_ram_bytes += proc.memory_info().rss
                        total_cpu_raw += proc.cpu_percent(interval=None)
                        running_count += 1
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        tracked_procs.pop(pid, None)

                if running_count > 0:
                    mc_running = True
                    mc_ram_mb = round(total_ram_bytes / (1024 * 1024), 1)
                    mc_cpu_percent = round(total_cpu_raw / cpu_cores, 1)

            scan_tick += 1
            await websocket.send_json({
                "type": "telemetry",
                "server_id": server_id,
                "cpu": machine_cpu,
                "mc_cpu": mc_cpu_percent,
                "ram_total_percent": ram.percent,
                "ram_used_gb": round(ram.used / (1024**3), 2),
                "ram_total_gb": round(ram.total / (1024**3), 2),
                "mc_ram_mb": mc_ram_mb,
                "mc_running": mc_running,
                "running_count": running_count,
            })
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        watcher.cancel()
        try:
            await watcher
        except Exception:
            pass


# --- 9. WEBSOCKET LOGS JVM ---
@app.websocket("/ws/logs")
async def ws_logs(websocket: WebSocket, server_id: str = ""):
    if not ws_authorized(websocket):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    if server_id:
        active_log_sockets.setdefault(server_id, set()).add(websocket)

    srv = next((s for s in _snapshot_servers() if s["id"] == server_id), None)
    candidates = server_log_paths(srv) if (srv and srv.get("server_dir")) else []

    watcher = asyncio.create_task(_watch_client_close(websocket))
    handle = None
    opened_path = None
    opened_inode = None
    waiting_announced = False

    try:
        while not watcher.done():
            target_log = next((p for p in candidates if os.path.exists(p)), None)
            if not target_log:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    handle = None
                    opened_path = None
                    opened_inode = None
                if not waiting_announced:
                    await websocket.send_json(
                        {"type": "log", "line": "[GOAT] En attente du fichier de log du serveur..."}
                    )
                    waiting_announced = True
                await asyncio.sleep(1)
                continue

            if waiting_announced:
                await websocket.send_json(
                    {"type": "log", "line": "[GOAT] Fichier de log détecté, lecture en cours."}
                )
                waiting_announced = False

            try:
                stat_info = os.stat(target_log)
            except OSError:
                await asyncio.sleep(0.5)
                continue

            inode = getattr(stat_info, "st_ino", None)
            switched_path = opened_path is not None and opened_path != target_log
            rotated = handle is not None and inode and opened_inode and inode != opened_inode

            if handle is None or switched_path or rotated or stat_info.st_size < handle.tell():
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                try:
                    handle = open(target_log, "rb")
                except OSError:
                    handle = None
                    await asyncio.sleep(0.5)
                    continue
                opened_path = target_log
                opened_inode = inode
                size = stat_info.st_size
                back = min(size, 64 * 1024)
                if size > back:
                    handle.seek(size - back)
                    handle.readline()
                raw_tail = handle.read().decode("utf-8", errors="replace").splitlines()
                for line in raw_tail[-30:]:
                    if line.strip():
                        await websocket.send_json({"type": "log", "line": line.rstrip()})
                continue

            raw_line = handle.readline()
            if raw_line:
                decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                await websocket.send_json({"type": "log", "line": decoded})
                continue

            await asyncio.sleep(0.25)

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        watcher.cancel()
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        sockets = active_log_sockets.get(server_id)
        if sockets is not None:
            sockets.discard(websocket)
            if not sockets:
                active_log_sockets.pop(server_id, None)


# --- 10. ROUTES DIRECTES VERS LES PAGES HTML DU PANEL ---
@app.get("/dashboard.html")
def get_dashboard():
    return FileResponse(os.path.join(config.PUBLIC_DIR, "dashboard.html"))


@app.get("/minecraft.html")
def get_minecraft():
    return FileResponse(os.path.join(config.PUBLIC_DIR, "minecraft.html"))


@app.get("/toolbox.html")
def get_toolbox():
    return FileResponse(os.path.join(config.PUBLIC_DIR, "toolbox.html"))


@app.get("/guide.html")
def get_guide():
    return FileResponse(os.path.join(config.PUBLIC_DIR, "guide.html"))


# --- 11. ASSETS STATIQUES ---
os.makedirs(config.PUBLIC_DIR, exist_ok=True)
app.mount("/", StaticFiles(directory=config.PUBLIC_DIR, html=True), name="static")

if __name__ == "__main__":
    import uvicorn

    if getattr(sys, "frozen", False):
        uvicorn.run(app, host=config.SERVER_HOST, port=config.SERVER_PORT)
    else:
        uvicorn.run("main:app", host=config.SERVER_HOST, port=config.SERVER_PORT, reload=True)
