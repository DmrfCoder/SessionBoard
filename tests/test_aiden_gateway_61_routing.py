"""Unit tests for Aiden Gateway Codex 6.1 routing, quota/cooldown checks, and wire-model stripping."""

from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import app_server_bridge as bridge_module


class ModelSpecAndProviderTests(unittest.TestCase):
    def setUp(self):
        self._orig_cache_ids = set(bridge_module._AIDEN_MODEL_CACHE["ids"])

    def tearDown(self):
        bridge_module._AIDEN_MODEL_CACHE["ids"] = self._orig_cache_ids

    def test_parse_model_spec(self):
        self.assertEqual(bridge_module.parse_model_spec(None), (None, ""))
        self.assertEqual(bridge_module.parse_model_spec(""), (None, ""))
        self.assertEqual(bridge_module.parse_model_spec("   "), (None, ""))
        self.assertEqual(bridge_module.parse_model_spec("aiden_gw/"), (None, ""))
        self.assertEqual(bridge_module.parse_model_spec("  AIDEN_GW/   "), (None, ""))
        self.assertEqual(
            bridge_module.parse_model_spec("  aiden_gw/gpt-6.1-sol  "),
            ("aiden_gw", "gpt-6.1-sol"),
        )
        self.assertEqual(
            bridge_module.parse_model_spec("AIDEN_GW/team-gpt-6.1"),
            ("aiden_gw", "team-gpt-6.1"),
        )
        self.assertEqual(bridge_module.parse_model_spec("  gpt-6.2-sol "), (None, "gpt-6.2-sol"))

    def test_resolve_model_provider_with_and_without_config(self):
        bridge_module._AIDEN_MODEL_CACHE["ids"] = {"gpt-6.1-sol", "custom-aiden-model"}

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"):
            self.assertEqual(
                bridge_module.resolve_model_provider_and_wire_model("aiden_gw/gpt-6.1-sol"),
                ("aiden_gw", "gpt-6.1-sol"),
            )
            self.assertIsNone(bridge_module.resolve_model_provider("gpt-6.1-sol"))
            self.assertIsNone(bridge_module.resolve_model_provider("gpt-6.2-sol"))
            self.assertEqual(bridge_module.resolve_model_provider("team-gpt-6.1"), "aiden_gw")
            self.assertEqual(bridge_module.resolve_model_provider("aiden_gw/team-gpt-6.1"), "aiden_gw")
            self.assertEqual(bridge_module.resolve_model_provider("custom-aiden-model"), "aiden_gw")

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value=None):
            self.assertEqual(
                bridge_module.resolve_model_provider_and_wire_model("aiden_gw/gpt-6.1-sol"),
                (None, "gpt-6.1-sol"),
            )
            self.assertIsNone(bridge_module.resolve_model_provider("gpt-6.1-sol"))
            self.assertIsNone(bridge_module.resolve_model_provider("gpt-6.2-sol"))
            self.assertIsNone(bridge_module.resolve_model_provider("team-gpt-6.1"))
            self.assertIsNone(bridge_module.resolve_model_provider("aiden_gw/team-gpt-6.1"))


