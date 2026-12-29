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
model_catalog_json = "catalog.json"
model_supports_reasoning_summaries = true
model_context_window = 128000
model_auto_compact_token_limit = 97000
model_verbosity = "low"
""",
            encoding="utf-8",
        )
        (self.home / "ark-coding-plan.config.toml").write_text(
            """
model_provider = "volcengine-coding-plan"
model = "ark-code-latest"
reasoning_effort = "medium"
model_catalog_json = "profile-models.json"

[model_providers."volcengine-coding-plan"]
base_url = "https://profile.example/v3?key=fake-local-query"
supports_websockets = false
experimental_bearer_token = "fake-local-bearer"
query_params = { version = "2026-01-01", token = "fake-query-param" }
http_headers = { Authorization = "Bearer fake-auth-header", "X-Trace" = "tower" }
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
                    "model": "ark-code-latest", "wire_api": "responses", "reasoning_effort": "medium",
                    "env_key": "ARK_TOKEN", "base_url": "https://profile.example/v3",
                })
                self.assertNotIn("fake-", json.dumps(channels))
                self.assertIsNone(bridge_module.resolve_codex_profile("../outside"))

    def test_agentplan_providers_and_bound_profiles_are_disabled(self):
        with (self.home / "config.toml").open("a") as stream:
            stream.write('\n[model_providers.arkcli-agent-plan]\nname = "Ark Agent Plan"\n'
                         '[model_providers.hidden-plan]\nname = "Ark Agent Plan"\n'
                         '[profiles.alias]\nmodel_provider = "hidden-plan"\n'
                         '[profiles.Agent_Plan]\nmodel_provider = "aiden_gw"\n')
        (self.home / "ark-connector.config.toml").write_text(
            'model_provider = "arkcli-agent-plan"\nmodel = "gpt-6.1-sol"\n')
        (self.home / "local-alias.config.toml").write_text(
            'model_provider = "scoped-hidden"\n[model_providers.scoped-hidden]\nname = "Ark Agent Plan"\n')
        for fallback in (False, True):
            with self.subTest(fallback=fallback), patch.object(bridge_module, "tomllib", None if fallback else bridge_module.tomllib):
                channels = bridge_module.codex_configured_channels()
                self.assertEqual({p["id"] for p in channels["profiles"]}, {"embedded.profile", "ark-coding-plan"})
                self.assertEqual({p["id"] for p in channels["providers"]}, {"aiden_gw", "volcengine-coding-plan"})
                for name in ("ark-connector", "alias", "Agent_Plan", "local-alias"):
                    self.assertIsNone(bridge_module.resolve_codex_profile(name))
                for name in ("arkcli-agent-plan", "hidden-plan", "scoped-hidden"):
                    self.assertIsNone(bridge_module.resolve_codex_provider(name))
                with self.assertRaisesRegex(bridge_module.BridgeError, "Agent Plan"):
                    bridge_module.resolve_codex_launch_channel(codex_profile="ark-connector")
                bridge, _, start, _ = self.run_bridge(codex_profile="ark-connector")
                self.assertIsNotNone(bridge.start_error)
                start.assert_not_called()
                for options in ({"model_provider": "arkcli-agent-plan"}, {"model": "aiden_gw/agentplan/gpt-6.1-sol"}):
                    with self.assertRaises(bridge_module.BridgeError):
                        bridge_module.resolve_codex_launch_channel(**options)
        self.assertTrue(bridge_module.is_agentplan_channel(name=" Ark   Agent_Plan "))
        self.assertTrue(bridge_module.is_agentplan_channel(" ARK_CONNECTOR "))
        self.assertFalse(bridge_module.is_agentplan_channel("volcengine-coding-plan"))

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
            'model_provider = "profile.only"\n[model_providers."profile.only"]\nwire_api = "responses"\n',
            encoding="utf-8",
        )
        self.assertEqual(bridge_module.resolve_codex_provider("profile.only")["source"], "file")
        bridge, requests, start, _ = self.run_bridge("profile.only/custom/model", codex_profile="company")
        self.assertIsNone(bridge.start_error)
        self.assertEqual(requests["turn/start"]["model"], "custom/model")
        self.assertIn('model_provider="profile.only"', start.call_args.args[0])
        self.assertIn('model_providers={"profile.only" = {"wire_api" = "responses", "name" = "profile.only"}}',
                      start.call_args.args[0])
        self.assertFalse(any(arg.startswith("model=") for arg in start.call_args.args[0]))

        bridge, _, start, _ = self.run_bridge("profile.only/custom/model")
        self.assertEqual(bridge.start_error, "未找到 Codex 模型服务商：profile.only")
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

    def test_aiden_launch_injects_missing_stream_defaults(self):
        bridge, _, start, _ = self.run_bridge('aiden_gw/gpt-6.1-sol')
        self.assertIsNone(bridge.start_error)
        command = start.call_args.args[0]
        self.assertIn('model_providers.aiden_gw.stream_idle_timeout_ms=180000', command)
        self.assertIn('model_providers.aiden_gw.stream_max_retries=1', command)
        self.assertEqual([arg for arg in command if arg.startswith('model_provider=')],
                         ['model_provider="aiden_gw"'])

    def test_aiden_launch_preserves_explicit_global_and_profile_stream_settings(self):
        for profile in (False, True):
            with self.subTest(profile=profile):
                config = ('[model_providers.aiden_gw]\n'
                          'base_url = "http://127.0.0.1:24336/v1"\n'
                          'stream_idle_timeout_ms = 42000\nstream_max_retries = 0\n')
                (self.home / 'config.toml').write_text(config, encoding='utf-8')
                options = {}
                if profile:
                    options['codex_profile'] = 'aiden-custom'
                    (self.home / 'aiden-custom.config.toml').write_text(
                        'model_provider = "aiden_gw"\n[model_providers.aiden_gw]\n'
                        'stream_idle_timeout_ms = 77000\nstream_max_retries = 3\n', encoding='utf-8')
                bridge, _, start, _ = self.run_bridge('aiden_gw/gpt-6.1-sol', **options)
                self.assertIsNone(bridge.start_error)
                command = start.call_args.args[0]
                self.assertNotIn('model_providers.aiden_gw.stream_idle_timeout_ms=180000', command)
                self.assertNotIn('model_providers.aiden_gw.stream_max_retries=1', command)
                self.assertEqual((self.home / 'config.toml').read_text(encoding='utf-8'), config)
                if profile:
                    self.assertIn('model_providers.aiden_gw.stream_idle_timeout_ms=77000', command)
                    self.assertIn('model_providers.aiden_gw.stream_max_retries=3', command)

    def test_aiden_stream_defaults_are_independent_and_tolerate_bad_config(self):
        channel = {'codex_profile': None, 'model_provider': 'aiden_gw',
                   'provider_info': None, 'wire_model': 'gpt-6.1-sol', 'is_official': False}
        bridge = bridge_module.AppServerBridge('', 'ping', Mock(), self.home / 'bridge.log')
        for config, expected in (
            ('[model_providers.aiden_gw]\nstream_max_retries = 0\n',
             ['model_providers.aiden_gw.stream_idle_timeout_ms=180000']),
            ('[model_providers.aiden_gw]\nstream_idle_timeout_ms = 42000\n',
             ['model_providers.aiden_gw.stream_max_retries=1']),
            ('not valid toml [', ['model_providers.aiden_gw.stream_idle_timeout_ms=180000',
                                 'model_providers.aiden_gw.stream_max_retries=1']),
        ):
            with self.subTest(config=config):
                (self.home / 'config.toml').write_text(config, encoding='utf-8')
                with patch.object(bridge_module, '_read_aiden_gw_config', return_value='http://127.0.0.1:24336/v1'), \
                     patch.object(bridge_module, '_ensure_aiden_gateway_running', return_value=True), \
                     patch.object(bridge_module, '_apply_aiden_placeholder_env'):
                    command = bridge._launch_command('codex', channel, {'CODEX_HOME': str(self.home)})
                defaults = [arg for arg in command if arg.startswith('model_providers.aiden_gw.stream_')]
                self.assertEqual(defaults, expected)

    def test_launch_with_profile_defaults(self):
        bridge, requests, start, gateway = self.run_bridge(codex_profile="ark-coding-plan")
        self.assertIsNone(bridge.start_error)
        command = start.call_args.args[0]
        prefix = 'model_providers.volcengine-coding-plan'
        for arg in (
            'model_provider="volcengine-coding-plan"', 'model="ark-code-latest"',
            'model_reasoning_effort="medium"', f'model_catalog_json={json.dumps(str(self.home / "profile-models.json"))}',
            f'{prefix}.wire_api="responses"', f'{prefix}.supports_websockets=false',
            f'{prefix}.base_url="https://profile.example/v3"',
            f'{prefix}.env_key="TOWER_CODEX_PROFILE_BEARER_TOKEN"',
            f'{prefix}.query_params={{"version" = "2026-01-01"}}',
        ):
            self.assertLess(command.index(arg), command.index("app-server"))
        self.assertNotIn("-p", command)
        self.assertNotIn("--profile", command)
        self.assertNotIn("fake-", repr(command))
        self.assertIn('"Authorization" = "TOWER_CODEX_PROFILE_HDR_0"', next(
            arg for arg in command if arg.startswith(f"{prefix}.env_http_headers=")
        ))
        child_env = start.call_args.kwargs["env"]
        self.assertEqual(child_env["TOWER_CODEX_PROFILE_BEARER_TOKEN"], "fake-local-bearer")
        self.assertEqual(child_env["TOWER_CODEX_PROFILE_HDR_0"], "Bearer fake-auth-header")
        self.assertNotIn("TOWER_CODEX_PROFILE_BEARER_TOKEN", os.environ)
        self.assertNotIn("model", requests["thread/start"])
        self.assertNotIn("model", requests["turn/start"])
        gateway.assert_not_called()

    def test_embedded_profile_uses_the_global_provider_and_valid_toml_scalars(self):
        bridge, _, start, _ = self.run_bridge(codex_profile="embedded.profile")
        self.assertIsNone(bridge.start_error)
        cmd = start.call_args.args[0]
        self.assertNotIn("-p", cmd)
        self.assertNotIn("--profile", cmd)
        self.assertNotIn("fake-", repr(cmd))
        for arg in (
            'model_provider="volcengine-coding-plan"', 'model="doubao-seed"',
            'model_reasoning_effort="high"', 'model_supports_reasoning_summaries=true',
            'model_context_window=128000', 'model_auto_compact_token_limit=97000',
            'model_verbosity="low"', f'model_catalog_json={json.dumps(str(self.home / "catalog.json"))}',
            'model_providers.volcengine-coding-plan.base_url="https://ark.example/v3"',
            'model_providers.volcengine-coding-plan.wire_api="responses"',
        ):
            self.assertIn(arg, cmd)
        self.assertEqual(start.call_args.kwargs["env"]["TOWER_CODEX_PROFILE_BEARER_TOKEN"], "fake-config-token")

    def test_invalid_profile_toml_fails_closed_without_echoing_its_contents(self):
        (self.home / "ark-coding-plan.config.toml").write_text(
            'model_provider = "volcengine-coding-plan"\nexperimental_bearer_token = ["fake-private"', encoding="utf-8",
        )
        bridge, _, start, _ = self.run_bridge(codex_profile="ark-coding-plan")
        self.assertIn("无法读取或解析 Codex 配置", bridge.start_error)
        self.assertNotIn("fake-private", bridge.start_error)
        start.assert_not_called()

    def test_rpc_error_masks_the_configured_secret_without_a_bearer_prefix(self):
        bridge, _, _, _ = self.run_bridge(codex_profile="ark-coding-plan")
        response = {"id": 1, "error": {"message": "proxy rejected fake-local-bearer"}}
        with (
            patch.object(bridge, "_next_request_id", return_value=1),
            patch.object(bridge, "send"),
            patch.object(bridge, "receive", return_value=response),
            self.assertRaisesRegex(bridge_module.BridgeError, r"^proxy rejected \[已脱敏\]$"),
        ):
            bridge.request("turn/start", {})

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
                self.assertNotIn(b"fake-", body)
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


