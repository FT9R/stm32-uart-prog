"""Stdlib-only HTTP server: static UI, JSON API and SSE event stream.

Environment (no CLI args):
  STM32_WEB_HOST   bind address            (default 0.0.0.0)
  STM32_WEB_PORT   TCP port                (default 8080)
  STM32_WEB_TOKEN  access token            (default: random, printed at start; set empty to disable auth)
  STM32_WEB_DATA   uploads/state directory (default ~/.stm32_uart_prog)
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from intelhex import IntelHexError

from . import config, devices, runner
from .bootloader import STM32BL
from .job import Job
from .serial_port import SerialPort

HERE = Path(__file__).parent
DATA = Path(os.environ.get("STM32_WEB_DATA") or Path.home() / ".stm32_uart_prog")
UPLOADS = DATA / "uploads"
DUMPS = DATA / "dumps"
TOKEN = os.environ.get("STM32_WEB_TOKEN")
MAX_UPLOAD = 32 * 1024 * 1024
JOB = Job()
UPLOAD_LOCK = threading.Lock()

LOGIN = b"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>STM32 Programmer</title><body style="font:14px Segoe UI,sans-serif;background:#1e1e1e;color:#ccc;display:grid;place-items:center;height:100vh;margin:0">
<form style="display:grid;gap:10px;width:280px"><b>STM32 UART Programmer</b>
<input name=token type=password placeholder="Access token" autofocus style="padding:8px;background:#3c3c3c;border:1px solid #555;color:#fff">
<button style="padding:8px;background:#0e639c;border:0;color:#fff">Open</button></form>"""


def meta() -> dict:
    return {
        "devices": [
            {"pid": f"0x{d.pid:04X}", "name": d.name, "base": d.base, "flash": d.total, "layout": d.summary()}
            for d in sorted(devices.DEVICES, key=lambda d: d.name)
        ],
        "baudrates": STM32BL.BAUDRATES,
        "chunk": STM32BL.CHUNK,
        "default_address": devices.BASE,
        "uploads": str(UPLOADS),
    }


def files() -> list[dict]:
    out = []
    for p in sorted(UPLOADS.glob("*.hex"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime})
    return out


def store_upload(data: bytes, filename: str) -> tuple[str, bool]:
    digest = hashlib.sha256(data).digest()
    UPLOADS.mkdir(parents=True, exist_ok=True)
    with UPLOAD_LOCK:
        for path in UPLOADS.glob("*.hex"):
            if hashlib.sha256(path.read_bytes()).digest() == digest:
                return path.name, True

        stem = Path(filename).stem
        suffix = Path(filename).suffix
        name = filename
        counter = 1
        while (UPLOADS / name).exists():
            name = f"{stem}_{counter}{suffix}"
            counter += 1

        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=UPLOADS, delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(data)
            temp_path.replace(UPLOADS / name)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        return name, False


def ports() -> list[dict]:
    return [
        {"device": d, "description": p.description, "hwid": p.hwid, "manufacturer": p.manufacturer} for d, p in sorted(SerialPort.available().items())
    ]


