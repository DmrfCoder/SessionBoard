"""Cover Codex channel discovery and bridge routing with temporary config files."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import app_server_bridge as bridge_module


class CodexChannelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, {"CODEX_HOME": temp.name, "ARK_TOKEN": "fake-env-value"})
        env.start()
        self.addCleanup(env.stop)
        (self.home / "config.toml").write_text(
            """
[model_providers.volcengine-coding-plan]
base_url = "https://fake-user:fake-password@ark.example/v3?token=fake-query#fake-fragment"
wire_api = "responses"
env_key = "ARK_TOKEN"
experimental_bearer_token = "fake-config-token"

[model_providers.aiden_gw]
base_url = "http://127.0.0.1:24336/v1"
env_key = "AIDEN_CODEX_APP_PLACEHOLDER"

[profiles."embedded.profile"]
model_provider = "volcengine-coding-plan"
model = "doubao-seed"
model_reasoning_effort = "high"
""",
            encoding="utf-8",
        )
        (self.home / "ark-coding-plan.config.toml").write_text(
            """
model_provider = "volcengine-coding-plan"
model = "ark-code-latest"

[model_providers."volcengine-coding-plan"]
base_url = "https://profile.example/v3?key=fake-local-query"
""",
            encoding="utf-8",
        )

    def test_discovery_reads_only_safe_metadata(self):
        for use_fallback in (False, True):
            with self.subTest(use_fallback=use_fallback), patch.object(
                bridge_module, "tomllib", None if use_fallback else bridge_module.tomllib,
            ):
                channels = bridge_module.codex_configured_channels()
                provider = bridge_module.resolve_codex_provider("volcengine-coding-plan")
                self.assertEqual(provider, {
                    "id": "volcengine-coding-plan", "source": "config", "wire_api": "responses",
                    "env_key": "ARK_TOKEN", "base_url": "https://ark.example/v3",
                })
                embedded = bridge_module.resolve_codex_profile("embedded.profile")
                self.assertEqual((embedded["source"], embedded["model"], embedded["reasoning_effort"]),
                                 ("config", "doubao-seed", "high"))
                profile = bridge_module.resolve_codex_profile("ark-coding-plan")
                self.assertEqual(profile, {
                    "id": "ark-coding-plan", "source": "file", "model_provider": "volcengine-coding-plan",
                    "model": "ark-code-latest", "wire_api": "responses",
                    "env_key": "ARK_TOKEN", "base_url": "https://profile.example/v3",
                })
                self.assertNotIn("fake-", json.dumps(channels))
                self.assertIsNone(bridge_module.resolve_codex_profile("../outside"))

    def test_parse_provider_prefix_without_splitting_model_namespace(self):
        cases = [
            ("aiden_gw/gemini-4-neon", ("aiden_gw", "gemini-4-neon")),
            ("aiden_gw/agentplan/ark-code-latest", ("aiden_gw", "agentplan/ark-code-latest")),
            ("agentplan/ark-code-latest", (None, "agentplan/ark-code-latest")),
            ("volcengine-coding-plan/doubao-seed", ("volcengine-coding-plan", "doubao-seed")),
        ]
        for spec, expected in cases:
            with self.subTest(spec=spec):
                self.assertEqual(bridge_module.parse_model_spec(spec), expected)
        self.assertEqual(bridge_module.parse_model_spec("custom/model", known_providers={"custom"}),
                         ("custom", "model"))

    def test_profile_local_provider_stays_in_profile(self):
        (self.home / "company.config.toml").write_text(
            'model_provider = "profile-only"\n[model_providers.profile-only]\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        self.assertEqual(bridge_module.resolve_codex_provider("profile-only")["source"], "file")
        bridge, requests, start, _ = self.run_bridge("profile-only/custom/model", codex_profile="company")
        self.assertIsNone(bridge.start_error)
        self.assertEqual(requests["turn/start"]["model"], "custom/model")
        self.assertNotIn('model_provider="profile-only"', start.call_args.args[0])

        bridge, _, start, _ = self.run_bridge("profile-only/custom/model")
        self.assertEqual(bridge.start_error, "未找到 Codex 模型服务商：profile-only")
        start.assert_not_called()

    def run_bridge(self, model="", **options):
        bridge = bridge_module.AppServerBridge(
            "", "ping", Mock(), self.home / "bridge.log", start_params={"cwd": "/work"},
            model=model, **options,
        )
        bridge.proceed.set()
        requests = {}

        def request(method, params, **_kwargs):
            requests[method] = params
            if method == "thread/start":
                return {"thread": {"id": "test-thread"}}
            if method == "turn/start":
                bridge.completed = True
                return {"turn": {"id": "test-turn"}}
            return {}

        with (
            patch.object(bridge_module, "resolve_codex_cli", return_value="codex"),
            patch.object(bridge_module, "_ensure_aiden_gateway_running", return_value=True) as gateway,
            patch.object(bridge, "_start_process") as start,
            patch.object(bridge, "request", side_effect=request),
            patch.object(bridge, "send"),
        ):
            bridge.run()
        return bridge, requests, start, gateway

    def test_launch_with_profile_defaults(self):
        bridge, requests, start, gateway = self.run_bridge(codex_profile="ark-coding-plan")
        self.assertIsNone(bridge.start_error)
        command = start.call_args.args[0]
        self.assertEqual(command[command.index("-p") + 1], "ark-coding-plan")
        self.assertLess(command.index("-p"), command.index("app-server"))
        self.assertFalse(any(arg.startswith("model_provider=") for arg in command))
        self.assertNotIn("model", requests["thread/start"])
        self.assertNotIn("model", requests["turn/start"])
        gateway.assert_not_called()

    def test_launch_rejects_missing_profile_or_provider(self):
        for options, message in [
            ({"codex_profile": "missing"}, "未找到 Codex 配置档案：missing"),
            ({"model_provider": "missing"}, "未找到 Codex 模型服务商：missing"),
            ({"codex_profile": "bad/name"}, "Codex 配置档案名称无效"),
        ]:
            with self.subTest(options=options):
                bridge, _, start, _ = self.run_bridge(**options)
                self.assertEqual(bridge.start_error, message)
                start.assert_not_called()

    def test_legacy_and_explicit_model_routing(self):
        for model, provider, wire_model in [
            ("aiden_gw/gemini-4-neon", "aiden_gw", "gemini-4-neon"),
            ("gemini-4-neon", "aiden_gw", "gemini-4-neon"),
            ("gpt-6.1-sol", None, "gpt-6.1-sol"),
            ("volcengine-coding-plan/doubao-seed", "volcengine-coding-plan", "doubao-seed"),
        ]:
            with self.subTest(model=model):
                bridge, requests, start, gateway = self.run_bridge(model)
                self.assertIsNone(bridge.start_error)
                command = start.call_args.args[0]
                overrides = [arg for arg in command if arg.startswith("model_provider=")]
                self.assertEqual(overrides, [f'model_provider="{provider}"'] if provider else [])
                self.assertEqual(requests["thread/start"]["model"], wire_model)
                self.assertEqual(requests["turn/start"]["model"], wire_model)
                self.assertEqual(gateway.called, provider == "aiden_gw")

    def test_model_endpoint_preserves_models_and_adds_channels(self):
        from tests import test_board_http

        http_test = test_board_http.BoardHTTPTest()
        self.addCleanup(http_test.doCleanups)
        http_test.setUp()
        models = http_test.board.available_models()
        for discovery_fails in (False, True):
            with self.subTest(discovery_fails=discovery_fails), patch.object(
                bridge_module, "codex_configured_channels",
                wraps=bridge_module.codex_configured_channels,
                side_effect=RuntimeError("scan failed") if discovery_fails else None,
            ):
                status, body = http_test.call("/api/models")
                self.assertEqual(status, 200)
                response = json.loads(body)
                self.assertEqual(response["models"], models)
                if discovery_fails:
                    self.assertEqual(response["codex_channels"], {"profiles": [], "providers": []})
                else:
                    self.assertIn("ark-coding-plan", {p["id"] for p in response["codex_channels"]["profiles"]})

    def test_followup_passes_channel_options_to_bridge_and_checkpoint(self):
        from tatai.hosts.codex import turns
        from tests import test_board_http

        http_test = test_board_http.BoardHTTPTest()
        self.addCleanup(http_test.doCleanups)
        http_test.setUp()
        board, sid = http_test.board, test_board_http.SID
        options = {"model_provider": "volcengine-coding-plan", "codex_profile": "ark-coding-plan"}
        with (
            patch.object(turns, "AppServerBridge") as constructor,
            patch.object(turns, "_find_codex_rollout", return_value=None),
            patch.object(turns.cli_continuations, "get", return_value=None),
            patch.object(turns.cli_restart_resume, "record_inflight_cli_turn") as record,
            patch.object(turns.followup_outbox, "sync_from_followup"),
        ):
            turns.launch_codex_followup(
                board, sid, clean_prompt="ping", cwd=None, effort=None, image_paths=[],
                model="", prompt="ping", read_only=False, request_id="test-channel", stage=None,
                **options,
            )
        for key, value in options.items():
            self.assertEqual(constructor.call_args.kwargs[key], value)
            self.assertEqual(record.call_args.args[2][key], value)
            self.assertEqual(board.followups[sid][key], value)
