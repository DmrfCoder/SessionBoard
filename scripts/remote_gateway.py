"""Private-network HTTP gateway for a loopback Codex board over SSH -R.

Run on a trusted relay host. The board itself and its hook token stay on Mac.
"""

import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import os
from pathlib import Path
import re
from urllib.parse import urlsplit


LISTEN_HOST = os.environ.get("BOARD_GATEWAY_HOST", "10.37.0.157")
LISTEN_PORT = int(os.environ.get("BOARD_GATEWAY_PORT", "50543"))
UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = int(os.environ.get("BOARD_TUNNEL_PORT", "50542"))
BOARD_ORIGIN = os.environ.get("BOARD_LOCAL_ORIGIN", "http://127.0.0.1:50544")
PUBLIC_ORIGIN = f"http://{LISTEN_HOST}:{LISTEN_PORT}"
PUBLIC_ORIGINS = set(os.environ.get("BOARD_PUBLIC_ORIGINS", PUBLIC_ORIGIN).split(","))
PUBLIC_HOSTS = {urlsplit(origin).netloc for origin in PUBLIC_ORIGINS}
BASE_PATH = os.environ.get("BOARD_BASE_PATH", "").rstrip("/")
if BASE_PATH and not re.fullmatch(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", BASE_PATH):
    raise ValueError("Invalid board base path")
TOKEN_HASH = Path(os.environ["BOARD_TOKEN_HASH_FILE"]).read_text().strip()
PERSONAL_LINK = re.compile(r"^/([A-Za-z0-9_-]{16})/?$")
TASK_WRITE = re.compile(r"^/api/sessions/[0-9a-f-]{36}/(?:followup|questions|approval|read|archive|title|interrupt|confirmation(?:/resolve)?)$")
# A session's own images, and images pasted into a new-session draft before it exists.
IMAGE_UPLOAD = re.compile(r"^/api/(?:sessions|drafts)/[0-9a-f-]{36}/uploads$")
# The board's change stream (server-sent events) is relayed as it arrives, never buffered.
EVENT_STREAM = "/api/events"
EVENT_IDLE_TIMEOUT = 60  # the board pings every 15 s; silence this long means the tunnel is gone


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # URLs can carry task identifiers; avoid writing request lines to logs.
        return

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        if not any(name.lower() == "cache-control" for name, _ in headers):
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and status != 304:
            self.wfile.write(body)

    def valid_token(self, token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{16}", token):
            return False
        actual = hashlib.sha256(token.encode("ascii")).hexdigest()
        return hmac.compare_digest(actual, TOKEN_HASH)

    def authenticated(self):
        try:
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            return self.valid_token(cookies["board_access"].value)
        except (KeyError, ValueError):
            return False

    def do_GET(self):
        self.proxy()

    def do_HEAD(self):
        self.proxy()

    def do_POST(self):
        self.proxy()

    def do_PUT(self):
        self.proxy()

    def proxy(self):
        if self.headers.get("Host") not in PUBLIC_HOSTS:
            self.reply(403)
            return
        parsed = urlsplit(self.path)
        if BASE_PATH and not parsed.path.startswith(BASE_PATH + "/"):
            self.reply(404)
            return
        path = parsed.path[len(BASE_PATH):]
        upstream_path = path + ("?" + parsed.query if parsed.query else "")
        if match := PERSONAL_LINK.fullmatch(path):
            token = match.group(1)
            if self.command != "GET" or not self.valid_token(token):
                self.reply(403)
                return
            # Feishu/browser messages initiate a cross-site top-level GET.
            # Strict suppresses this freshly set cookie on the 303 redirect,
            # making a valid personal link land on a 403 page. Lax admits that
            # navigation; writes still require an exact approved Origin below.
            cookie = f"board_access={token}; Path={BASE_PATH or '/'}; HttpOnly; SameSite=Lax"
            self.reply(303, headers=(("Location", BASE_PATH + "/" + ("?" + parsed.query if parsed.query else "")), ("Set-Cookie", cookie)))
            return
        if not self.authenticated():
            self.reply(403, b"Open your personal board URL", (("Content-Type", "text/plain; charset=utf-8"),))
            return
        if path == "/api/hook":
            self.reply(404)
            return
        if self.command == "GET" and path == EVENT_STREAM:
            self.stream(upstream_path)
            return
        uploading = False
        if self.command in {"POST", "PUT"}:
            uploading = self.command == "POST" and bool(IMAGE_UPLOAD.fullmatch(path))
            allowed = bool(TASK_WRITE.fullmatch(path) or uploading or (
                self.command == "POST" and path in {"/api/threads", "/api/antigravity-transport", "/api/teams/aiden-gemini"}
            ))
            if not allowed or self.headers.get("Origin") not in PUBLIC_ORIGINS:
                self.reply(403)
                return
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0]
            if content_type not in ({"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"} if uploading else {"application/json"}):
                self.reply(415)
                return
        elif self.command not in {"GET", "HEAD"}:
            self.reply(405)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > (8 * 1024 * 1024 if uploading else 256 * 1024):
                self.reply(413)
                return
            body = self.rfile.read(length) if length else None
            connection = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=25)
            headers = {"Host": urlsplit(BOARD_ORIGIN).netloc, "Accept": self.headers.get("Accept", "*/*")}
            if (ae := self.headers.get("Accept-Encoding")):
                clean_ae = ae.replace("\r", "").replace("\n", "").strip()[:256]
                if clean_ae:
                    headers["Accept-Encoding"] = clean_ae
            if self.command in {"GET", "HEAD"} and (inm := self.headers.get("If-None-Match")):
                clean_inm = inm.replace("\r", "").replace("\n", "")[:512]
                if clean_inm:
                    headers["If-None-Match"] = clean_inm
            if self.command in {"POST", "PUT"}:
                headers.update({"Origin": BOARD_ORIGIN, "Content-Type": content_type})
            connection.request(self.command, upstream_path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read()
            if response.status == 304:
                content = b""
            content_encoding = response.getheader("Content-Encoding")
            if BASE_PATH and response.status != 304 and not content_encoding and response.getheader("Content-Type", "").startswith("text/html"):
                content = content.replace(b"<head>", ("<head><meta name=\"board-base-path\" content=\"" + BASE_PATH + "\">").encode(), 1)
                content = content.replace(b'src="/assets/', ('src="' + BASE_PATH + '/assets/').encode())
            response_headers = []
            for name in ("Content-Type", "Location"):
                value = response.getheader(name)
                if value:
                    if name == "Location" and value.startswith("/") and not value.startswith("//"):
                        value = BASE_PATH + value
                    response_headers.append((name, value))
            if content_encoding:
                clean_ce = content_encoding.replace("\r", "").replace("\n", "").strip()[:64]
                if clean_ce:
                    response_headers.append(("Content-Encoding", clean_ce))
            vary = response.getheader("Vary")
            if vary:
                clean_vary = vary.replace("\r", "").replace("\n", "").strip()[:128]
                if clean_vary:
                    response_headers.append(("Vary", clean_vary))
            if self.command in {"GET", "HEAD"} and response.status in {200, 304}:
                etag = response.getheader("ETag")
                if etag:
                    clean_etag = etag.replace("\r", "").replace("\n", "").strip()[:256]
                    if clean_etag:
                        response_headers.append(("ETag", clean_etag))
                cache_control = response.getheader("Cache-Control")
                if cache_control:
                    clean_cc = cache_control.replace("\r", "").replace("\n", "").strip()[:256]
                    if clean_cc.lower().startswith(("private", "no-store", "no-cache")):
                        response_headers.append(("Cache-Control", clean_cc))
            self.reply(response.status, content, response_headers)
            connection.close()
        except (OSError, ValueError, http.client.HTTPException):
            self.reply(502, b"Mac board is unavailable", (("Content-Type", "text/plain; charset=utf-8"),))


    def stream(self, upstream_path):
        try:
            connection = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=EVENT_IDLE_TIMEOUT)
            connection.request("GET", upstream_path, headers={"Host": urlsplit(BOARD_ORIGIN).netloc, "Accept": "text/event-stream"})
            response = connection.getresponse()
        except (OSError, ValueError, http.client.HTTPException):
            self.reply(502, b"Mac board is unavailable", (("Content-Type", "text/plain; charset=utf-8"),))
            return
        try:
            if response.status != 200 or not response.getheader("Content-Type", "").startswith("text/event-stream"):
                self.reply(response.status if response.status != 200 else 502, response.read(65536))
                return
            self.send_response(200)
            for name, value in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                                ("X-Accel-Buffering", "no"), ("X-Content-Type-Options", "nosniff"),
                                ("Referrer-Policy", "no-referrer"), ("Connection", "close")):
                self.send_header(name, value)
            self.end_headers()
            self.close_connection = True
            while True:
                chunk = response.read1(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            connection.close()


def main():
    if not re.fullmatch(r"[0-9a-f]{64}", TOKEN_HASH):
        raise ValueError("Invalid token hash")
    with Gateway((LISTEN_HOST, LISTEN_PORT), Handler) as server:
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
