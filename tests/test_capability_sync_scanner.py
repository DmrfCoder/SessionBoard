import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tatai import paths
from tatai.core.capability_sync import models, scanner


class CapabilitySyncTests(unittest.TestCase):
    def test_skill_description_formats_and_safe_body_fallback(self):
        cases = (
            ('---\ndescription: Review patches. Use when asked to inspect a diff.\n---\n', 'Review patches.'),
            ('---\ndescription: "Compare branches."\n---\n', 'Compare branches.'),
            ("---\ndescription: 'Review a team''s patches.'\n---\n", "Review a team's patches."),
            ('---\ndescription: |-\n  Inspect project logs.\n  Find failures.\n---\n', 'Inspect project logs.'),
            ('---\ndescription: >-\n  Inspect project\n  logs.\n---\n', 'Inspect project logs.'),
            ('---\ndescription: Review\n  code safely.\n---\n', 'Review code safely.'),
            ('# My Skill\n\n**Compare** [branches](https://example.test).\n\nAnother paragraph.', 'Compare branches.'),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                asset = self.skill('codex', 'display-demo', text)
                meta = scanner.describe_capability('skill', asset)
                self.assertEqual(meta['summary'], expected)
                self.assertTrue(meta['description'].startswith(expected))
        asset = self.skill('codex', 'bounded', '# Name\n\n' + 'Detail ' * 1600)
        meta = scanner.describe_capability('skill', asset)
        self.assertLessEqual(len(meta['description']), 1200)
        self.assertLessEqual(len(meta['summary']), 200)
        marker = asset / 'SKILL.md'
        marker.unlink()
        marker.symlink_to(self.write(self.root / 'external.md', 'External content.'))
        self.assertEqual(scanner.describe_capability('skill', asset)['description'], '')

    def test_skill_explicit_summary_and_title(self):
        asset = self.skill('codex', 'display-demo', '---\ntitle: "Patch Review"\n'
                           'summary: >-\n  Review patches.\n  Highlight risky changes.\n'
                           'description: Inspect a diff and report findings.\n---\n')
        self.assertEqual(scanner.describe_capability('skill', asset), {
            'title': 'Patch Review', 'summary': 'Review patches. Highlight risky changes.',
            'description': 'Inspect a diff and report findings.',
        })

    def test_summary_skips_metadata_and_removes_routing_prefix(self):
        for prefix in ('强制工作流 — 非可选指导。', 'Mandatory workflow. ',
                       '[Official]（团队维护）', 'Note. '):
            with self.subTest(prefix=prefix):
                description = prefix + 'Use this skill when the user wants to review patches. Include findings.'
                asset = self.skill('codex', 'summary-demo', f'---\ndescription: "{description}"\n---\n')
                self.assertEqual(scanner.describe_capability('skill', asset), {
                    'summary': 'Review patches.', 'description': description,
                })

    def test_summary_preserves_long_english_sentence_and_bounds_wide_text(self):
        sentence = ('Use browser tools to inspect application requests, diagnose page rendering errors, '
                    'and measure performance before and after a change.')
        asset = self.skill('codex', 'english-description', f'---\ndescription: {sentence}\n---\n')
        self.assertEqual(scanner.describe_capability('skill', asset)['summary'], sentence)
        exact = 'A' * 198 + '宽'
        self.assertEqual(scanner._description_limit(exact, 200), exact)
        asset = self.skill('codex', 'wide-description', '# Title\n\n' + '宽' * 700)
        meta = scanner.describe_capability('skill', asset)
        self.assertEqual(meta['summary'], '宽' * 99 + '…')
        self.assertEqual(meta['description'], '宽' * 599 + '…')

    def test_plugin_and_cli_descriptions_use_native_manifests_and_fallbacks(self):
        manifest = self.write(self.root / 'sample/.claude-plugin/plugin.json',
                              '{"displayName":"Sample Plugin","description":"Inspect application logs."}')
        self.assertEqual(scanner.describe_capability('plugin', manifest.parent.parent), {
            'title': 'Sample Plugin', 'summary': 'Inspect application logs.',
            'description': 'Inspect application logs.',
        })
        recipe = self.write(self.root / 'custom.json', '{"description":"Inspect deployment logs."}')
        self.assertEqual(scanner.describe_capability('cli', recipe)['summary'], 'Inspect deployment logs.')
        self.write(recipe, '{"manager":"brew"}')
        self.assertIn('Homebrew', scanner.describe_capability('cli', recipe)['description'])
        self.assertIn('版本', scanner.describe_capability('cli', None, name='git')['description'])

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data_dir = self.root / 'data'
        self.state_root = models.capability_sync_root(self.data_dir)
        self.repos = self.state_root / 'repos'

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return path

    def skill(self, host, name, content='# Test skill\n'):
        return self.write(self.home / models.HOST_SKILL_DIRS[host] / name / 'SKILL.md', content).parent

    def resolve(self, path, **kwargs):
        return scanner.resolve_asset_scope(
            path.name, path, repos_root=self.repos, baseline=kwargs.pop('baseline', {}), **kwargs,
        )

    def test_default_root_and_config_follow_data_dir_at_call_time(self):
        with patch.object(paths, 'DATA_DIR', self.data_dir):
            self.assertEqual(models.capability_sync_root(), self.state_root)
            config = models.load_config()
            self.assertFalse(config['enabled'])
            self.assertTrue(config['auto_sync'])
            self.assertTrue(config['cli_auto_align'])
            self.assertTrue(config['global_rules_enabled'])
            self.assertEqual(config['poll_interval_sec'], 120)
            self.assertEqual(config['debounce_sec'], 20)
            self.assertEqual(models.HOST_SKILL_ROOTS, ('agents', 'codex', 'claude', 'antigravity', 'trae', 'cursor'))
            self.assertEqual(models.HOST_SKILL_DIRS['antigravity'], '.gemini/config/skills')
            self.assertEqual(models.STATUS_BRANCH_PREFIX, 'tower-status/')
            self.assertEqual(config['repos'], {
                scope: {'enabled': False, 'url': '', 'branch': 'main', 'sync_mode': 'bidirectional'}
                for scope in models.SCOPES
            })
            self.assertEqual(set(config['host_reload_matrix']), {'codex', 'claude', 'antigravity', 'trae'})
            self.assertEqual(config['host_reload_matrix']['codex']['skill']['boundary'], 'unknown')
            self.assertFalse(self.state_root.exists())
            models.save_config({
                'enabled': True, 'repos': {'personal': {'branch': 'sync'}},
                'host_reload_matrix': {'codex': {'skill': {'evidence': 'measured'}}},
            })
            loaded = models.load_config()
            self.assertTrue(loaded['enabled'])
            self.assertEqual(loaded['repos']['personal'], {**config['repos']['personal'], 'branch': 'sync'})
            self.assertEqual(loaded['repos']['company'], config['repos']['company'])
            self.assertEqual(loaded['host_reload_matrix']['codex']['skill']['evidence'], 'measured')

    def test_all_state_objects_round_trip_with_private_atomic_replacement(self):
        for label in ('baseline', 'quarantine', 'conflicts', 'pending_publish', 'managed_links', 'state'):
            with self.subTest(label=label):
                load = getattr(models, f'load_{label}')
                save = getattr(models, f'save_{label}')
                filename = self.state_root / f"{label.replace('_', '-')}.json"
                self.assertEqual(load(self.data_dir), {})
                save({'value': '中文'}, self.data_dir)
                with filename.open() as previous:
                    save({'value': 'next'}, self.data_dir)
                    self.assertEqual(json.load(previous), {'value': '中文'})
                self.assertEqual(load(self.data_dir), {'value': 'next'})
                self.assertEqual(stat.S_IMODE(filename.stat().st_mode), 0o600)

    def test_failed_replace_preserves_previous_json_and_cleans_temporary_file(self):
        models.save_baseline({'before': True}, self.data_dir)
        with patch.object(models.os, 'replace', side_effect=OSError('write failed')):
            with self.assertRaises(OSError):
                models.save_baseline({'after': True}, self.data_dir)
        self.assertEqual(models.load_baseline(self.data_dir), {'before': True})
        self.assertEqual([item.name for item in self.state_root.iterdir()], ['baseline.json'])

    def test_symlink_state_targets_and_state_root_are_rejected(self):
        external_file = self.write(self.root / 'outside.json', '{"outside": true}')
        self.state_root.mkdir(parents=True)
        target = self.state_root / 'config.json'
        target.symlink_to(external_file)
        with self.assertRaises(OSError):
            models.load_config(self.data_dir)
        with self.assertRaises(ValueError):
            models.save_config({}, self.data_dir)
        self.assertTrue(target.is_symlink())
        self.assertEqual(external_file.read_text(), '{"outside": true}')
        target.unlink()
        target.symlink_to(self.root / 'missing.json')
        with self.assertRaises(OSError):
            models.load_config(self.data_dir)
        target.unlink()
        self.state_root.rmdir()
        self.state_root.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            models.save_state({}, self.data_dir)
        self.assertFalse((self.root / 'state.json').exists())

    def test_corrupt_state_does_not_look_like_an_empty_baseline(self):
        target = self.write(self.state_root / 'baseline.json', '{')
        with self.assertRaises(json.JSONDecodeError):
            models.load_baseline(self.data_dir)
        target.write_text('[]')
        with self.assertRaises(ValueError):
            models.load_baseline(self.data_dir)

    def test_concurrent_device_identity_creation_has_one_persisted_result(self):
        with ThreadPoolExecutor(max_workers=8) as workers:
            identities = set(workers.map(models.ensure_device_identity, [self.data_dir] * 16))
        self.assertEqual(len(identities), 1)
        device_id = identities.pop()
        self.assertRegex(device_id, r'^[0-9a-f]{32}$')
        self.assertEqual(models.ensure_device_identity(self.data_dir), device_id)
        target = self.state_root / 'device_id'
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        target.unlink()
        external_file = self.write(self.root / 'outside-device', device_id)
        target.symlink_to(external_file)
        with self.assertRaises(OSError):
            models.ensure_device_identity(self.data_dir)

    def test_tree_hash_ignores_runtime_files_and_root_path(self):
        first = self.skill('codex', 'demo')
        second = self.skill('claude', 'demo')
        self.write(first / 'references' / 'guide.md', 'Guide')
        self.write(second / 'references' / 'guide.md', 'Guide')
        for ignored in (
            '.git/config', '__pycache__/file', 'node_modules/pkg/index', '.DS_Store', 'code.pyc',
        ):
            self.write(first / ignored, 'extra')
        first_hash, file_map = scanner.normalize_tree_hash(first)
        self.assertEqual(scanner.normalize_tree_hash(second), (first_hash, file_map))
        self.assertEqual(set(file_map), {'SKILL.md', 'references/guide.md'})
        self.assertEqual(file_map['references/guide.md'], hashlib.sha256(b'Guide').hexdigest())
        self.write(second / 'references' / 'guide.md', 'Updated guide')
        self.assertNotEqual(scanner.normalize_tree_hash(second)[0], first_hash)

    def test_tree_hash_detects_executable_bits_and_internal_link_targets(self):
        root = self.skill('codex', 'demo')
        helper = self.write(root / 'helper.sh', '#!/bin/sh\n')
        self.write(root / 'other.sh', '#!/bin/sh\n')
        link = root / 'alias'
        link.symlink_to('helper.sh')
        initial = scanner.normalize_tree_hash(root)
        helper.chmod(0o755)
        updated = scanner.normalize_tree_hash(root)
        self.assertNotEqual(initial[0], updated[0])
        self.assertEqual(initial[1], updated[1])
        link.unlink()
        link.symlink_to('other.sh')
        self.assertNotEqual(scanner.normalize_tree_hash(root)[0], updated[0])
        self.assertTrue(scanner.run_safety_gate(root, scope='personal')['ok'])

    def test_tree_and_gate_reject_escaping_or_invalid_links(self):
        root = self.skill('codex', 'demo')
        self.write(root.parent / 'outside', 'outside')
        link = root / 'alias'
        for target, reason in (
            ('../outside', 'escaping_symlink'),
            (root / 'SKILL.md', 'escaping_symlink'),
            ('missing', 'invalid_symlink'),
            ('.', 'invalid_symlink'),
        ):
            with self.subTest(target=target):
                link.symlink_to(target)
                with self.assertRaisesRegex(ValueError, reason):
                    scanner.normalize_tree_hash(root)
                gate = scanner.run_safety_gate(root, scope='company')
                self.assertFalse(gate['ok'])
                self.assertIn({'path': 'alias', 'reason': reason}, gate['blocked'])
                link.unlink()
        alias = root.parent / 'linked-skill'
        alias.symlink_to(root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'escaping_symlink'):
            scanner.normalize_tree_hash(alias)

    def test_inventory_reports_physical_copies_and_symlinks_separately(self):
        one = self.skill('agents', 'demo')
        two = self.skill('codex', 'demo')
        shared = self.skill('agents', 'shared')
        for name, target in (('demo', one), ('shared', shared)):
            link = self.home / '.claude' / 'skills' / name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target, target_is_directory=True)
        self.skill('trae', 'demo', 'different version')
        self.skill('cursor', 'cursor-only')
        antigravity = self.write(self.home / '.gemini/config/skills/demo/SKILL.md', '# Test skill\n').parent
        inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertEqual({row['host'] for row in inventory['skills']}, set(models.HOST_SKILL_ROOTS))
        self.assertEqual(len(inventory['duplicate_groups']), 1)
        duplicate = inventory['duplicate_groups'][0]
        self.assertEqual((duplicate['name'], duplicate['physical_count'], duplicate['identical']), ('demo', 4, False))
        self.assertIn(str(antigravity), {row['path'] for row in duplicate['entries']})
        link = next(row for row in duplicate['entries'] if row['host'] == 'claude')
        self.assertTrue(link['is_symlink'])
        self.assertEqual(link['physical_path'], str(one))
        self.assertEqual(link['tree_hash'], scanner.normalize_tree_hash(two)[0])
        self.write(self.home / '.trae/skills/demo/SKILL.md', '# Test skill\n')
        rescan = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertTrue(rescan['duplicate_groups'][0]['identical'])
        with patch.object(scanner, '_plugin_paths', side_effect=AssertionError('unexpected plugin scan')), \
                patch.object(scanner.shutil, 'which', side_effect=AssertionError('unexpected CLI scan')):
            self.assertEqual(scanner.scan_duplicate_skills(self.home, data_dir=self.data_dir),
                             rescan['duplicate_groups'])

    def test_inventory_suggests_upstream_assets_plugins_rules_and_clis(self):
        self.skill('agents', 'inf-demo')
        self.skill('agents', 'lark-example')
        self.skill('codex', 'company-demo', 'Publish with bits-cli.')
        self.skill('codex', 'intranet-demo', 'Publish at https://code.byted.org.')
        self.skill('claude', 'plain-demo')
        self.write(self.home / '.gemini/config/plugins/sample/plugin.json', '{}')
        self.write(self.home / '.claude/CLAUDE.md', '# Rule')
        binary = self.write(self.home / 'bin' / 'bits-cli', '#!/bin/sh\n')
        binary.chmod(0o755)
        with patch.dict(os.environ, {'PATH': str(binary.parent)}):
            inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertEqual({row['name'] for row in inventory['plugins']}, {'sample'})
        self.assertEqual([row['name'] for row in inventory['rules']], ['CLAUDE.md'])
        self.assertEqual([row['name'] for row in inventory['clis']], ['bits-cli'])
        self.assertEqual({
            entry['name'] for entry in inventory['suggestions']['upstream_cli']
        }, {'inf-demo', 'lark-example'})
        self.assertEqual({
            entry['name'] for entry in inventory['suggestions']['company']
        }, {'bits-cli', 'company-demo', 'intranet-demo'})
        self.assertIn('plain-demo', {entry['name'] for entry in inventory['suggestions']['personal']})

    def test_inventory_only_scans_syncable_native_plugins(self):
        for relative in (
            '.codex/plugins/local/codex-native/.codex-plugin/plugin.json',
            '.claude/plugins/local/claude-native/.claude-plugin/plugin.json',
            '.gemini/config/plugins/agy-native/plugin.json',
            '.codex/plugins/local/no-manifest/README.md',
            '.claude/plugins/local/wrong-manifest/plugin.json',
            '.codex/plugins/local/session-board/.codex-plugin/plugin.json',
            '.claude/plugins/local/session-board-claude/.claude-plugin/plugin.json',
            '.gemini/config/plugins/session-board-antigravity/plugin.json',
            '.gemini/config/plugins/tower-antigravity/plugin.json',
            '.trae/extensions/trae-extension/plugin.json',
            '.cursor/extensions/cursor-extension/plugin.json',
            '.antigravity/extensions/agy-extension/plugin.json',
            '.codex/plugins/cache/market/cached/.codex-plugin/plugin.json',
            '.claude/plugins/cache/market/cached/.claude-plugin/plugin.json',
        ):
            self.write(self.home / relative, '{}')
        with patch.object(scanner, '_children', wraps=scanner._children) as children:
            inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertEqual({(row['host'], row['name']) for row in inventory['plugins']}, {
            ('codex', 'codex-native'), ('claude', 'claude-native'), ('antigravity', 'agy-native'),
        })
        self.assertFalse(any(
            {'extensions', 'cache'} & set(call.args[0].relative_to(self.home).parts)
            for call in children.call_args_list
        ))

    def test_binary_contents_skip_text_checks_but_keep_filename_checks(self):
        skill = self.skill('codex', 'demo')
        plugin = self.write(self.home / '.gemini/config/plugins/sample/plugin.json', '{}').parent
        content = b'\x00\xff\npassword=fixture-secret\nbytedcli\n/Users/example/bin\n'
        for root in (skill, plugin):
            (root / 'data.bin').write_bytes(content)
            self.assertTrue(scanner.run_safety_gate(root, scope='personal')['ok'])
            self.assertEqual(scanner.run_safety_gate(root, scope='personal')['warnings'], [])
            (root / '.env').write_bytes(content)
            self.assertEqual(scanner.run_safety_gate(root, scope='personal')['blocked'], [
                {'path': '.env', 'reason': 'credential_file'},
            ])
        with patch.object(scanner, 'run_safety_gate', side_effect=AssertionError('unexpected full gate')):
            inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertTrue({'demo', 'sample'} <= {
            row['name'] for row in inventory['suggestions']['personal']
        })

    def test_utf16_content_keeps_text_checks_and_preview_short_circuits(self):
        skill = self.skill('codex', 'demo')
        document = skill / 'SKILL.md'
        document.write_bytes('Use bytedcli.\npassword=fixture-secret\n'.encode('utf-16'))
        self.assertEqual(scanner.run_safety_gate(skill, scope='personal')['blocked'], [
            {'path': 'SKILL.md', 'reason': 'credential_content'},
            {'path': 'SKILL.md', 'reason': 'company_reference'},
        ])
        self.write(skill / 'z-not-needed', 'Text')
        with patch.object(scanner, '_open_regular', wraps=scanner._open_regular) as open_regular:
            self.assertTrue(scanner._has_company_reference(skill))
        self.assertEqual([call.args[0] for call in open_regular.call_args_list], [document])

    def test_inventory_rules_only_accept_files_and_aliases_to_files(self):
        cursor = self.home / '.cursor'
        self.write(cursor / 'rules/local.mdc', 'Directory-based rules')
        rule = self.write(self.home / '.claude/CLAUDE.md', '# Rule')
        gemini = self.home / '.gemini/GEMINI.md'
        gemini.parent.mkdir()
        gemini.symlink_to(rule)
        (cursor / '.cursorrules').symlink_to(cursor / 'rules', target_is_directory=True)
        inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertEqual({row['path'] for row in inventory['rules']}, {str(rule), str(gemini)})
        self.assertTrue(next(row['is_symlink'] for row in inventory['rules'] if row['path'] == str(gemini)))

    def test_duplicate_scan_hashes_only_distinct_copies_in_duplicate_groups(self):
        original = self.skill('agents', 'duplicate')
        second = self.skill('codex', 'duplicate')
        single = self.skill('agents', 'single')
        for name, source in (('duplicate', original), ('single', single)):
            alias = self.home / '.claude/skills' / name
            alias.parent.mkdir(parents=True, exist_ok=True)
            alias.symlink_to(source)
        with patch.object(scanner, 'normalize_tree_hash', wraps=scanner.normalize_tree_hash) as digest:
            fast = scanner.scan_duplicate_skills(self.home, data_dir=self.data_dir, include_hashes=False)
            digest.assert_not_called()
            full = scanner.scan_duplicate_skills(self.home, data_dir=self.data_dir)
            self.assertEqual([call.args[0] for call in digest.call_args_list], [original, second])
        self.assertEqual([(row['name'], row['physical_count']) for row in fast],
                         [(row['name'], row['physical_count']) for row in full])
        self.assertEqual([row['identical'] for row in fast], [None])
        self.assertEqual([row['identical'] for row in full], [True])

    def test_inventory_reuses_skill_hash_across_host_aliases(self):
        original = self.skill('agents', 'shared')
        for host in ('codex', 'claude'):
            alias = self.home / models.HOST_SKILL_DIRS[host] / 'shared'
            alias.parent.mkdir(parents=True)
            alias.symlink_to(original)
        with patch.object(scanner, 'normalize_tree_hash', wraps=scanner.normalize_tree_hash) as digest:
            inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        digest.assert_called_once_with(original)
        self.assertEqual(len(inventory['skills']), 3)
        self.assertEqual(len({row['tree_hash'] for row in inventory['skills']}), 1)

    def test_inventory_recognizes_managed_links_to_a_canonical_checkout(self):
        canonical = self.write(self.repos / 'company/skills/synced/SKILL.md', '# Managed').parent
        link = self.home / '.agents/skills/synced'
        link.parent.mkdir(parents=True)
        link.symlink_to(canonical, target_is_directory=True)
        inventory = scanner.scan_local_inventory(self.home, data_dir=self.data_dir)
        self.assertEqual(inventory['skills'][0]['scope'], 'company')
        self.assertEqual(inventory['suggestions']['company'][0]['name'], 'synced')
        self.assertEqual(self.resolve(link), ('company', 'canonical_repo'))

    def test_scope_comes_from_baseline_canonical_or_trusted_input(self):
        source = self.skill('codex', 'demo')
        self.assertEqual(self.resolve(source, baseline={'skills/demo': {'scope': 'company'}}), ('company', 'baseline'))
        self.assertEqual(
            self.resolve(source, baseline={'personal': {'assets': {'skills/demo': 'digest'}}}),
            ('personal', 'baseline'),
        )
        canonical = self.write(self.repos / 'personal/skills/demo/SKILL.md', '# Demo').parent
        self.assertEqual(self.resolve(canonical), ('personal', 'canonical_repo'))
        self.assertEqual(
            self.resolve(canonical, baseline={'skills/demo': {'scope': 'company'}}), (None, 'unattributed'),
        )
        self.assertEqual(self.resolve(source, explicit_scope='personal'), ('personal', 'explicit_scope'))
        self.assertEqual(
            self.resolve(source, explicit_scope='personal', baseline={'skills/demo': {'scope': 'company'}}),
            ('company', 'baseline'),
        )

    def test_scope_accepts_only_an_explicit_frontmatter_declaration(self):
        source = self.skill('codex', 'demo', '\ufeff---\ntower_sync_scope: "company" # Scope\n---\nText')
        self.assertEqual(self.resolve(source), ('company', 'frontmatter'))
        for content in (
            '# Body\ntower_sync_scope: personal',
            '---\ndescription: |\n  tower_sync_scope: personal\n---\n',
            '---\ntower_sync_scope: personal',
            '---\ntower_sync_scope: unknown\n---\n',
            '---\ntower_sync_scope: personal\n"tower_sync_scope": company\n---\n',
            '---\ndescription: Work with bytedcli\n---\n',
        ):
            with self.subTest(content=content):
                self.write(source / 'SKILL.md', content)
                self.assertEqual(self.resolve(source), (None, 'unattributed'))
        marker = source / 'SKILL.md'
        marker.unlink()
        outside = self.write(self.home / 'other.md', '---\ntower_sync_scope: personal\n---\n')
        marker.symlink_to(outside)
        self.assertEqual(self.resolve(source), (None, 'unattributed'))

    def test_scope_does_not_infer_from_companions_names_or_checkout_aliases(self):
        unknown = self.skill('agents', 'inf-something')
        self.assertEqual(self.resolve(unknown, explicit_scope='default'), (None, 'unattributed'))
        self.assertEqual(
            self.resolve(unknown, baseline={'company': {unknown.name: 'one'}, 'personal': {unknown.name: 'two'}}),
            (None, 'unattributed'),
        )
        other = self.write(self.root / 'other/skills/inf-something/SKILL.md', '# Unowned').parent
        self.repos.mkdir(parents=True)
        (self.repos / 'company').symlink_to(other.parent.parent, target_is_directory=True)
        self.assertEqual(self.resolve(self.repos / 'company/skills/inf-something'), (None, 'unattributed'))

    def test_security_gate_blocks_secrets_for_both_scopes_without_leaking_the_values(self):
        root = self.skill('codex', 'demo')
        fixtures = {
            '.env.local': 'PUBLIC_FLAG=1',
            'material.pem': 'content',
            'private.txt': '-----BEGIN OPENSSH PRIVATE KEY-----\nfixture\n',
            'headers.txt': 'Cookie: sid=synthetic-id\nAuthorization: Bearer synthetic-token\n',
            'recipes.json': '{"password": "fixture-password", "accessToken": "fixture-accesstoken"}',
            'setup.sh': 'export SERVICE_TOKEN=fixture-service-token',
            'uri.txt': 'https://username:fixture-password@public.example.org/',
            'bare.txt': 'ghp_' + 'a' * 24,
        }
        for filename, content in fixtures.items():
            self.write(root / filename, content)
        for scope in models.SCOPES:
            gate = scanner.run_safety_gate(root, scope=scope)
            self.assertFalse(gate['ok'])
            self.assertEqual({item['path'] for item in gate['blocked']}, fixtures.keys())
            self.assertNotIn('fixture-password', repr(gate))
            self.assertNotIn('synthetic-token', repr(gate))

    def test_waiver_matches_exact_bytes_and_never_clears_hard_findings(self):
        root = self.skill('codex', 'demo')
        file = self.write(root / 'example.js', 'const token = "fixture-password";\n')
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        waived = {'example.js': digest}
        gate = scanner.run_safety_gate(root, scope='company')
        self.assertEqual(gate['waivable_files'], waived)
        self.assertFalse(gate['has_non_waivable'])
        gate = scanner.run_safety_gate(root, scope='company', waived_hashes=waived)
        self.assertTrue(gate['ok'])
        self.assertIn({'path': 'example.js', 'reason': 'credential_heuristic_waived'}, gate['warnings'])
        self.write(file, file.read_text() + ' ')
        self.assertFalse(scanner.run_safety_gate(root, scope='company', waived_hashes=waived)['ok'])
        file.unlink()
        fixtures = {
            'pem.txt': '-----BEGIN OPENSSH PRIVATE KEY-----',
            'uri.txt': 'https://user:fixture-password@public.example.org/',
            'github.txt': 'ghp_' + 'A' * 24,
            'provider.txt': 'sk-' + 'A' * 24,
            'jwt.txt': 'eyJ' + 'A' * 16 + '.' + 'A' * 16 + '.' + 'A' * 16,
            '.env': 'token="fixture-password"',
            'internal.md': 'token: "fixture-password"\nbytedcli',
        }
        for name, value in fixtures.items():
            self.write(root / name, value)
        (root / 'outside').symlink_to('../outside')
        hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in fixtures}
        gate = scanner.run_safety_gate(root, scope='personal', waived_hashes=hashes)
        self.assertEqual({item['path'] for item in gate['blocked']}, {*fixtures, 'outside'})
        self.assertEqual(gate['waivable_files'], {})
        self.assertTrue(gate['has_non_waivable'])

    def test_waiver_loader_checks_scope_layout_hash_and_symlinks(self):
        root = self.root / 'waivers'
        record = {'kind': 'heuristic_credential_waiver', 'scope': 'company',
                  'asset': 'skills/demo', 'files': {'test.js': 'a' * 64}}
        path = self.write(root / 'skills--demo.json', json.dumps(record))
        self.assertEqual(scanner.load_waived_hashes(root, scope='company'),
                         {'skills/demo/test.js': 'a' * 64})
        self.assertEqual(scanner.load_waived_hashes(root, scope='company', asset='skills/demo'),
                         record['files'])
        self.assertEqual(scanner.load_waived_hashes(root, scope='personal'), {})
        for updates in ({'asset': 'skills/../demo'}, {'files': {'../test.js': 'a' * 64}},
                        {'files': {'/test.js': 'a' * 64}}, {'files': {'test.js': 'A' * 64}}):
            self.write(path, json.dumps({**record, **updates}))
            self.assertEqual(scanner.load_waived_hashes(root, scope='company'), {})
        path.unlink()
        path.symlink_to(self.write(self.root / 'outside.json', json.dumps(record)))
        self.assertEqual(scanner.load_waived_hashes(root, scope='company'), {})

    def test_gate_distinguishes_private_keys_from_public_pem_documents(self):
        root = self.skill('codex', 'demo')
        for label in ('CERTIFICATE', 'PUBLIC KEY', 'CERTIFICATE REQUEST', 'PRIVATE KEY', 'RSA PRIVATE KEY',
                      'EC PRIVATE KEY', 'OPENSSH PRIVATE KEY', 'ENCRYPTED PRIVATE KEY', 'PGP PRIVATE KEY BLOCK'):
            with self.subTest(label=label):
                self.write(root / 'SKILL.md', f'-----BEGIN {label}-----\n')
                self.assertEqual(scanner.run_safety_gate(root, scope='personal')['ok'], 'PRIVATE KEY' not in label)

    def test_gate_allows_code_placeholders_and_non_authentication_tokens(self):
        root = self.skill('codex', 'demo')
        fixtures = {
            'sample.js': (
                "const token = typeof raw.token;\n"
                "const token = await fetchToken();\n"
                "const token = args.token;\n"
                "const headers = { Authorization: 'Bearer ' + token };\n"
            ),
            'sample.py': (
                "resolved_authorization = authorization or _first_env(...)\n"
                "{'app_secret': feishu['appSecret']}\n"
                "token = r.json()['tenant_access_token']\n"
                'token = f"Bearer {token}"\n'
                'DEFAULT_APK_CACHE_SPREADSHEET_TOKEN = "NxKd123456789"\n'
                'page_token = "abc123456789"\n'
            ),
            'sample.md': (
                "Product Token: aweme_lite\nPage Token: cursor-value\n"
                "Spreadsheet Token: table-resource-id\nDesign Token: palette-id\n"
                '"token": "example_token"\n'
                "token: 'sample_token'\ntoken: 'x'\n"
                "token: string\nAuthorization: Bearer <token>\nAuthorization: Bearer ${TOKEN}\n"
                "Cookie: sid=${SID}\ntoken: 通过本地服务获取\ntoken: 'changed'\n"
                "headers = {'Authorization': f'Bearer {token}'}\n"
            ),
            'default.sh': '[ -n "${SESSION_ID:-}" ]\n',
        }
        for filename, content in fixtures.items():
            self.write(root / filename, content)
        self.assertTrue(scanner.run_safety_gate(root, scope='personal')['ok'])

    def test_gate_still_blocks_credentials_in_source_headers_and_resource_assignments(self):
        root = self.skill('codex', 'demo')
        jwt = 'eyJ' + 'a' * 12 + '.' + 'b' * 16 + '.' + 'c' * 16
        fixtures = {
            'source.py': 'token = "real-secret-value" + suffix',
            'prefixed.py': 'token = f"real-secret-value"',
            'export.sh': 'export API_TOKEN=real-secret-value',
            'auth.txt': 'Authorization: Bearer real-bearer-secret',
            'cookies.txt.example': 'Cookie: first=; session_id=real-cookie-val',
            'settings.ini': 'password=secret.value',
            'access.md': 'Access Token: real-access-secret',
            'service.md': 'Service Token: fixture-service-token',
            'session.md': 'Session Token: synthetic-session-token',
            'resource-with-secret.md': 'Product Token: ghp_' + 'a' * 24,
            'commented.conf': 'password=real-secret-value # 中文备注',
            'set-cookie.txt': 'Set-Cookie: session="real-cookie-val"; SameSite=Lax',
            'resource.txt': 'page_token = "ghp_' + 'a' * 24 + '"',
            'known.txt': 'sk-' + 'a' * 24,
            'signed.md': jwt,
            'url.md': 'https://user:sample-password@public.example.org/',
        }
        for filename, content in fixtures.items():
            self.write(root / filename, content)
        for scope in models.SCOPES:
            gate = scanner.run_safety_gate(root, scope=scope)
            self.assertEqual({item['path'] for item in gate['blocked']}, fixtures.keys())
            self.assertEqual({item['reason'] for item in gate['blocked']}, {'credential_content'})
            for content in fixtures.values():
                self.assertNotIn(content, repr(gate))

    def test_personal_gate_blocks_company_dependencies_and_internal_domains(self):
        root = self.skill('codex', 'demo')
        for marker in (
            'https://code.byted.org.', 'git.bytedance.net', 'bytedcli', 'inf-cli', 'bits-cli',
            'dora-cloud-device', 'slardar-app-cli', 'uggt', 'GrowthGT', 'Push_Android_L3',
        ):
            with self.subTest(marker=marker):
                self.write(root / 'SKILL.md', f'# Setup\n\nUse {marker}\n')
                self.assertTrue(scanner.run_safety_gate(root, scope='company')['ok'])
                gate = scanner.run_safety_gate(root, scope='personal')
                self.assertFalse(gate['ok'])
                self.assertIn({'path': 'SKILL.md', 'reason': 'company_reference'}, gate['blocked'])

    def test_home_path_warns_and_public_recipe_with_environment_reference_passes(self):
        root = self.skill(
            'codex', 'demo',
            'Basic information at https://public.example.org/\n'
            'cli_path = /Users/example/bin/cli\n'
            'password = "$' '{CLI_PASSWORD}"\n',
        )
        for scope in models.SCOPES:
            gate = scanner.run_safety_gate(root, scope=scope)
            self.assertTrue(gate['ok'])
            self.assertEqual(gate['warnings'], [{'path': 'SKILL.md', 'reason': 'hardcoded_home_path'}])

    def test_gate_rejects_larger_than_ten_mib_and_non_regular_files(self):
        root = self.skill('codex', 'demo')
        with (root / 'data').open('wb') as stream:
            stream.truncate(10 * 1024 * 1024)
        self.assertTrue(scanner.run_safety_gate(root, scope='company')['ok'])
        with (root / 'data').open('r+b') as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
        os.mkfifo(root / 'pipe')
        gate = scanner.run_safety_gate(root, scope='company')
        self.assertEqual(gate['blocked'], [
            {'path': 'data', 'reason': 'file_too_large'},
            {'path': 'pipe', 'reason': 'unsupported_file_type'},
        ])

    def test_mass_deletion_requires_more_than_five_and_more_than_thirty_percent(self):
        root = self.skill('codex', 'demo')
        for scope in models.SCOPES:
            for deleted, total, blocked in ((5, 5, False), (6, 20, False), (6, 19, True), (7, 20, True)):
                with self.subTest(scope=scope, deleted=deleted, total=total):
                    gate = scanner.run_safety_gate(root, scope=scope, deleted_count=deleted, total_managed=total)
                    self.assertEqual(gate['mass_delete_blocked'], blocked)
                    self.assertEqual(gate['ok'], not blocked)
