"""Short-lived loopback wizard. No commands or filesystem paths are accepted over HTTP."""

import argparse
import json
import os
import secrets
import socket
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from dbmetron.settings import PORT

from .core import CURRENT, PROFILES, SOURCE, install, scan

WEB = SOURCE / "installer/web"
ASSETS = {
    "/": (WEB / "index.html", "text/html"),
    "/app.js": (WEB / "app.js", "text/javascript"),
    "/style.css": (WEB / "style.css", "text/css"),
    "/theme.js": (SOURCE / "dbmetron/web/theme.js", "text/javascript"),
    "/mark.svg": (SOURCE / "dbmetron/web/mark.svg", "image/svg+xml"),
}


class Wizard(ThreadingHTTPServer):
    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.state = dict(phase="idle", progress=0, logs=[])
        self.stop = threading.Event()
        self.last = time.monotonic()
        self.listener = None

    def log(self, percent, line):
        with self.lock:
            self.state["progress"] = percent
            self.state["logs"].append(line)

    def worker(self, profile):
        try:
            install(profile, self.log)
        except Exception as error:
            with self.lock:
                self.state.update(phase="failed", error=str(error))
        else:
            with self.lock:
                self.state.update(phase="ready")
        finally:
            self.last = time.monotonic()

    def action(self, path, body):
        with self.lock:
            self.last = time.monotonic()
            if self.stop.is_set() or self.listener is not None:
                raise ValueError("This wizard has closed.")
            phase = self.state["phase"]
            if path == "/status" and body == {}:
                return dict(self.state, logs=self.state["logs"].copy())
            if phase == "running":
                raise ValueError("Installation is already in progress.")
            if path == "/scan" and body == {}:
                return scan()
            if path == "/exit" and body == {}:
                return {"closed": True}
            if (
                path == "/install"
                and isinstance(body, dict)
                and set(body) == {"profile"}
                and body["profile"] in PROFILES
            ):
                self.state = dict(
                    phase="running", progress=0, logs=[], profile=body["profile"]
                )
                threading.Thread(target=self.worker, args=(body["profile"],)).start()
                return {"started": True}
            if path == "/launch" and body == {} and phase == "ready":
                try:
                    self.listener = socket.create_server(("127.0.0.1", PORT))
                except OSError as exc:
                    raise ValueError(
                        f"Port {PORT} is busy. Stop the other controller and retry."
                    ) from exc
                return dict(
                    url=f"http://127.0.0.1:{PORT}/?profile={self.state['profile']}#setup"
                )
            raise ValueError("Invalid request for this installation step.")


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *args):
        pass

    def reply(self, code, content, kind="application/json"):
        if isinstance(content, dict):
            content = json.dumps(content).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def valid_host(self):
        return self.headers.get_all("Host") == [urlsplit(self.server.origin).netloc]

    def do_GET(self):
        if not self.valid_host():
            return self.reply(403, {})
        if self.path not in ASSETS:
            return self.reply(404, {})
        file, kind = ASSETS[self.path]
        self.reply(200, file.read_bytes(), kind)

    def do_POST(self):
        if (
            not self.valid_host()
            or self.headers.get("Origin") != self.server.origin
            or not secrets.compare_digest(
                self.headers.get("X-Setup-Token", "").encode(),
                self.server.token.encode(),
            )
        ):
            return self.reply(
                403, {"error": "Open the private link printed by the installer."}
            )
        if (
            self.headers.get_content_type() != "application/json"
            or "Transfer-Encoding" in self.headers
        ):
            return self.reply(415, {"error": "Expected a JSON request."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 512:
                raise ValueError("Invalid request length.")
            result = self.server.action(self.path, json.loads(self.rfile.read(size)))
        except (ValueError, OSError) as exc:
            return self.reply(400, {"error": str(exc)})
        try:
            self.reply(200, result)
        finally:
            if self.path in ("/launch", "/exit"):
                self.server.stop.set()


def main():
    parser = argparse.ArgumentParser(description="DBMetron web installation wizard")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print a private setup link for an SSH tunnel.",
    )
    parser.add_argument("--port", default=9090, type=int)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Run setup as your regular user.")
    if not 1 <= args.port <= 65535 or not 1 <= PORT <= 65535 or args.port == PORT:
        parser.error("Choose distinct setup and dashboard ports from 1 through 65535.")
    try:
        server = Wizard(args.port)
    except OSError:
        parser.error(
            "Could not start the wizard. Close any existing installer or select another --port."
        )
    with server:
        url = server.origin + "/#" + server.token
        print("Private setup link • " + url, flush=True)
        if args.no_browser:
            print(
                f"Forward both ports with ssh -N -L {args.port}:127.0.0.1:{args.port} -L {PORT}:127.0.0.1:{PORT} user@controller",
                flush=True,
            )
        else:
            webbrowser.open(url)
        server.timeout = 0.25
        while not server.stop.is_set():
            server.handle_request()
            if (
                server.state["phase"] != "running"
                and time.monotonic() - server.last > 1800
            ):
                return
    if server.listener is not None:
        # Keep the dashboard port reserved until Werkzeug takes ownership.
        fd = server.listener.fileno()
        os.set_inheritable(fd, True)
        start = str(CURRENT / "start.sh")
        os.execv(start, [start, "--no-browser", "--socket", str(fd)])