class AgentPlanFilteringTests(unittest.TestCase):
    def test_identifiers_and_metadata(self):
        disabled = ["agentplan/gpt-6.2-sol", " AIDEN_GW/AgentPlan/gpt-6.1-sol ",
                    "volcengine-coding-plan/agentplan/ark-code-latest",
                    {"id": "custom", "source": " PLAN "},
                    {"id": "custom", "owned_by": "Plan"},
                    {"id": "provider/AgentPlan/custom"}]
        for item in disabled:
            with self.subTest(item=item):
                self.assertTrue(bridge_module.is_agentplan_model(item))
        for item in ["aiu-gpt-6.1-sol", "custom/agentplanet/model", {"id": "custom", "source": "shared"}]:
            self.assertFalse(bridge_module.is_agentplan_model(item))
        for spec in [*disabled[:3], "ark-connector/gpt-6.1-sol", "ARKCLI_AGENT_PLAN/gpt-6.1-sol"]:
            with self.subTest(spec=spec), patch.object(bridge_module, "_read_aiden_gw_config") as config:
                route = bridge_module.resolve_aiden_model_availability(spec)
                self.assertFalse(route["available"])
                self.assertEqual(route["reason"], "agentplan_disabled")
                self.assertIsNone(bridge_module.resolve_model_provider(spec))
                self.assertIsNone(bridge_module.aiden_channel_for_model(spec))
                with self.assertRaisesRegex(bridge_module.BridgeError, "Agent Plan"):
                    bridge_module.resolve_codex_launch_channel(model=spec)
                config.assert_not_called()

    def test_live_catalog_fallback_and_cached_catalog_filtering(self):
        import json
        rows = [{"id": "aiu-gpt-6.1-sol"}, {"id": "agentplan/gpt-6.2-sol"},
                {"id": "source-model", "source": " PLAN "},
                {"id": "owner-model", "owned_by": "Plan"},
                {"id": "aiden_gw/AgentPlan/nested"}]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(bridge_module.Path, "home", return_value=Path(tmp)), \
                patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://gateway.test/v1"), \
                patch.dict(bridge_module._AIDEN_MODEL_CACHE, ts=0.0, models=[], ids=set()), \
                patch.dict(bridge_module._AIDEN_RAW_IDS_CACHE, ts=0.0, ttl=0.0, ids=frozenset()):
            catalog = Path(tmp) / ".aiden/codex-app/model-catalog.json"
            catalog.parent.mkdir(parents=True)
            catalog.write_text(json.dumps({"data": rows}))
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({"data": rows}).encode()
            for fallback in (False, True):
                bridge_module._AIDEN_MODEL_CACHE.update(ts=0.0, models=[], ids=set())
                with patch.object(bridge_module.urllib.request, "urlopen", return_value=response,
                                  side_effect=OSError("offline") if fallback else None):
                    models = bridge_module.aiden_gateway_models()
                self.assertEqual([item["id"] for item in models], ["aiu-gpt-6.1-sol"])
                self.assertEqual(bridge_module._AIDEN_MODEL_CACHE["ids"], {"aiu-gpt-6.1-sol"})
            bridge_module._AIDEN_MODEL_CACHE.update(ts=time.time(), models=rows)
            self.assertEqual([m["id"] for m in bridge_module.aiden_gateway_models()], ["aiu-gpt-6.1-sol"])
            with patch.object(bridge_module, "_fetch_aiden_json", return_value={"data": rows}):
                self.assertEqual(bridge_module.aiden_gateway_raw_model_ids(force=True), {"aiu-gpt-6.1-sol"})
                self.assertEqual(bridge_module.aiden_gateway_raw_model_ids(), {"aiu-gpt-6.1-sol"})

    def test_aiu_fallback_priority_and_readiness(self):
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://gateway.test/v1"), \
                patch.object(bridge_module, "aiden_gateway_raw_model_ids", return_value={"gpt-6.1-sol", "aiu-gpt-6.1-sol", "team-gpt-6.1"}), \
                patch.object(bridge_module, "_aiden_model_quota_available_percent", side_effect=lambda url, wire: 1.0 if wire == "gpt-6.1-sol" else None), \
                patch.object(bridge_module, "is_aiden_model_in_cooldown", return_value=False):
            route = bridge_module.resolve_aiden_61_route()
            self.assertEqual(route["model"], "aiden_gw/aiu-gpt-6.1-sol")
            self.assertEqual(route["reason"], "primary_low_quota")
            with patch.object(bridge_module, "is_aiden_model_in_cooldown", side_effect=lambda spec: "gpt-6.1-sol" in spec and "aiu-" not in spec):
                self.assertEqual(bridge_module.resolve_aiden_61_route()["model"], "aiden_gw/aiu-gpt-6.1-sol")
            self.assertEqual(bridge_module.resolve_aiden_61_route(exclude_models=("gpt-6.1-sol", "aiu-gpt-6.1-sol", "team-gpt-6.1"))["fallback_from"], "aiden_gw/team-gpt-6.1")
            with patch.object(bridge_module, "aiden_gateway_raw_model_ids", return_value={"aiu-gpt-6.1-sol"}):
                self.assertTrue(bridge_module.aiden_gateway_runtime_status()["aiden_61_ready"])
                self.assertEqual(bridge_module.resolve_aiden_61_route(exclude_models=("aiu-gpt-6.1-sol",))["fallback_from"], "aiden_gw/aiu-gpt-6.1-sol")
        for spec in ("aiu-gpt-6.1-sol", "aiden_gw/aiu-gpt-6.1-sol", "aiu-gpt-future"):
            self.assertEqual(bridge_module.aiden_channel_for_model(spec), "aiden_codex")

    def test_aiu_health_statistics(self):
        import eval_team_health as health
        self.assertIn("aiu-gpt-6.1-sol", health.TRACKED_MODEL_BUCKETS)
        for spec in ("aiu-gpt-6.1-sol", "aiden_gw/aiu-gpt-6.1-sol"):
            self.assertEqual(health._model_family(spec), "gpt")
            self.assertEqual(health._model_family_bucket(spec), "aiu-gpt-6.1-sol")
        self.assertEqual(health.classify_quota_pool("aiden_gw/aiu-gpt-6.1-sol"), "aiden_abundant")


