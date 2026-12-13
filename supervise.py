#!/usr/bin/env python3
"""PID 1 for the Vintage Story container.

Starts VintagestoryServer.dll with its stdin kept open, and serves a small
manager on port 8790. A command from that page is one line written to the
game's console. SIGTERM (docker compose stop) writes /stop, waits for the
save, then exits. The manager port is published by Compose on the LAN
address only; this process binds inside the container.
"""

import json
import os
import pty
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

INSTALL = Path(os.environ.get("INSTALL_DIR", "/opt/vintagestory"))
DATA = Path(os.environ.get("DATA_DIR", "/data"))
MODS = DATA / "Mods"
CONFIG = DATA / "serverconfig.json"
ACCESS_FILES = {
    "whitelist": DATA / "Playerdata" / "playerswhitelisted.json",
    "banned": DATA / "Playerdata" / "playersbanned.json",
}
MARKER = DATA / ".homelab-seeded"
MANAGER_PORT = int(os.environ.get("MANAGER_PORT", "8790"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SERVER_PASSWORD = os.environ.get("SERVER_PASSWORD", "")
MOD_HOSTS = {
    "mods.vintagestory.at",
    "cdn.vintagestory.at",
    "moddbcdn.vintagestory.at",
}
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_LOG = 500
MAX_MOD_BYTES = 200 * 1024 * 1024

# Relative "Mods" is the base game, because the process cwd is the install.
# /data/Mods is where the manager puts downloaded zips.
MOD_PATHS = ("Mods", "/data/Mods")


def log(message):
    print(f"[vs] {message}", flush=True)


class Game:
    def __init__(self):
        self.proc = None
        self.master = None
        self.generation = 0
        self.state = "stopped"
        self.ready = False
        self.lines = []
        self.hold = False
        self.expect_exit = False
        self.seeding = False
        self.seed_started = False
        self.crashes = 0
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.shutdown = threading.Event()
        self.version = self._read_version()

    def _read_version(self):
        path = INSTALL / "VERSION"
        if path.is_file():
            return path.read_text().strip()
        return os.environ.get("VS_VERSION", "")

    def append_line(self, generation, text):
        clean = ANSI.sub("", text).rstrip()
        print(clean, flush=True)
        with self.lock:
            if generation != self.generation:
                return
            self.lines.append(clean)
            if len(self.lines) > MAX_LOG:
                self.lines = self.lines[-MAX_LOG:]
            if "Dedicated Server now running" in clean:
                self.ready = True
                self.state = "running"
                self.crashes = 0

    def snapshot(self, after):
        with self.lock:
            start = max(0, min(after, len(self.lines)))
            return {
                "lines": self.lines[start:],
                "cursor": len(self.lines),
                "state": self.state,
                "ready": self.ready,
                "version": self.version,
            }

    def start(self, *, user=False):
        if self.proc and self.proc.poll() is None:
            return
        self.hold = False
        if user:
            self.crashes = 0
        self._ensure_mods_path()
        dll = INSTALL / "VintagestoryServer.dll"
        if not dll.is_file():
            log(f"missing {dll}")
            self.state = "stopped"
            return
        master, slave = pty.openpty()
        self.generation += 1
        generation = self.generation
        try:
            self.proc = subprocess.Popen(
                ["dotnet", str(dll), "--dataPath", str(DATA)],
                cwd=str(INSTALL),
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            os.close(master)
            os.close(slave)
            log(f"failed to start the server: {exc}")
            self.state = "stopped"
            return
        os.close(slave)
        self._close_master()
        self.master = master
        self.ready = False
        self.state = "starting"
        threading.Thread(
            target=self._read_output, args=(master, generation), daemon=True
        ).start()
        log(f"game starting (pid {self.proc.pid})")

    def _read_output(self, master, generation):
        buf = b""
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self.append_line(generation, raw.decode("utf-8", "replace"))
        if buf:
            self.append_line(generation, buf.decode("utf-8", "replace"))

    def _close_master(self):
        if self.master is None:
            return
        try:
            os.close(self.master)
        except OSError:
            pass
        self.master = None

    def send(self, line):
        text = line.strip()
        if not text or "\n" in text or "\r" in text or len(text) > 300:
            raise ValueError("one console line, 300 characters or fewer")
        if not text.startswith("/"):
            text = "/" + text
        with self.write_lock:
            if self.master is None or self.proc is None or self.proc.poll() is not None:
                raise RuntimeError("the game is not running")
            os.write(self.master, (text + "\n").encode())
        return text

    def stop_game(self):
        """Ask the game to save and exit. The container stays up."""
        self.hold = True
        self.expect_exit = True
        self.state = "stopping"
        try:
            self.send("/stop")
        except (RuntimeError, ValueError, OSError):
            self._kill()

    def restart_game(self):
        self.hold = False
        self.crashes = 0
        if self.proc and self.proc.poll() is None:
            self.expect_exit = True
            self.state = "stopping"
            try:
                self.send("/stop")
                return
            except (RuntimeError, ValueError, OSError):
                self._kill()
        self.start(user=True)

    def _kill(self):
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()

    def on_exit(self, code):
        self.proc = None
        self._close_master()
        log(f"game exited ({code})")
        expected = self.expect_exit
        self.expect_exit = False
        if self.seeding:
            self.seeding = False
            self._apply_seed()
            MARKER.write_text("seeded\n")
            self.seed_started = True
            self.start()
            return
        if self.shutdown.is_set() or self.hold:
            self.state = "stopped"
            self.ready = False
            return
        if expected:
            self.state = "starting"
            self.start()
            return
        self.crashes += 1
        if self.crashes >= 3:
            self.hold = True
            self.state = "stopped"
            self.ready = False
            log("stopped after 3 quick exits; start it again from the manager")
            return
        self.state = "starting"
        time.sleep(3)
        if not self.shutdown.is_set() and not self.hold:
            self.start()

    def maybe_seed(self):
        if self.seed_started or self.seeding or MARKER.exists() or not self.ready:
            return
        if not CONFIG.is_file():
            return
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            log(f"could not read serverconfig.json yet: {exc}")
            return
        if not _needs_seed(cfg):
            MARKER.write_text("seeded\n")
            self.seed_started = True
            log("server config already has a password, private listing, and mod paths")
            return
        log("saving once so the password, mod folder, and private listing can be written")
        self.seeding = True
        self.expect_exit = True
        self.hold = False
        try:
            self.send("/stop")
        except (RuntimeError, ValueError, OSError) as exc:
            self.seeding = False
            log(f"could not send /stop for first-boot setup: {exc}")

    def _apply_seed(self):
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            log(f"leaving serverconfig.json unchanged: {exc}")
            return
        _apply_seed(cfg)
        tmp = CONFIG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(CONFIG)
        log("wrote password, mod paths, and AdvertiseServer false")

    def _ensure_mods_path(self):
        """Add /data/Mods if a later config rewrite dropped it. No other keys."""
        if not CONFIG.is_file():
            return
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return
        paths = list(cfg.get("ModPaths") or [])
        missing = [path for path in MOD_PATHS if path not in paths]
        if not missing:
            return
        cfg["ModPaths"] = paths + missing
        tmp = CONFIG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(CONFIG)
        log("added missing mod path: " + ", ".join(missing))

    def wait_until_stopped(self, timeout):
        proc = self.proc
        if proc is None:
            return
        try:
            self.send("/stop")
        except (RuntimeError, ValueError, OSError):
            pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.3)
        log("game did not exit after /stop; killing it")
        self._kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def player_targets(self):
        """Hostnames and IPs a player dials. The process cannot see the published address."""
        port = str(self.config_summary().get("port") or 42420)
        publish = os.environ.get("PUBLISH_PORT", "").strip()
        if publish.isdigit():
            port = publish
        targets = []
        seen = set()

        def add(raw):
            raw = raw.strip()
            if not raw:
                return
            host, sep, maybe_port = raw.rpartition(":")
            if sep and host and maybe_port.isdigit():
                text = raw
            else:
                text = f"{raw}:{port}"
            if text not in seen:
                seen.add(text)
                targets.append(text)

        for part in os.environ.get("PLAYER_ADDRESS", "").split(","):
            add(part)
        add(os.environ.get("LAN_IP", ""))
        return targets

    def config_summary(self):
        summary = {
            "password_set": False,
            "advertise": None,
            "whitelist_mode": None,
            "port": 42420,
        }
        if not CONFIG.is_file():
            return summary
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return summary
        summary["password_set"] = bool(cfg.get("Password"))
        summary["advertise"] = cfg.get("AdvertiseServer")
        summary["whitelist_mode"] = cfg.get("WhitelistMode")
        summary["port"] = cfg.get("Port", 42420)
        return summary


def _needs_seed(cfg):
    paths = cfg.get("ModPaths") or []
    if any(path not in paths for path in MOD_PATHS):
        return True
    if SERVER_PASSWORD and not cfg.get("Password"):
        return True
    if cfg.get("AdvertiseServer") is True or cfg.get("Upnp") is True:
        return True
    return False


def _apply_seed(cfg):
    paths = list(cfg.get("ModPaths") or [])
    for path in MOD_PATHS:
        if path not in paths:
            paths.append(path)
    cfg["ModPaths"] = paths
    if SERVER_PASSWORD and not cfg.get("Password"):
        cfg["Password"] = SERVER_PASSWORD
    cfg["AdvertiseServer"] = False
    cfg["Upnp"] = False


GAME = Game()
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
LOGIN_FAILS = []


def session_ok(handler):
    cookie = handler.headers.get("Cookie", "")
    token = ""
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "vsess":
            token = value
            break
    if not token:
        return False
    with SESSIONS_LOCK:
        started = SESSIONS.get(token)
        if started is None:
            return False
        if time.monotonic() - started > 12 * 3600:
            SESSIONS.pop(token, None)
            return False
        return True


def new_session():
    token = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        SESSIONS[token] = time.monotonic()
    return token


def drop_session(handler):
    cookie = handler.headers.get("Cookie", "")
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "vsess":
            with SESSIONS_LOCK:
                SESSIONS.pop(value, None)


def login_blocked():
    now = time.monotonic()
    while LOGIN_FAILS and now - LOGIN_FAILS[0] > 300:
        LOGIN_FAILS.pop(0)
    return len(LOGIN_FAILS) >= 8


def moddb_get(path):
    url = "https://mods.vintagestory.at" + path
    req = urllib.request.Request(url, headers={"User-Agent": "homelab-vintagestory"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def download_mod(url, filename):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in MOD_HOSTS:
        raise ValueError("refusing a download outside the mod site")
    if Path(filename).name != filename or not filename.endswith(".zip") or filename.startswith("."):
        raise ValueError("refusing that filename")
    dest = MODS / filename
    if dest.exists():
        raise FileExistsError(filename)
    MODS.mkdir(parents=True, exist_ok=True)
    partial = MODS / (filename + ".partial")
    opener = urllib.request.build_opener(_RedirectGuard)
    req = urllib.request.Request(url, headers={"User-Agent": "homelab-vintagestory"})
    written = 0
    try:
        with opener.open(req, timeout=120) as resp, partial.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_MOD_BYTES:
                    raise ValueError("mod zip is larger than 200 MB")
                out.write(chunk)
        if written < 4:
            raise ValueError("download was empty")
        with partial.open("rb") as check:
            if check.read(2) != b"PK":
                raise ValueError("download was not a zip")
        os.replace(partial, dest)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    return dest


class _RedirectGuard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlparse(newurl).hostname
        if host not in MOD_HOSTS:
            raise urllib.error.HTTPError(newurl, code, "redirect left the mod site", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            self._json(200, {"ok": True, "game": GAME.state})
            return
        if path in ("/", "/index.html"):
            self._html()
            return
        if not session_ok(self):
            self._json(401, {"error": "login"})
            return
        if path == "/api/status":
            self._json(200, self._status())
            return
        if path == "/api/log":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                after = int(query.get("after", ["0"])[0])
            except ValueError:
                after = 0
            self._json(200, GAME.snapshot(after))
            return
        if path == "/api/mods/installed":
            self._json(200, {"mods": installed_mods()})
            return
        if path == "/api/mods/search":
            self._search()
            return
        if path == "/api/mods/detail":
            self._detail()
            return
        if path == "/api/config":
            self._config_get()
            return
        if path == "/api/access":
            self._access_get()
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/login":
                self._login()
                return
            if path == "/logout":
                drop_session(self)
                self._json(200, {"ok": True}, clear_cookie=True)
                return
            if not session_ok(self):
                self._json(401, {"error": "login"})
                return
            body = self._body()
            if path == "/api/command":
                sent = GAME.send(str(body.get("line", "")))
                self._json(200, {"ok": True, "sent": sent})
            elif path == "/api/game/start":
                GAME.start(user=True)
                self._json(200, {"ok": True})
            elif path == "/api/game/stop":
                GAME.stop_game()
                self._json(200, {"ok": True})
            elif path == "/api/game/restart":
                GAME.restart_game()
                self._json(200, {"ok": True})
            elif path == "/api/mods/install":
                self._install(body)
            elif path == "/api/mods/remove":
                self._remove(body)
            elif path == "/api/config":
                self._config_put(body)
            elif path == "/api/access":
                self._access_put(body)
            else:
                self._json(404, {"error": "not found"})
        except FileExistsError as exc:
            self._json(409, {"error": f"{exc} is already in Mods"})
        except (ValueError, RuntimeError, OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})

    def _status(self):
        summary = GAME.config_summary()
        snap = GAME.snapshot(0)
        summary.update(
            {
                "game": snap["state"],
                "ready": snap["ready"],
                "version": snap["version"],
                "installed_mods": len(installed_mods()),
                "players": GAME.player_targets(),
            }
        )
        return summary

    def _login(self):
        if not ADMIN_PASSWORD:
            self._json(503, {"error": "ADMIN_PASSWORD is not set"})
            return
        if login_blocked():
            self._json(429, {"error": "too many tries; wait a few minutes"})
            return
        body = self._body()
        given = str(body.get("password", ""))
        if not secrets.compare_digest(given, ADMIN_PASSWORD):
            LOGIN_FAILS.append(time.monotonic())
            self._json(401, {"error": "wrong password"})
            return
        token = new_session()
        self._json(200, {"ok": True}, set_cookie=token)

    def _search(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        text = query.get("text", [""])[0].strip()
        if len(text) < 2:
            self._json(400, {"error": "type at least 2 characters"})
            return
        params = urllib.parse.urlencode(
            {"text": text, "orderby": "downloads", "orderdirection": "desc"}
        )
        try:
            payload = moddb_get("/api/mods?" + params)
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as exc:
            self._json(502, {"error": f"mod database: {exc}"})
            return
        mods = []
        for mod in (payload.get("mods") or [])[:20]:
            mods.append(
                {
                    "modid": mod.get("modid"),
                    "name": mod.get("name"),
                    "summary": mod.get("summary") or "",
                    "side": mod.get("side") or "",
                    "author": mod.get("author") or "",
                    "downloads": mod.get("downloads") or 0,
                    "id": (mod.get("modidstrs") or [None])[0] or mod.get("modid"),
                }
            )
        self._json(200, {"mods": mods})

    def _detail(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        mod_id = query.get("id", [""])[0].strip()
        if not mod_id or "/" in mod_id or ".." in mod_id:
            self._json(400, {"error": "missing mod id"})
            return
        try:
            payload = moddb_get("/api/mod/" + urllib.parse.quote(mod_id))
        except urllib.error.HTTPError as exc:
            self._json(502, {"error": f"mod database returned {exc.code}"})
            return
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as exc:
            self._json(502, {"error": f"mod database: {exc}"})
            return
        mod = payload.get("mod") or {}
        releases = []
        for rel in mod.get("releases") or []:
            releases.append(
                {
                    "releaseid": rel.get("releaseid"),
                    "filename": rel.get("filename"),
                    "modversion": rel.get("modversion"),
                    "tags": rel.get("tags") or [],
                    "downloads": rel.get("downloads") or 0,
                }
            )
        releases.sort(key=lambda item: item["releaseid"] or 0, reverse=True)
        self._json(
            200,
            {
                "name": mod.get("name"),
                "side": mod.get("side") or "",
                "version": GAME.version,
                "releases": releases[:15],
            },
        )

    def _install(self, body):
        mod_id = str(body.get("modid", "")).strip()
        try:
            release_id = int(body.get("releaseid"))
        except (TypeError, ValueError):
            self._json(400, {"error": "pick a release"})
            return
        if not mod_id or "/" in mod_id:
            self._json(400, {"error": "missing mod id"})
            return
        payload = moddb_get("/api/mod/" + urllib.parse.quote(mod_id))
        mod = payload.get("mod") or {}
        chosen = None
        for rel in mod.get("releases") or []:
            if rel.get("releaseid") == release_id:
                chosen = rel
                break
        if not chosen:
            self._json(404, {"error": "that release is not on the mod"})
            return
        filename = chosen.get("filename") or ""
        url = chosen.get("mainfile") or ""
        download_mod(url, filename)
        self._json(200, {"ok": True, "filename": filename, "restart": True})

    def _remove(self, body):
        filename = str(body.get("filename", ""))
        if Path(filename).name != filename or not filename.endswith(".zip"):
            self._json(400, {"error": "pick a zip in Mods"})
            return
        path = (MODS / filename).resolve()
        if path.parent != MODS.resolve() or not path.is_file() or path.is_symlink():
            self._json(404, {"error": "that zip is not in Mods"})
            return
        path.unlink()
        self._json(200, {"ok": True, "restart": True})

    def _config_get(self):
        self._json(
            200,
            {
                "filename": CONFIG.name,
                "text": read_private(CONFIG) if CONFIG.is_file() else "{\n}\n",
                "stopped": game_is_stopped(),
            },
        )

    def _config_put(self, body):
        if not game_is_stopped():
            self._json(400, {"error": "stop the game before saving serverconfig.json"})
            return
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            self._json(400, {"error": "paste the settings JSON"})
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self._json(400, {"error": f"invalid JSON: {exc.msg}"})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "serverconfig.json must be a JSON object"})
            return
        written = json.dumps(data, indent=2) + "\n"
        write_private(CONFIG, written)
        self._json(200, {"ok": True, "text": written})

    def _access_get(self):
        self._json(
            200,
            {
                "stopped": game_is_stopped(),
                "whitelist": access_entries("whitelist"),
                "banned": access_entries("banned"),
            },
        )

    def _access_put(self, body):
        kind = body.get("list")
        action = body.get("action")
        if kind not in ACCESS_FILES or action not in ("add", "remove"):
            self._json(400, {"error": "pick the whitelist or the ban list"})
            return
        try:
            name = player_name(body.get("name"))
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        reason = ban_reason(body.get("reason"))
        if game_is_stopped():
            try:
                access_edit(kind, action, name, reason)
            except (ValueError, FileExistsError) as exc:
                status = 409 if isinstance(exc, FileExistsError) else 400
                self._json(status, {"error": str(exc)})
                return
            self._json(200, {"ok": True, "entries": access_entries(kind)})
            return
        line = access_command(kind, action, name, reason)
        sent = GAME.send(line)
        self._json(200, {"ok": True, "sent": sent})

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            return {}
        if length < 0 or length > 100_000:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        data = json.loads(raw.decode())
        return data if isinstance(data, dict) else {}

    def _html(self):
        page = Path("/opt/vs-manager/manager.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'",
        )
        self.end_headers()
        self.wfile.write(page)

    def _json(self, status, payload, set_cookie=None, clear_cookie=False):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header(
                "Set-Cookie",
                f"vsess={set_cookie}; HttpOnly; SameSite=Strict; Path=/",
            )
        if clear_cookie:
            self.send_header(
                "Set-Cookie",
                "vsess=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
            )
        self.end_headers()
        self.wfile.write(raw)


def game_is_stopped():
    proc = GAME.proc
    return GAME.state == "stopped" and (proc is None or proc.poll() is not None)


def read_private(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("refusing that file")
    return path.read_text(encoding="utf-8-sig")


def write_private(path, text):
    if path.is_symlink():
        raise ValueError("refusing a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def player_name(value):
    name = str(value or "").strip()
    if (
        not name
        or len(name) > 64
        or any(ch.isspace() or ch in "/\\\"'" or ord(ch) < 32 for ch in name)
    ):
        raise ValueError("use the player name from the game menu, with no spaces")
    return name


def ban_reason(value):
    text = " ".join(str(value or "").split())
    if any(ch in text for ch in "\\\"'"):
        raise ValueError("leave quotes out of the reason")
    return text[:120]


def _load_list(path):
    if not path.exists():
        return []
    data = json.loads(read_private(path))
    if not isinstance(data, list):
        raise ValueError(f"{path.name} is not a list")
    return data


def _public_entry(entry):
    if isinstance(entry, str):
        return {"name": entry, "uid": "", "reason": "", "until": ""}
    if not isinstance(entry, dict):
        return None
    return {
        "name": str(entry.get("PlayerName") or ""),
        "uid": str(entry.get("PlayerUID") or ""),
        "reason": entry.get("Reason") or "",
        "until": str(entry.get("UntilDate") or ""),
    }


def access_entries(kind):
    try:
        rows = _load_list(ACCESS_FILES[kind])
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    return [item for item in (_public_entry(row) for row in rows) if item]


def _known_uid(name):
    path = DATA / "Playerdata" / "playerdata.json"
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        data = json.loads(read_private(path))
    except (OSError, ValueError, json.JSONDecodeError):
        return ""
    items = data.values() if isinstance(data, dict) else data if isinstance(data, list) else []
    for item in items:
        if isinstance(item, dict) and str(item.get("PlayerName", "")).lower() == name.lower():
            return str(item.get("PlayerUID") or "")
    return ""


def _same_player(entry, name):
    shown = _public_entry(entry)
    if not shown:
        return False
    folded = name.lower()
    return shown["name"].lower() == folded or (shown["uid"] and shown["uid"] == name)


def access_edit(kind, action, name, reason):
    path = ACCESS_FILES[kind]
    rows = _load_list(path)
    if action == "remove":
        kept = [row for row in rows if not _same_player(row, name)]
        if len(kept) == len(rows):
            raise ValueError(f"{name} is not on that list")
        write_private(path, json.dumps(kept, indent=2) + "\n")
        return
    if any(_same_player(row, name) for row in rows):
        raise FileExistsError(f"{name} is already on that list")
    rows.append(
        {
            "PlayerUID": _known_uid(name),
            "PlayerName": name,
            "UntilDate": "2075-01-01T00:00:00Z",
            "Reason": reason or None,
            "IssuedByPlayerName": "manager",
        }
    )
    write_private(path, json.dumps(rows, indent=2) + "\n")


def access_command(kind, action, name, reason):
    if kind == "whitelist" and action == "add":
        return f"/whitelist add {name}"
    if kind == "whitelist" and action == "remove":
        return f"/whitelist remove {name}"
    if kind == "banned" and action == "add":
        why = reason or "banned from the manager"
        return f"/ban {name} {why}"
    return f"/unban {name}"


def installed_mods():
    if not MODS.is_dir():
        return []
    names = []
    for path in sorted(MODS.iterdir(), key=lambda item: item.name.lower()):
        if path.is_file() and not path.is_symlink() and path.suffix.lower() == ".zip":
            names.append({"filename": path.name, "bytes": path.stat().st_size})
    return names


def serve():
    if not ADMIN_PASSWORD:
        log("ADMIN_PASSWORD is empty; the manager will refuse logins")
    httpd = ThreadingHTTPServer(("0.0.0.0", MANAGER_PORT), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log(f"manager on port {MANAGER_PORT}")
    return httpd


def drop_privileges():
    """A fresh Docker volume is root-owned. Claim it, then become PUID."""
    if os.geteuid() != 0:
        return
    uid = int(os.environ.get("PUID", "1000"))
    gid = int(os.environ.get("PGID", "1000"))
    DATA.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(DATA):
        os.chown(dirpath, uid, gid, follow_symlinks=False)
        for name in dirnames + filenames:
            os.chown(os.path.join(dirpath, name), uid, gid, follow_symlinks=False)
    os.setgid(gid)
    os.setuid(uid)
    log(f"running as uid {uid}")


def main():
    drop_privileges()
    if not os.access(DATA, os.W_OK):
        log(f"{DATA} is not writable by uid {os.getuid()}. chown it to PUID:PGID")
        sys.exit(1)
    MODS.mkdir(parents=True, exist_ok=True)

    def on_signal(signum, _frame):
        log(f"signal {signum}: saving the world")
        GAME.shutdown.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    serve()
    GAME.start()
    while not GAME.shutdown.wait(0.4):
        proc = GAME.proc
        if proc is not None and proc.poll() is not None:
            GAME.on_exit(proc.returncode)
            continue
        GAME.maybe_seed()
    GAME.hold = True
    GAME.wait_until_stopped(75)
    sys.exit(0)


if __name__ == "__main__":
    main()