class Handler(BaseHTTPRequestHandler):
    server_version = "stm32web"

    def log_message(self, format: str, *args):
        del format, args

    # ---- helpers
    def send(self, code: int, body: bytes = b"", ctype: str = "application/json", headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code: int = 200):
        self.send(code, json.dumps(obj).encode())

    def err(self, msg: str, code: int = 400):
        self.json({"error": msg}, code)

    def body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise ValueError("payload too large")
        return self.rfile.read(n) if n else b""

    def body_json(self) -> dict:
        raw = self.body()
        return json.loads(raw) if raw else {}

    def cookie_ok(self) -> bool:
        if not TOKEN:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tok" and hmac.compare_digest(v, TOKEN):
                return True
        return False

    # ---- dispatch
    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method: str):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        try:
            if path == "/" and method == "GET":
                tok = (q.get("token") or [""])[0]
                if TOKEN and tok and hmac.compare_digest(tok, TOKEN):
                    return self.send(302, b"", headers={"Location": "/", "Set-Cookie": f"tok={TOKEN}; HttpOnly; SameSite=Strict; Path=/"})
                if not self.cookie_ok():
                    return self.send(401, LOGIN, "text/html; charset=utf-8")
                return self.send(200, (HERE / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/favicon.ico":
                return self.send(204)
            if not self.cookie_ok():
                return self.err("unauthorized", 401)

            if method == "GET":
                if path == "/api/meta":
                    return self.json(meta())
                if path == "/api/ports":
                    return self.json(ports())
                if path == "/api/files":
                    return self.json(files())
                if path.startswith("/api/dump/"):
                    name = unquote(path[len("/api/dump/") :])
                    if not re.fullmatch(r"[\w.-]+\.hex", name, re.IGNORECASE):
                        return self.err("invalid dump filename", 404)
                    dump_path = DUMPS / name
                    if not dump_path.is_file():
                        return self.err("dump not found", 404)
                    return self.send(
                        200,
                        dump_path.read_bytes(),
                        "application/octet-stream",
                        {"Content-Disposition": f'attachment; filename="{name}"'},
                    )
                if path == "/api/events":
                    return self.sse(q)
            elif method == "POST":
                if path == "/api/hex":
                    return self.upload()
                if path == "/api/stat":
                    return self.stat()
                if path == "/api/start":
                    return self.start()
                if path == "/api/abort":
                    JOB.abort()
                    return self.json({"ok": True})
                if path == "/api/answer":
                    d = self.body_json()
                    return self.json({"ok": JOB.answer(str(d.get("pid")), bool(d.get("answer")))})
            elif method == "DELETE" and path == "/api/files":
                name = os.path.basename((q.get("name") or [""])[0])
                p = UPLOADS / name
                with UPLOAD_LOCK:
                    if name.endswith(".hex") and p.is_file():
                        p.unlink()
                return self.json({"ok": True})
            self.err("not found", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self.err(f"{type(e).__name__}: {e}", 500)
            except Exception:
                pass

    # ---- endpoints
    def upload(self):
        name = re.sub(r"[^\w.\- ]", "_", os.path.basename(unquote(self.headers.get("X-Filename") or "firmware.hex")))
        if not name.lower().endswith(".hex"):
            return self.err("only .hex files are supported")
        data = self.body()
        if not data:
            return self.err("empty file")
        stored_name, duplicate = store_upload(data, name)
        self.json({"name": stored_name, "duplicate": duplicate})

    def stat(self):
        try:
            c = config.stat_cfg(self.body_json(), str(UPLOADS))
            self.json(STM32BL(c["path"], c["flash_size"], c["crc_range"], config.resolve_device(c["device"])).info)
        except (ValueError, RuntimeError, TimeoutError, IntelHexError) as e:
            self.err(str(e))

    def start(self):
        try:
            c = config.prog_cfg(self.body_json(), str(UPLOADS))
            c["dump_dir"] = str(DUMPS)
            JOB.start(runner.run, c)
            self.json({"ok": True})
        except RuntimeError as e:
            self.err(str(e), 409)
        except ValueError as e:
            self.err(str(e))

    def sse(self, q):
        try:
            seq = int(self.headers.get("Last-Event-ID") or (q.get("last") or ["-1"])[0]) + 1
        except ValueError:
            seq = 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(b"retry: 2000\n\n")
            while True:
                evs = JOB.since(seq)
                if not evs:
                    self.wfile.write(b": ping\n\n")
                else:
                    for e in evs:
                        self.wfile.write(f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n".encode())
                    seq = evs[-1]["seq"] + 1
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    global TOKEN
    host = os.environ.get("STM32_WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("STM32_WEB_PORT", "8080"))
    if TOKEN is None:
        TOKEN = secrets.token_urlsafe(9)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    DUMPS.mkdir(parents=True, exist_ok=True)
    srv = Server((host, port), Handler)
    shown = "localhost" if host in ("0.0.0.0", "::") else host
    print(f"STM32 UART programmer UI: http://{shown}:{port}/" + (f"?token={TOKEN}" if TOKEN else "  (auth disabled)"))
    print(f"Uploads: {UPLOADS}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        JOB.abort()
        print("\nBye")
    finally:
        srv.server_close()