def _http_404(url):
    err = urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    err.close()
    return err


class Aiden61RoutingTests(unittest.TestCase):
    def setUp(self):
        bridge_module.clear_aiden_model_cooldowns()

    def tearDown(self):
        bridge_module.clear_aiden_model_cooldowns()

    def test_no_aiden_gw_config_returns_official_with_zero_network(self):
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value=None), \
                patch.object(bridge_module, "_loopback_listening") as listen_mock, \
                patch.object(bridge_module, "_fetch_aiden_json") as fetch_mock:
            route = bridge_module.resolve_aiden_61_route()
        self.assertEqual(
            route,
            {
                "model": "gpt-6.2-sol",
                "wire_model": "gpt-6.2-sol",
                "provider": None,
                "tier": "official",
                "fallback_from": None,
                "reason": "no_aiden_gw",
            },
        )
        listen_mock.assert_not_called()
        fetch_mock.assert_not_called()

    def test_gateway_offline_returns_official_without_http(self):
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=False) as listen_mock, \
                patch.object(bridge_module, "_ensure_aiden_gateway_running") as ensure_mock, \
                patch.object(bridge_module, "_fetch_aiden_json") as fetch_mock:
            route = bridge_module.resolve_aiden_61_route(ensure_running=False)
            # Second call within 15s negative cache avoids even probing socket again
            route2 = bridge_module.resolve_aiden_61_route(ensure_running=False)
        self.assertEqual(route["tier"], "official")
        self.assertEqual(route["model"], "gpt-6.2-sol")
        self.assertEqual(route["reason"], "aiden_gw_unavailable")
        self.assertEqual(route2, route)
        listen_mock.assert_called_once()
        ensure_mock.assert_not_called()
        fetch_mock.assert_not_called()

    def test_resolve_aiden_61_route_autostarts_singleflight_and_cools_down_on_failure(self):
        # 1. Offline loopback gateway auto-starts once under concurrent calls and refreshes model discovery
        listening = {"up": False}
        ensure_calls = []

        def fake_ensure(url):
            ensure_calls.append(url)
            time.sleep(0.05)
            listening["up"] = True
            return True

        def fake_fetch(url, timeout=1.5):
            if url.endswith("/models"):
                return {"data": [{"id": "gpt-6.1-sol"}, {"id": "team-gpt-6.1"}]}
            if "/v2/quota" in url:
                return {"data": [{"model": "gpt-6.1-sol", "quota_available_percent": 90.0}]}
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", side_effect=lambda _u, timeout=0.35: listening["up"]), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running", side_effect=fake_ensure), \
                patch.object(bridge_module, "_fetch_aiden_json", side_effect=fake_fetch):
            results = []
            barrier = threading.Barrier(4)

            def call_route():
                barrier.wait()
                results.append(bridge_module.resolve_aiden_61_route())

            threads = [threading.Thread(target=call_route) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=2.0)

        self.assertEqual(len(ensure_calls), 1)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r["model"] == "aiden_gw/gpt-6.1-sol" for r in results))

        # 2. Startup failure triggers 60s cooldown so repeated calls do not launch-storm
        bridge_module.clear_aiden_model_cooldowns()
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=False), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running", return_value=False) as fail_ensure, \
                patch.object(bridge_module, "_fetch_aiden_json") as fetch_mock:
            r1 = bridge_module.resolve_aiden_61_route()
            r2 = bridge_module.resolve_aiden_61_route()
            r3 = bridge_module.resolve_aiden_61_route()
        self.assertEqual(r1["tier"], "official")
        self.assertEqual(r2["tier"], "official")
        self.assertEqual(r3["tier"], "official")
        fail_ensure.assert_called_once()
        fetch_mock.assert_not_called()

    def test_monkeypatched_raw_model_ids_does_not_invoke_real_gateway_autostart(self):
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "aiden_gateway_raw_model_ids", return_value=frozenset()), \
                patch.object(bridge_module.subprocess, "Popen") as popen_mock:
            route = bridge_module.resolve_aiden_61_route()
        self.assertEqual(route["tier"], "official")
        self.assertEqual(route["reason"], "aiden_gw_unavailable")
        popen_mock.assert_not_called()

    def test_aiden_gateway_runtime_status_is_readonly_and_accurate(self):
        # Unconfigured
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value=None), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running") as ensure_mock:
            st = bridge_module.aiden_gateway_runtime_status()
        self.assertEqual(
            st,
            {
                "configured": False,
                "online": False,
                "base_url": "",
                "available_models": [],
                "cooldowns": {},
                "aiden_61_ready": False,
                "last_ensure_error": None,
            },
        )
        ensure_mock.assert_not_called()

        # Offline after a failed ensure attempt -> records last_ensure_error without re-triggering ensure
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=False), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running", return_value=False):
            bridge_module.resolve_aiden_61_route()

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=False), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running") as ensure_mock:
            st_off = bridge_module.aiden_gateway_runtime_status()
        ensure_mock.assert_not_called()
        self.assertTrue(st_off["configured"])
        self.assertFalse(st_off["online"])
        self.assertFalse(st_off["aiden_61_ready"])
        self.assertEqual(st_off["base_url"], "http://127.0.0.1:4100/v1")
        self.assertIsInstance(st_off["last_ensure_error"], str)

        # Online with models + cooldowns
        bridge_module.clear_aiden_model_cooldowns()
        bridge_module.mark_aiden_model_cooldown("aiden_gw/gpt-6.1-sol", reason="429", ttl_secs=120)
        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=True), \
                patch.object(bridge_module, "aiden_gateway_raw_model_ids", return_value=frozenset({"gpt-6.1-sol", "team-gpt-6.1"})), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running") as ensure_mock:
            st_on = bridge_module.aiden_gateway_runtime_status()
            self.assertTrue(st_on["online"])
            self.assertTrue(st_on["aiden_61_ready"])  # fallback team-gpt-6.1 is still ready
            self.assertEqual(st_on["available_models"], ["gpt-6.1-sol", "team-gpt-6.1"])
            self.assertIn("aiden_gw/gpt-6.1-sol", st_on["cooldowns"])

            # Once fallback is also in cooldown, aiden_61_ready becomes False
            bridge_module.mark_aiden_model_cooldown("aiden_gw/team-gpt-6.1", reason="503", ttl_secs=120)
            st_cd = bridge_module.aiden_gateway_runtime_status()
            self.assertTrue(st_cd["online"])
            self.assertFalse(st_cd["aiden_61_ready"])
        ensure_mock.assert_not_called()

    def test_primary_healthy_selects_aiden_primary(self):
        def fake_fetch(url, timeout=1.5):
            if url.endswith("/models"):
                return {"data": [{"id": "gpt-6.1-sol"}, {"id": "team-gpt-6.1"}]}
            if "/v2/quota?model=gpt-6.1-sol" in url:
                return {"data": [{"model": "gpt-6.1-sol", "quota_available_percent": 99.0}]}
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=True), \
                patch.object(bridge_module, "_fetch_aiden_json", side_effect=fake_fetch):
            route = bridge_module.resolve_aiden_61_route()
        self.assertEqual(
            route,
            {
                "model": "aiden_gw/gpt-6.1-sol",
                "wire_model": "gpt-6.1-sol",
                "provider": "aiden_gw",
                "tier": "aiden_primary",
                "fallback_from": None,
                "reason": "aiden_primary_available",
            },
        )

    def test_primary_low_quota_falls_back_to_team_gpt_even_on_404_quota(self):
        def fake_fetch(url, timeout=1.5):
            if url.endswith("/models"):
                return {"data": [{"id": "gpt-6.1-sol"}, {"id": "team-gpt-6.1"}]}
            if "/v2/quota?model=gpt-6.1-sol" in url:
                return {"data": [{"model": "gpt-6.1-sol", "quota_available_percent": 1.5}]}
            if "/v2/quota?model=team-gpt-6.1" in url:
                raise _http_404(url)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=True), \
                patch.object(bridge_module, "_fetch_aiden_json", side_effect=fake_fetch):
            route = bridge_module.resolve_aiden_61_route()
        self.assertEqual(
            route,
            {
                "model": "aiden_gw/team-gpt-6.1",
                "wire_model": "team-gpt-6.1",
                "provider": "aiden_gw",
                "tier": "aiden_fallback",
                "fallback_from": "aiden_gw/gpt-6.1-sol",
                "reason": "primary_low_quota",
            },
        )

    def test_primary_cooldown_or_excluded_falls_back_and_both_falls_back_to_official(self):
        def fake_fetch(url, timeout=1.5):
            if url.endswith("/models"):
                return {"data": [{"id": "gpt-6.1-sol"}, {"id": "team-gpt-6.1"}]}
            if "/v2/quota" in url:
                raise _http_404(url)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_loopback_listening", return_value=True), \
                patch.object(bridge_module, "_fetch_aiden_json", side_effect=fake_fetch):
            bridge_module.mark_aiden_model_cooldown("aiden_gw/gpt-6.1-sol", reason="429", ttl_secs=120)
            route_cd = bridge_module.resolve_aiden_61_route()
            self.assertEqual(route_cd["tier"], "aiden_fallback")
            self.assertEqual(route_cd["model"], "aiden_gw/team-gpt-6.1")
            self.assertEqual(route_cd["reason"], "primary_cooldown")

            bridge_module.clear_aiden_model_cooldowns()
            route_excl = bridge_module.resolve_aiden_61_route(exclude_models=("aiden_gw/gpt-6.1-sol",))
            self.assertEqual(route_excl["tier"], "aiden_fallback")
            self.assertEqual(route_excl["reason"], "primary_excluded")

            bridge_module.mark_aiden_model_cooldown("team-gpt-6.1", reason="busy", ttl_secs=120)
            route_both = bridge_module.resolve_aiden_61_route(exclude_models=("gpt-6.1-sol",))
            self.assertEqual(
                route_both,
                {
                    "model": "gpt-6.2-sol",
                    "wire_model": "gpt-6.2-sol",
                    "provider": None,
                    "tier": "official",
                    "fallback_from": "aiden_gw/team-gpt-6.1",
                    "reason": "aiden_all_unavailable:excluded,cooldown",
                },
            )

            bridge_module.clear_aiden_model_cooldowns()
            route_both_excl = bridge_module.resolve_aiden_61_route(
                exclude_models=("aiden_gw/gpt-6.1-sol", "aiden_gw/team-gpt-6.1"),
            )
            self.assertEqual(route_both_excl["tier"], "official")
            self.assertEqual(route_both_excl["reason"], "aiden_all_unavailable:excluded,excluded")

    def test_cooldown_expiry_and_quota_window_fallback(self):
        with patch.object(bridge_module.time, "time", return_value=1000.0):
            until = bridge_module.mark_aiden_model_cooldown("gpt-6.1-sol", reason="queue", ttl_secs=5.0)
            self.assertEqual(until, 1005.0)
            self.assertTrue(bridge_module.is_aiden_model_in_cooldown("GPT-6.1-SOL"))
        with patch.object(bridge_module.time, "time", return_value=1006.0):
            self.assertFalse(bridge_module.is_aiden_model_in_cooldown("gpt-6.1-sol"))

        with patch.object(
            bridge_module,
            "_fetch_aiden_json",
            return_value={"data": [{"model": "gpt-6.1-sol", "remaining_tokens": 50, "limit_tokens": 1000}]},
        ):
            pct = bridge_module._aiden_model_quota_available_percent("http://127.0.0.1:4100/v1", "gpt-6.1-sol")
            self.assertEqual(pct, 5.0)

        with patch.object(
            bridge_module,
            "_fetch_aiden_json",
            return_value={"data": [{"model": "gpt-6.1-sol"}]},
        ), patch.object(bridge_module, "_extract_aiden_quota_window", return_value={"usedPercent": 98.5}):
            pct_used = bridge_module._aiden_model_quota_available_percent(
                "http://127.0.0.1:4100/v1", "gpt-6.1-sol", force=True
            )
            self.assertEqual(pct_used, 1.5)


