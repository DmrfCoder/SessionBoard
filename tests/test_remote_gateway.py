"""Exercise authenticated subpath forwarding against an actual local upstream."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

TOKEN = "0123456789abcdef"
SID = "01a13323-1f19-7ec2-af68-1fe2ce0cd6ae"


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(200)
        if self.path.startswith("/api/"):
            content = json.dumps(dict(path=self.path, body=body.decode(), origin=self.headers.get("Origin"))).encode()
            self.send_header("Content-Type", "application/json")
        else:
            content = b'<html><head></head><script src="/assets/vendor/marked.umd.js"></script></html>'
            self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST = do_PUT = serve


class GatewaySubpathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        token = Path(cls.temp.name) / "access.sha256"
        token.write_text(hashlib.sha256(TOKEN.encode()).hexdigest())
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        with patch.dict(os.environ, BOARD_TOKEN_HASH_FILE=str(token), BOARD_BASE_PATH="/condex",
                        BOARD_PUBLIC_ORIGINS="http://jofun.net,https://jofun.net",
                        BOARD_TUNNEL_PORT=str(cls.upstream.server_port)):
            spec = importlib.util.spec_from_file_location("gateway_test", Path(__file__).resolve().parents[1] / "scripts/remote_gateway.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        cls.gateway = module.Gateway(("127.0.0.1", 0), module.Handler)
        threading.Thread(target=cls.gateway.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.gateway, cls.upstream):
            server.shutdown()
            server.server_close()
        cls.temp.cleanup()

    def exchange(self, path, method="GET", body=None, cookie=True, origin=None, host="jofun.net"):
        headers = {"Host": host}
        if cookie:
            headers["Cookie"] = "board_access=" + TOKEN
        if origin:
            headers.update(Origin=origin, **{"Content-Type": "application/json"})
        client = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=3)
        client.request(method, path, body=body, headers=headers)
        response = client.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        client.close()
        return result

    def test_personal_url_keeps_subpath_cookie_and_task_selection(self):
        status, headers, _ = self.exchange("/condex/" + TOKEN + "?task=" + SID, cookie=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/condex/?task=" + SID)
        self.assertIn("Path=/condex;", headers["Set-Cookie"])
        self.assertIn("HttpOnly; SameSite=Lax", headers["Set-Cookie"])
        self.assertNotIn("SameSite=Strict", headers["Set-Cookie"])

    def test_root_is_not_public_and_invalid_link_does_not_authorize(self):
        self.assertEqual(self.exchange("/condex/", cookie=False)[0], 403)
        self.assertEqual(self.exchange("/condex/abcdefghijklmnop", cookie=False)[0], 403)
        self.assertEqual(self.exchange("/api/sessions")[0], 404)

    def test_html_declares_subpath_and_prefixes_vendor_assets(self):
        status, _, content = self.exchange("/condex/")
        self.assertEqual(status, 200)
        self.assertIn(b'name="board-base-path" content="/condex"', content)
        self.assertIn(b'src="/condex/assets/vendor/', content)

    def test_api_path_and_query_are_forwarded_without_prefix(self):
        status, _, body = self.exchange("/condex/api/sessions?test=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["path"], "/api/sessions?test=1")

    def test_http_and_https_followups_preserve_payload_and_local_origin(self):
        for origin in ("http://jofun.net", "https://jofun.net"):
            status, _, body = self.exchange("/condex/api/sessions/" + SID + "/followup", "POST", '{"prompt":"test"}', origin=origin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["body"], '{"prompt":"test"}')
            self.assertEqual(json.loads(body)["origin"], "http://127.0.0.1:50544")

    def test_origin_host_and_internal_hook_access_are_checked(self):
        self.assertEqual(self.exchange("/condex/api/sessions/" + SID + "/followup", "POST", "{}", origin="https://other.example")[0], 403)
        self.assertEqual(self.exchange("/condex/api/sessions", host="other.example")[0], 403)
        self.assertEqual(self.exchange("/condex/api/hook")[0], 404)


if __name__ == "__main__":
    unittest.main()