class AidenCooldownEvidenceTests(unittest.TestCase):
    def setUp(self):
        bridge_module.clear_aiden_model_cooldowns()
        self.addCleanup(bridge_module.clear_aiden_model_cooldowns)

    def mark(self, available_pct, reason, **options):
        row = {'model': 'gpt-6.1-sol'}
        with patch.object(bridge_module.time, 'time', return_value=1000.0), \
             patch.object(bridge_module, '_fetch_aiden_model_quota_row', return_value=('http://fake/v1', row)), \
             patch.object(bridge_module, '_extract_aiden_quota_available_pct', return_value=available_pct), \
             patch.object(bridge_module, '_extract_aiden_quota_reset_at', return_value=29800.0):
            until, source = bridge_module.mark_aiden_model_exhausted('aiden_gw/gpt-6.1-sol', reason=reason, **options)
            info = bridge_module.get_aiden_model_cooldown_info('aiden_gw/gpt-6.1-sol')
        return until, source, info

    def test_unknown_quota_never_long_locks_ordinary_errors(self):
        for reason in ('审查命令退出码 1', 'unknown process failure', 'HTTP 503 Service Unavailable',
                       'HTTP 429 queued', 'request queued on gateway', 'connection refused', ''):
            with self.subTest(reason=reason):
                until, source, _ = self.mark(None, reason)
                self.assertEqual(source, 'transient_ttl')
                self.assertEqual(until, 1060.0)
        until, source, _ = self.mark(None, 'HTTP 429 queued', fallback_ttl_secs=20)
        self.assertEqual((until, source), (1020.0, 'transient_ttl'))

    def test_unknown_quota_with_explicit_exhaustion_uses_reset(self):
        for is_timeout in (False, True):
            with self.subTest(is_timeout=is_timeout):
                until, source, info = self.mark(None, 'daily quota exhausted', is_timeout=is_timeout)
                self.assertEqual((until, source), (29800.0, 'quota_reset'))
                self.assertEqual(info['reason'], 'daily quota exhausted')

    def test_live_exhaustion_explains_bare_exit_code(self):
        until, source, info = self.mark(0.0, '审查命令退出码 1')
        self.assertEqual((until, source), (29800.0, 'quota_reset'))
        self.assertIn('配额已耗尽', info['reason'])
        self.assertIn('剩余 0%', info['reason'])
        self.assertIn('审查命令退出码 1', info['reason'])

    def test_healthy_quota_overrides_error_quota_words(self):
        until, source, _ = self.mark(80.0, 'daily quota exhausted')
        self.assertEqual((until, source), (1060.0, 'transient_ttl'))

    def test_unknown_or_healthy_quota_timeouts_are_not_cooled_down(self):
        for pct in (None, 80.0):
            for reason, options in (('upstream timeout', {}), ('审查命令退出码 1', {'is_timeout': True})):
                with self.subTest(pct=pct, reason=reason):
                    until, source, info = self.mark(pct, reason, **options)
                    self.assertEqual((until, source, info), (0.0, 'skipped_transient', None))

    def test_live_exhaustion_still_locks_after_timeout(self):
        until, source, info = self.mark(0.0, 'upstream timeout', is_timeout=True)
        self.assertEqual((until, source), (29800.0, 'quota_reset'))
        self.assertIn('配额已耗尽', info['reason'])


class AidenTimeoutClassificationTests(unittest.TestCase):
    def test_timeout_signals_and_quota_precedence(self):
        for error in (bridge_module.BridgeTimeoutError('bridge disconnected'), TimeoutError('read failed'),
                      'Aiden response timed out after 240s', '响应超过 240 秒，超时'):
            with self.subTest(error=error):
                self.assertTrue(bridge_module.is_aiden_timeout_error(error))
        for error in ('HTTP 503 unavailable', 'daily quota exhausted; timeout after 240s',
                      bridge_module.BridgeTimeoutError('daily quota exhausted'), '', None):
            with self.subTest(error=error):
                self.assertFalse(bridge_module.is_aiden_timeout_error(error))