class AidenErrorClassificationTests(unittest.TestCase):
    def test_matches_queue_quota_and_gateway_errors(self):
        positives = [
            "Server is busy, request queued",
            "Model overloaded, please retry",
            "Rate limit exceeded (429 Too Many Requests)",
            "rate_limit_reached",
            "HTTP Error 502: Bad Gateway",
            "503 Service Unavailable",
            "504 Gateway Timeout",
            "insufficient_quota for model",
            "Insufficient balance in account",
            "Your credit has been exhausted",
            "Connection refused by upstream",
            "Request timed out",
            "aiden-gateway-unavailable",
            "当前排队人数过多",
            "上游拥堵请稍后",
            "服务繁忙",
            "系统过载",
            "账户余额不足",
            "额度不足，请充值",
            "今日额度已用完",
            "配额超限",
            "触发限流",
            "Aiden 网关不可用",
            "Aiden 网关未配置或不可用",
        ]
        for msg in positives:
            with self.subTest(msg=msg):
                self.assertTrue(bridge_module.is_aiden_queue_or_quota_error(msg))

    def test_rejects_unrelated_syntax_and_logic_errors(self):
        negatives = [
            "",
            None,
            "SyntaxError: invalid syntax at line 42",
            "TypeError: 'NoneType' object is not subscriptable",
            "NameError: name 'foo' is not defined",
            "KeyError: 'thread'",
            "ValueError: invalid literal for int() with base 10: 'abc'",
            "AssertionError: expected 200, got 404",
        ]
        for msg in negatives:
            with self.subTest(msg=msg):
                self.assertFalse(bridge_module.is_aiden_queue_or_quota_error(msg))

    def test_rejects_local_codex_bridge_concurrency_and_startup_errors(self):
        local_errors = [
            "Codex 并发已满，排队等待超过 120 秒",
            "Codex 短查询并发已满，排队等待超过 30 秒",
            "Codex 创建子会话超时",
            "Codex 创建任务超时",
            "Codex 进程已退出，请重新发起",
            "等待 Codex App Server 响应超时",
            "Codex App Server 已退出",
            "这条追问已在看板上停止，没有执行完",
        ]
        for msg in local_errors:
            with self.subTest(msg=msg):
                self.assertFalse(bridge_module.is_aiden_queue_or_quota_error(msg))

    def test_accepts_any_non_local_aiden_unavailability_error(self):
        universal_positives = [
            "unexpected status 403 Forbidden: The requested model is currently unavailable for your account. Please try another model.",
            "Codex 执行失败：unexpected status 401 Unauthorized",
            "HTTP 404 Not Found: model_not_found",
            "HTTP 460 Unknown Status Code: invalid_request_body",
            "500 Internal Server Error",
            "审查命令退出码 1",
            "SSL: CERTIFICATE_VERIFY_FAILED",
            "未知上游网关异常，请求被拒绝",
        ]
        for msg in universal_positives:
            with self.subTest(msg=msg):
                self.assertTrue(bridge_module.is_aiden_unavailable_error(msg))
                self.assertTrue(bridge_module.is_aiden_queue_or_quota_error(msg))

    def test_rejects_user_cancellation_errors(self):
        for msg in ("协同任务已停止", "用户已停止当前任务", "已被用户取消"):
            with self.subTest(msg=msg):
                self.assertFalse(bridge_module.is_aiden_unavailable_error(msg))

    def test_non_transient_403_model_unavailable_skips_retry(self):
        msg = (
            "unexpected status 403 Forbidden: The requested model is currently unavailable "
            "for your account. Please try another model., url: http://127.0.0.1:24336/v1/responses"
        )
        self.assertFalse(bridge_module._is_transient_codex_turn_error(msg, "httpConnectionFailed"))
        self.assertFalse(bridge_module._is_transient_codex_turn_error("401 Unauthorized", "httpConnectionFailed"))
        self.assertTrue(bridge_module._is_transient_codex_turn_error("503 Service Unavailable", "httpConnectionFailed"))


