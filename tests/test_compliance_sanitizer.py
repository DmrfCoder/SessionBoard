"""Deterministic privacy boundary tests; no live gateway or user data access."""
import json
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import compliance_sanitizer as cs
import app_server_bridge

DOC = 'https://demo.feishu.cn/wiki/FakeSensitiveToken12345'
REPO = 'https://code.byted.org/demo/private-repo'
ERROR = f'HTTP 409 Conflict 隐私合规 l4_lark_doc {DOC} {REPO}'


class ComplianceSanitizerTests(unittest.TestCase):
    def result(self, **kwargs):
        return dict(verdict='removable', trigger_summary=f'误混入 {DOC}',
                    excluded_refs=[DOC, REPO, 'private-file.txt'], excluded_labels=[f'群聊 {DOC}'],
                    clean_resume_summary=f'已完成非敏感分析，排除 {REPO} private-file.txt',
                    user_question='', **kwargs)

    def test_precise_error_classification(self):
        for text in ('409 Conflict 隐私合规', 'HTTP 409 sensitive policy', 'l4_repo',
                     'privacy_compliance', 'privacy compliance', '请切换到一方模型',
                     '需要使用方舟部署的一方模型', '409 Conflict'):
            with self.subTest(text=text):
                self.assertTrue(cs.is_privacy_compliance_error(text))
        for text in ('HTTP 400 Bad Request', '404 Not Found', '500 Internal Server Error',
                     'HTTP 400 privacy compliance', '400 隐私合规', '本地业务状态 409 Conflict',
                     'local business 409 conflict',
                     'HTTP 409 order conflict', '本地版本 409', '仓库链接检查完成', 'privacy setting'):
            with self.subTest(text=text):
                self.assertFalse(cs.is_privacy_compliance_error(text))
        self.assertTrue(cs.is_privacy_compliance_error('sensitive policy', http_status=409))
        self.assertFalse(cs.is_privacy_compliance_error('隐私合规', http_status=500))

    def test_links_refs_and_bare_tokens_are_redacted_longest_first(self):
        text = f'{ERROR} FakeSensitiveToken12345 private-file.txt private-file.txt/secret'
        safe = cs.redact_compliance_refs(text, excluded_refs=['private-file.txt', 'private-file.txt/secret'])
        for ref in (DOC, REPO, 'FakeSensitiveToken12345', 'private-file.txt', '/secret'):
            self.assertNotIn(ref, safe)
        self.assertIn('409', safe)
        self.assertIn('隐私合规', safe)
        for host in ('feishu.cn', 'larkoffice.com', 'larksuite.com'):
            for kind in ('wiki', 'docx', 'docs', 'sheets', 'base', 'drive', 'file', 'minutes', 'slides'):
                self.assertNotIn(host, cs.redact_compliance_refs(f'https://a.{host}/{kind}/FakeToken123456'))
        for url in ('https://github.com/a/b', 'https://gitlab.example/a/b', 'git@code.byted.org:a/b.git'):
            self.assertNotIn(url, cs.redact_compliance_refs(url))
        normal = f'HTTP 404 file not found {DOC} {REPO}'
        self.assertEqual(cs.redact_compliance_error(normal), normal)

    def test_bridge_boundary_matches_sanitizer_and_keeps_normal_errors(self):
        for safe in (app_server_bridge.redact_codex_error(ERROR + ' FakeSensitiveToken12345'),
                     cs.redact_compliance_error(ERROR)):
            self.assertNotIn(DOC, safe)
            self.assertNotIn(REPO, safe)
            self.assertNotIn('FakeSensitiveToken12345', safe)
            self.assertIn('409', safe)
        normal = 'HTTP 409 order conflict https://demo.feishu.cn/wiki/short'
        self.assertEqual(app_server_bridge.redact_codex_error(normal), normal)
        bridge = object.__new__(app_server_bridge.AppServerBridge)
        bridge.codex_profile = ''
        self.assertNotIn(DOC, bridge._safe_error(ERROR))
        ordinary = 'turn failed: misalignment_policy_violation'
        self.assertEqual(bridge._safe_error(ordinary), ordinary)
        self.assertEqual(app_server_bridge._redact_compliance_error_links(ordinary), ordinary)

    def test_document_redaction_has_no_placeholder_bracket_residue(self):
        text = f'HTTP 409 隐私合规 {DOC}'
        expected = 'HTTP 409 隐私合规 [敏感文档链接已脱敏]'
        self.assertEqual(cs.redact_compliance_refs(text), expected)
        self.assertEqual(cs.redact_compliance_refs(text, excluded_refs=[DOC]), expected)
        self.assertEqual(app_server_bridge._redact_compliance_error_links(text), expected)
        self.assertEqual(app_server_bridge.redact_codex_error(text), expected)
        for redactor in (cs.redact_compliance_refs, app_server_bridge._redact_compliance_error_links):
            safe = redactor(text + ' FakeSensitiveToken12345')
            self.assertEqual(safe, expected + ' [已剔除敏感引用]')
            self.assertNotIn(']]', safe)

    def test_empty_or_single_current_turn_falls_back_to_last_twelve_messages(self):
        transcript = {'messages': [{'role': 'tool', 'content': f'message-{i}'} for i in range(20)]}
        transcript['messages'][10]['content'] = DOC
        for baseline in (19, 20, 25):
            with (self.subTest(baseline=baseline),
                  patch.object(cs, 'read_raw_host_transcript', return_value=transcript)):
                evidence = cs.collect_tainted_turn_evidence(None, 'w', baseline, ERROR, '任务')
            self.assertEqual(len(evidence['messages']), 12)
            self.assertIn('message-8', evidence['messages'][0])
            self.assertIn('message-19', evidence['messages'][-1])
            self.assertIn(DOC, '\n'.join(evidence['messages']))
            self.assertLessEqual(len(json.dumps(evidence, ensure_ascii=False)), 12000)
        with patch.object(cs, 'read_raw_host_transcript', return_value=transcript):
            evidence = cs.collect_tainted_turn_evidence(None, 'w', 18, ERROR, '任务')
        self.assertEqual(len(evidence['messages']), 2)
        self.assertNotIn(DOC, '\n'.join(evidence['messages']))

    def test_target_uses_first_party_medium_and_no_profile(self):
        role = {'id': 'deepseek', 'model': cs.DEFAULT_COMPLIANCE_MODEL, 'effort': 'max'}
        for cfg in ({}, {'roles': [role]}):
            target = cs.resolve_compliance_sanitizer_target(cfg)
            self.assertEqual(target, dict(host='codex', harness='cli', model=cs.DEFAULT_COMPLIANCE_MODEL,
                                         model_provider='aiden_gw', codex_profile='', effort='medium'))
        for channel in ('ark-deepseek-v4', {'model_provider': 'volcengine-coding-plan'},
                        {'codex_profile': 'ark-coding-plan'}):
            self.assertTrue(cs.is_first_party_compliance_channel(channel))
        self.assertFalse(cs.is_first_party_compliance_channel({'wire_model': 'gemini-4-neon'}))

    def test_evidence_is_bounded_latest_twelve_and_fallback_safe(self):
        transcript = {'messages': [{'role': 'assistant', 'content': f'{i} ' + 'x' * 1500,
                                    'tool_steps': [{'name': 'read_file', 'output': 'snippet'}]}
                                   for i in range(30)]}
        with patch.object(cs, 'read_raw_host_transcript', return_value=transcript):
            evidence = cs.collect_tainted_turn_evidence(None, 'w', 18, ERROR, '任务')
        self.assertLessEqual(len(evidence['messages']), 12)
        self.assertLessEqual(len(json.dumps(evidence, ensure_ascii=False)), 12000)
        self.assertIn('29 ', evidence['messages'][-1])
        self.assertIn('tool_steps', evidence['messages'][-1])
        with patch.object(cs, 'read_raw_host_transcript', side_effect=OSError('不可读')):
            evidence = cs.collect_tainted_turn_evidence(None, 'w', 0, ERROR, '任务')
        self.assertEqual(evidence['messages'], [])
        self.assertEqual(evidence['raw_error'], ERROR)
        with patch.object(cs, 'read_raw_host_transcript', return_value={}):
            evidence = cs.collect_tainted_turn_evidence(None, 'w', 0, '\x00' * 10000, '\x00' * 10000)
        self.assertLessEqual(len(json.dumps(evidence, ensure_ascii=False)), 12000)

    def diagnose(self):
        return cs.diagnose_and_sanitize_compliance_block(SimpleNamespace(), {}, cwd='', worker_sid='w',
            baseline_count=0, raw_error=ERROR, instruction_text='完成非敏感任务', role_name='骨干')

    def test_diagnosis_validates_route_and_sanitizes_every_handoff_field(self):
        with (patch.object(cs.final_gate, '_validate_company_review_target') as validate,
              patch.object(cs, 'read_raw_host_transcript', return_value={}),
              patch.object(cs.final_gate, 'run_readonly_structured_call', return_value=self.result()) as call):
            output = self.diagnose()
        validate.assert_called_once()
        self.assertTrue(output['ok'])
        for key in ('trigger_summary', 'clean_resume_summary', 'user_question', 'excluded_labels', 'handoff_prefix'):
            self.assertNotIn('FakeSensitiveToken12345', str(output[key]))
            self.assertNotIn(REPO, str(output[key]))
            self.assertNotIn('private-file.txt', str(output[key]))
        self.assertIn('严禁再次访问', output['handoff_prefix'])
        self.assertIn(DOC, call.call_args.args[2])  # Raw evidence only goes to first-party diagnosis.
        self.assertEqual(call.call_args.kwargs['timeout'], 45.0)
        self.assertIs(call.call_args.kwargs['output_schema'], cs.COMPLIANCE_SANITIZE_SCHEMA)
        self.assertEqual(call.call_args.args[0]['effort'], 'medium')

    def test_legacy_decisions_are_ignored_and_original_model_decides(self):
        for verdict in ('required', 'uncertain'):
            result = self.result()
            result.update(verdict=verdict, user_question=f'是否替换 {DOC}？')
            with (patch.object(cs.final_gate, '_validate_company_review_target'),
                  patch.object(cs, 'read_raw_host_transcript', return_value={}),
                  patch.object(cs.final_gate, 'run_readonly_structured_call', return_value=result)):
                output = self.diagnose()
            self.assertEqual(output['verdict'], 'sanitized')
            self.assertEqual(output['user_question'], '')
            for instruction in ('不强依赖', '闭环完成任务', '强依赖', '禁止猜测编造',
                                '补充脱敏信息', '@deepseek', '上报主控'):
                self.assertIn(instruction, output['handoff_prefix'])

    def test_missing_extra_and_wrong_types_normalize_safely(self):
        variants = [{}, dict(self.result(), unexpected=True),
                    dict(self.result(), excluded_labels='bad', trigger_summary=3),
                    dict(self.result(), excluded_refs=[3, None, DOC])]
        for result in variants:
            with (self.subTest(result=result), patch.object(cs.final_gate, '_validate_company_review_target'),
                  patch.object(cs, 'read_raw_host_transcript', return_value={}),
                  patch.object(cs.final_gate, 'run_readonly_structured_call', return_value=result)):
                output = self.diagnose()
            self.assertEqual((output['ok'], output['verdict']), (True, 'sanitized'))
            self.assertFalse(output['fallback_used'])
            self.assertIn(DOC, output['excluded_refs'])
            self.assertNotIn(DOC, output['handoff_prefix'])

    def test_invalid_output_timeout_and_process_error_use_deterministic_fallback(self):
        for result in (None, 'invalid', []):
            with (patch.object(cs.final_gate, '_validate_company_review_target'),
                  patch.object(cs, 'read_raw_host_transcript', return_value={}),
                  patch.object(cs.final_gate, 'run_readonly_structured_call', return_value=result)):
                output = self.diagnose()
            self.assertEqual((output['ok'], output['verdict'], output['fallback_used']), (True, 'sanitized', True))
        for error in (TimeoutError(ERROR), RuntimeError(ERROR), ValueError(ERROR)):
            with (patch.object(cs.final_gate, '_validate_company_review_target'),
                  patch.object(cs, 'read_raw_host_transcript', return_value={}),
                  patch.object(cs.final_gate, 'run_readonly_structured_call', side_effect=error)):
                output = self.diagnose()
            self.assertTrue(output['ok'])
            self.assertTrue(output['fallback_used'])
            self.assertNotIn(DOC, output['sanitizer_warning'])
            self.assertIn('409', output['trigger_summary'])
            self.assertNotIn('返回格式无效', str(output))

    def test_illegal_first_party_target_still_fails_closed(self):
        for target in (dict(cs.resolve_compliance_sanitizer_target({}), model='aiden_gw/gemini-4'),
                       dict(cs.resolve_compliance_sanitizer_target({}), model_provider='thirdparty')):
            with (patch.object(cs, 'resolve_compliance_sanitizer_target', return_value=target),
                  patch.object(cs.final_gate, 'run_readonly_structured_call') as call):
                output = self.diagnose()
            self.assertFalse(output['ok'])
            self.assertIn('409', output['trigger_summary'])
            self.assertNotIn(DOC, output['trigger_summary'])
            call.assert_not_called()
        with (patch.object(cs.final_gate, '_validate_company_review_target', side_effect=RuntimeError(ERROR)),
              patch.object(cs.final_gate, 'run_readonly_structured_call') as call):
            self.assertFalse(self.diagnose()['ok'])
        call.assert_not_called()

    def test_gateway_bare_entities_and_labels_are_extracted_and_redacted(self):
        error = ('HTTP 409 隐私合规 matched labels: [l4_codebase, l4_repo, l4_lark_doc, l4_other]; '
                 'matched entities: [repo=growth_client/PrivateRepo, doc=FakeBareToken, independent_ref] '
                 'growth_client/PrivateRepo FakeBareToken independent_ref')
        details = cs.extract_compliance_error_details(error)
        self.assertEqual(details['excluded_labels'], ['L4 代码库', 'L4 飞书文档', 'L4 受限资产'])
        # Actual gateway lists have no trailing evidence, which is supplied separately below.
        error = error.split('] growth_client')[0] + ']'
        details = cs.extract_compliance_error_details(error)
        self.assertEqual(details['extracted_refs'], ['growth_client/PrivateRepo', 'FakeBareToken', 'independent_ref'])
        for redactor in (cs.redact_compliance_error, app_server_bridge._redact_compliance_error_links):
            safe = redactor(error + ' growth_client/PrivateRepo FakeBareToken independent_ref')
            for ref in details['extracted_refs']:
                self.assertNotIn(ref, safe)
            self.assertNotIn(']]', safe)
            self.assertEqual(redactor('HTTP 400 misalignment_policy_violation ' + error[9:]),
                             'HTTP 400 misalignment_policy_violation ' + error[9:])
        structured = '409 隐私合规 "matched entities": ["repo=growth/secret", "bare-token"]'
        self.assertEqual(cs.extract_compliance_error_details(structured)['extracted_refs'], ['growth/secret', 'bare-token'])

    def test_prompt_lists_exact_four_fields_and_entity_union(self):
        error = ERROR + ' matched entities: [repo=growth/secret]'
        with (patch.object(cs.final_gate, '_validate_company_review_target'),
              patch.object(cs, 'read_raw_host_transcript', return_value={}),
              patch.object(cs.final_gate, 'run_readonly_structured_call', return_value={
                  'excluded_refs': ['extra-ref'], 'clean_resume_summary': '已核实状态'}) as call):
            output = cs.diagnose_and_sanitize_compliance_block(None, {}, cwd='', worker_sid='w',
                baseline_count=0, raw_error=error, instruction_text='任务')
        keys = {'trigger_summary', 'excluded_refs', 'excluded_labels', 'clean_resume_summary'}
        self.assertEqual(set(cs.COMPLIANCE_SANITIZE_SCHEMA['properties']), keys)
        for key in keys:
            self.assertIn('"' + key + '"', call.call_args.args[2])
        self.assertIn('growth/secret', output['excluded_refs'])
        self.assertIn('extra-ref', output['excluded_refs'])

    def test_action_only_exposes_latest_tool_name(self):
        evidence = {'messages': [json.dumps({'tool_steps': [{'name': 'read_file', 'input': DOC}]}),
                                 {'content': [{'type': 'tool_use', 'name': 'exec_command',
                                               'input': {'cmd': '/private/path ' + DOC}}]}]}
        self.assertEqual(cs.summarize_tainted_action(evidence), '调用工具 exec_command')
        self.assertNotIn(DOC, cs.summarize_tainted_action({'messages': [DOC]}))
        self.assertNotIn('/private', cs.summarize_tainted_action({'messages': [{'name': '/private/token'}]}))

    def test_codex_output_accepts_code_fences_and_surrounding_text(self):
        import tempfile
        for raw in ('```json\n{"clean_resume_summary":"完成"}\n```',
                    '简短说明\n{"clean_resume_summary":"完成"}\n结束'):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / 'output.json'
                output.write_text(raw)
                with (patch.object(cs.final_gate, '_company_review_config', return_value=None),
                      patch.object(cs.final_gate, '_gate_command', return_value=(['fake'], '', output)),
                      patch.object(cs.final_gate, '_run_process', return_value='')):
                    result = cs.final_gate.run_readonly_structured_call(
                        {'host': 'codex'}, '', '任务', output_schema=cs.COMPLIANCE_SANITIZE_SCHEMA)
                self.assertEqual(result, {'clean_resume_summary': '完成'})

    def test_parenthesized_gateway_entities_stop_at_closing_parenthesis(self):
        for closing in (')', '）'):
            for ref in (REPO, 'growth_client/PrivateRepo', 'FakeBareToken'):
                error = ('unexpected status 409 Conflict: 隐私合规。原因：This conversation involves '
                         'high-security-level assets (matched labels: l4_codebase; '
                         f'matched entities: l4_codebase={ref}{closing}. To protect data security, '
                         f'the conversation will be switched to an internal model. 别处引用 {ref}')
                details = cs.extract_compliance_error_details(error)
                self.assertIn(ref, details['extracted_refs'])
                self.assertFalse(any('To protect' in v for v in details['extracted_refs']))
                for redactor in (cs.redact_compliance_refs, app_server_bridge._redact_compliance_error_links):
                    safe = redactor(error)
                    self.assertNotIn(ref, safe)
                    self.assertIn('To protect data security', safe)
                    self.assertIn('因涉及 L4 隐私合规已脱敏移除', safe)
                    self.assertNotIn(']]', safe)

    def test_compact_error_removes_model_catalog_and_loopback_noise(self):
        models = '、'.join(['ark-deepseek-v4.1-flash-1214', 'dycoder'] * 13)
        for host in ('127.0.0.1', 'localhost'):
            error = (f' unexpected status 409 Conflict: 当前模型因隐私合规要求不可用，'
                     f'请手动切换到以下一方模型（方舟部署）后继续执行：{models}。'
                     f'原因：涉及受限资产 (matched labels: l4_codebase; matched entities: l4_codebase={REPO}). '
                     f'To protect data security, switched to an internal model., url: http://{host}:24336/v1')
            summary = cs.summarize_compliance_error(error)
            self.assertLessEqual(len(summary), 140)
            self.assertIn('原因：涉及受限资产', summary)
            self.assertIn('已脱敏移除', summary)
            for raw in (REPO, 'dycoder', 'ark-deepseek', host, 'url:', '\n'):
                self.assertNotIn(raw, summary)
        summary = cs.summarize_compliance_error('409 隐私合规 FakeBareToken', excluded_refs=['FakeBareToken'])
        self.assertIn('409 隐私合规', summary)
        self.assertNotIn('FakeBareToken', summary)

    def test_first_party_deepseek_variants_are_accepted_but_other_routes_rejected(self):
        for model in ('ark-deepseek-v4.1-flash-1214', 'aiden_gw/ark-deepseek-v4.1-flash-1017'):
            target = dict(cs.resolve_compliance_sanitizer_target({}), model=model)
            channel = {'model_provider': 'aiden_gw', 'wire_model': model.split('/')[-1]}
            with (patch.object(cs, 'resolve_compliance_sanitizer_target', return_value=target),
                  patch.object(cs.final_gate, '_validate_company_review_target', return_value=channel),
                  patch.object(cs, 'read_raw_host_transcript', return_value={}),
                  patch.object(cs.final_gate, 'run_readonly_structured_call', return_value={}) as call):
                self.assertTrue(self.diagnose()['ok'])
            call.assert_called_once()
        for channel in ({'model_provider': 'thirdparty', 'wire_model': 'ark-deepseek-v4'},
                        {'model_provider': 'aiden_gw', 'wire_model': 'gemini-4'}):
            with (patch.object(cs.final_gate, '_validate_company_review_target', return_value=channel),
                  patch.object(cs.final_gate, 'run_readonly_structured_call') as call):
                self.assertFalse(self.diagnose()['ok'])
            call.assert_not_called()

    def test_ephemeral_readonly_cli_is_reused(self):
        import tempfile
        target = cs.resolve_compliance_sanitizer_target({})
        channel = dict(codex_profile='', model_provider='aiden_gw', wire_model='ark-deepseek-v4.1-flash-1214', profile_info=None)
        with (tempfile.TemporaryDirectory() as temp,
              patch.object(cs.final_gate, '_codex_gate_channel', return_value=channel),
              patch.object(cs.final_gate, '_supported_codex_features', return_value=None),
              patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/mock/codex'),
              patch.object(app_server_bridge, '_read_aiden_gw_config', return_value='fake'),
              patch.object(app_server_bridge, '_ensure_aiden_gateway_running', return_value=True)):
            command, _, _ = cs.final_gate._gate_command(target, '', Path(temp), 'diagnose', output_schema=cs.COMPLIANCE_SANITIZE_SCHEMA)
        self.assertIn('--ephemeral', command)
        self.assertIn('read-only', command)
        self.assertIn('model_reasoning_effort="medium"', command)


if __name__ == '__main__':
    unittest.main()
