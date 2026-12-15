"""Exercise authenticated subpath forwarding against an actual local upstream."""
import gzip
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
STREAM_GATE = threading.Event()


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve(self):
        if self.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"data: 1\n\n")
            self.wfile.flush()
            STREAM_GATE.wait(3)  # the gateway must relay the first event before the stream ends
            self.wfile.write(b"data: 2\n\n")
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(200)
        if self.path.startswith("/api/"):
            raw_json = json.dumps(dict(
                path=self.path,
                body=body.decode(),
                origin=self.headers.get("Origin"),
                accept_encoding=self.headers.get("Accept-Encoding"),
                pad="x" * 2048 if "big=1" in self.path else "",
            )).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Vary", "Accept-Encoding")
            if "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and len(raw_json) >= 1024:
                content = gzip.compress(raw_json, compresslevel=5)
                self.send_header("Content-Encoding", "gzip")
            else:
                content = raw_json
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

    def exchange(self, path, method="GET", body=None, cookie=True, origin=None, host="jofun.net", extra_headers=None):
        headers = {"Host": host}
        if cookie:
            headers["Cookie"] = "board_access=" + TOKEN
        if origin:
            headers.update(Origin=origin, **{"Content-Type": "application/json"})
        if extra_headers:
            headers.update(extra_headers)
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

    def test_archive_and_draft_image_upload_are_forwarded(self):
        status, _, body = self.exchange("/condex/api/sessions/" + SID + "/archive", "POST", '{"archived":true}', origin="https://jofun.net")
        self.assertEqual((status, json.loads(body)["path"]), (200, "/api/sessions/" + SID + "/archive"))
        t_status, _, t_body = self.exchange("/condex/api/antigravity-transport", "POST", '{"mode":"cli"}', origin="https://jofun.net")
        self.assertEqual((t_status, json.loads(t_body)["path"]), (200, "/api/antigravity-transport"))
        # Past the path allowlist (403), the upload is then held to image types (415 for JSON).
        self.assertEqual(self.exchange("/condex/api/drafts/" + SID + "/uploads", "POST", "{}", origin="https://jofun.net")[0], 415)
        self.assertEqual(self.exchange("/condex/api/drafts/" + SID + "/other", "POST", "{}", origin="https://jofun.net")[0], 403)

    def test_origin_host_and_internal_hook_access_are_checked(self):
        self.assertEqual(self.exchange("/condex/api/sessions/" + SID + "/followup", "POST", "{}", origin="https://other.example")[0], 403)
        self.assertEqual(self.exchange("/condex/api/sessions", host="other.example")[0], 403)
        self.assertEqual(self.exchange("/condex/api/hook")[0], 404)

    def test_event_stream_is_relayed_as_it_arrives(self):
        client = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=3)
        client.request("GET", "/condex/api/events", headers={"Host": "jofun.net", "Cookie": "board_access=" + TOKEN})
        response = client.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
        self.assertEqual(response.readline(), b"data: 1\n", "first event arrives while the stream is still open")
        STREAM_GATE.set()
        self.assertEqual(response.read(), b"\ndata: 2\n\n")
        client.close()
        self.assertEqual(self.exchange("/condex/api/events", cookie=False)[0], 403)

    def test_gateway_forwards_accept_encoding_and_relays_gzip_response(self):
        status, headers, raw = self.exchange(
            "/condex/api/sessions?big=1",
            extra_headers={"Accept-Encoding": "gzip, deflate"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", headers.get("Vary", ""))
        decoded = json.loads(gzip.decompress(raw))
        self.assertEqual(decoded["path"], "/api/sessions?big=1")
        self.assertIn("gzip", (decoded.get("accept_encoding") or "").lower())
        self.assertEqual(len(decoded["pad"]), 2048)

        st2, hdr2, raw2 = self.exchange("/condex/api/sessions?big=1")
        self.assertEqual(st2, 200)
        self.assertIsNone(hdr2.get("Content-Encoding"))
        self.assertEqual(len(json.loads(raw2)["pad"]), 2048)


if __name__ == "__main__":
    unittest.main()


class ScheduleRemoteWhitelistTests(unittest.TestCase):
    JOB = 'sched_0123456789ab'
    RUN = 'srun_0123456789abcdef'

    def operations(self):
        base = '/api/schedules'
        job = base + '/' + self.JOB
        return [('GET', base, 0), ('GET', base+'/runs', 0), ('GET', job, 0), ('GET', job+'/runs', 0),
                ('POST', base, 256*1024), ('POST', base+'/preview', 16*1024), ('PUT', job, 256*1024),
                *[('POST', job+'/'+action, 4*1024) for action in ('delete','pause','resume','run-now')],
                ('POST',base+'/runs/'+self.RUN+'/cancel',4*1024)]

    def test_all_twelve_routes_allow_owner_and_deny_share(self):
        from tatai.remote.routes import check_request, check_share_request
        from types import SimpleNamespace
        for method,path,limit in self.operations():
            for mode in ('read','interact'):
                with self.subTest(method=method,path=path,mode=mode):
                    headers=[('content-type','application/json')] if limit else []
                    self.assertTrue(check_request(method,path,headers,limit,{}).allowed)
                    result=check_share_request(method,path,headers,limit,SimpleNamespace(session_id=SID,mode=mode))
                    self.assertFalse(result.allowed);self.assertEqual(result.status,403)

    def test_ids_methods_queries_and_body_limits(self):
        from tatai.remote.routes import check_request
        def status(method,path,headers=(),length=0):
            return check_request(method,path,headers,length,{}).status
        base='/api/schedules'
        self.assertEqual(status('GET',base+'?session_id='+SID+'&status=active'),0)
        self.assertEqual(status('GET',base+'/'+self.JOB+'?include_script=true&limit=200'),0)
        for query in ('status=running','session_id=bad','limit=1','status=active&status=paused'):
            self.assertEqual(status('GET',base+'?'+query),400)
        for query in ('limit=-1','limit=x','include_script=yes','unknown=1'):
            self.assertEqual(status('GET',base+'/'+self.JOB+'?'+query),400)
        for bad in ('sched_0123456789a','sched_0123456789AB','sched_0123456789ab0','../'+self.JOB):
            self.assertEqual(status('GET',base+'/'+bad),403)
        self.assertEqual(status('POST',base+'/runs/srun_0123456789abcdeg/cancel'),403)
        for method in ('DELETE','PATCH','HEAD'):
            self.assertEqual(status(method,base+'/'+self.JOB),403)
        for method,path,limit in self.operations():
            if limit:
                self.assertEqual(status(method,path,[('content-type','application/json')],limit+1),413)
                self.assertEqual(status(method,path,[('content-type','text/plain')],2),415)
                self.assertEqual(status(method,path+'?unexpected=1',[('content-type','application/json')],2),400)
            else:
                self.assertEqual(status(method,path,length=1),400)