class AppServerBridgeWireModelStrippingTests(unittest.TestCase):
    def _run_bridge_with_model(self, *, task_id=None, model="aiden_gw/gpt-6.1-sol", start_params=None, fork_on_resume=False):
        tmp_dir = tempfile.mkdtemp(prefix="tatai-aiden61-")
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        calls = []
        changes = []
        popen_cmds = []
        bridge = bridge_module.AppServerBridge(
            task_id,
            "请检查代码",
            lambda *a, **k: changes.append(k),
            Path(tmp_dir) / "bridge.log",
            model=model,
            start_params=start_params,
            cwd="/work",
        )

        def request(method, params, timeout=60):
            calls.append((method, params))
            if method == "thread/start":
                return {"thread": {"id": "thread-new-1"}}
            if method == "thread/resume" and fork_on_resume:
                raise bridge_module.BridgeError("thread already has an active writer")
            if method == "thread/fork":
                return {"thread": {"id": "thread-forked-1"}}
            if method == "turn/start":
                bridge.completed = True
                return {"turn": {"id": "turn-1"}}
            return {}

        def board():
            if start_params:
                bridge.thread_ready.wait(5)
                bridge.proceed.set()

        process = MagicMock()
        process.poll.return_value = 0

        def fake_popen(cmd, **kwargs):
            popen_cmds.append(cmd)
            return process

        with patch.object(bridge_module, "resolve_codex_cli", return_value="/bin/codex"), \
                patch.object(bridge_module, "_read_aiden_gw_config", return_value="http://127.0.0.1:4100/v1"), \
                patch.object(bridge_module, "_ensure_aiden_gateway_running", return_value=True), \
                patch.object(bridge_module.subprocess, "Popen", side_effect=fake_popen), \
                patch.object(bridge, "request", side_effect=request), \
                patch.object(bridge, "send"):
            helper = threading.Thread(target=board)
            helper.start()
            bridge.run()
            helper.join(5)
        return bridge, calls, changes, popen_cmds

    def test_start_and_turn_strip_aiden_gw_prefix_and_pass_model_provider(self):
        bridge, calls, changes, popen_cmds = self._run_bridge_with_model(
            task_id=None,
            model="aiden_gw/gpt-6.1-sol",
            start_params={"cwd": "/work", "model": "aiden_gw/gpt-6.1-sol"},
        )
        self.assertIsNone(bridge.start_error)
        self.assertEqual(len(popen_cmds), 1)
        cmd = popen_cmds[0]
        self.assertIn("-c", cmd)
        self.assertIn('model_provider="aiden_gw"', cmd)

        by_method = {m: p for m, p in calls}
        self.assertEqual(by_method["thread/start"]["model"], "gpt-6.1-sol")
        self.assertEqual(by_method["turn/start"]["model"], "gpt-6.1-sol")

    def test_resume_and_fork_strip_aiden_gw_prefix(self):
        _, calls_resume, _, popen_cmds = self._run_bridge_with_model(
            task_id="thread-existing",
            model="aiden_gw/gpt-6.1-sol",
            start_params=None,
            fork_on_resume=False,
        )
        self.assertIn('model_provider="aiden_gw"', popen_cmds[0])
        by_method = {m: p for m, p in calls_resume}
        self.assertEqual(by_method["thread/resume"]["model"], "gpt-6.1-sol")
        self.assertEqual(by_method["turn/start"]["model"], "gpt-6.1-sol")

        _, calls_fork, _, _ = self._run_bridge_with_model(
            task_id="thread-existing",
            model="aiden_gw/gpt-6.1-sol",
            start_params=None,
            fork_on_resume=True,
        )
        fork_params = dict(calls_fork)["thread/fork"]
        self.assertEqual(fork_params["model"], "gpt-6.1-sol")

    def test_explicit_aiden_gw_without_config_raises_and_does_not_spawn_codex(self):
        tmp_dir = tempfile.mkdtemp(prefix="tatai-aiden61-nocfg-")
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        bridge = bridge_module.AppServerBridge(
            None,
            "hello",
            lambda *a, **k: None,
            Path(tmp_dir) / "bridge.log",
            model="aiden_gw/gpt-6.1-sol",
            start_params={"cwd": "/work", "model": "aiden_gw/gpt-6.1-sol"},
        )
        with patch.object(bridge_module, "resolve_codex_cli", return_value="/bin/codex"), \
                patch.object(bridge_module, "_read_aiden_gw_config", return_value=None), \
                patch.object(bridge_module.subprocess, "Popen") as popen_mock:
            bridge.run()
        self.assertTrue(bridge.thread_ready.is_set())
        self.assertIn("Aiden 网关未配置或不可用", bridge.start_error or "")
        popen_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
