"""Retained immutable distributions restore a project after source removal."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_lifecycle as lifecycle
import trae_integration


class RetainedDistributionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.home = self.root / 'home'
        self.data = self.home / '.codex' / 'session-board-ui'
        self.data.mkdir(parents=True)
        self.source = self.root / 'deleted-source'
        stage = self.data / 'runtime/releases/staging'; (stage / 'scripts').mkdir(parents=True)
        (stage / 'scripts/server.py').write_text('retained executable')
        (stage / 'README.md').write_text('retained distribution')
        install = lifecycle.install
        files = install.file_manifest(stage, filtered=False)
        content_hash = install.manifest_hash(files)
        self.runtime = stage.with_name(content_hash); stage.rename(self.runtime)
        packages = []
        for name in install.PLUGIN_NAMES:
            package_stage = self.data / 'runtime/plugin-packages' / name / 'staging'
            (package_stage / '.codex-plugin').mkdir(parents=True)
            (package_stage / '.codex-plugin/plugin.json').write_text(json.dumps({'name': name, 'version': '1.0.0'}))
            package_files = install.file_manifest(package_stage, filtered=False)
            package_hash = install.manifest_hash(package_files)
            snapshot = package_stage.with_name(package_hash); package_stage.rename(snapshot)
            packages.append({'name': name, 'version': '1.0.0', 'plugin_id': name + '@personal',
                'source': str(self.source / 'plugins' / name), 'snapshot': str(snapshot),
                'content_hash': package_hash, 'files': package_files,
                'registration': str(self.home / 'plugins' / name),
                'installed_root': str(self.home / '.codex/plugins/cache/personal' / name / '1.0.0')})
        self.plan = {'home': str(self.home), 'data_dir': str(self.data), 'project_root': str(self.source),
            'release_root': str(self.runtime), 'release_hash': content_hash,
            'runtime_version': install.build_version(self.runtime), 'files': files, 'packages': packages,
            'locator': str(self.data / 'runtime-location.json'),
            'marketplace': str(self.home / '.agents/plugins/marketplace.json')}
        self.report = self.data / 'install-reports/previous/report.json'
        self.report.parent.mkdir(parents=True)
        self.report.write_text(json.dumps({'ok': True, 'plan': self.plan}))
        Path(self.plan['locator']).write_text(json.dumps({'root': str(self.runtime),
            'content_hash': content_hash, 'version': self.plan['runtime_version']}))

    def test_source_absent_recovery_calls_own_formal_apply_with_verified_snapshots(self):
        self.assertFalse(self.source.exists())
        def apply(plan):
            self.assertEqual(plan['project_root'], str(self.runtime))
            self.assertEqual(plan['release_root'], str(self.runtime))
            for package in plan['packages']:
                self.assertEqual(package['source'], package['snapshot'])
                self.assertIn(self.data / 'runtime/plugin-packages', Path(package['source']).parents)
            return self.report.parent, {'ok': True}
        output = io.StringIO()
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(lifecycle.install, 'apply_plan', side_effect=apply) as formal, \
             patch.object(trae_integration, 'reinstall_registered', return_value={'ok': True, 'restored': []}) as trae, \
             redirect_stdout(output):
            code = lifecycle.install_with_integrations(self.data, retained=True)
        self.assertEqual(code, 0)
        self.assertIs(json.loads(output.getvalue())['retained_distribution'], True)
        formal.assert_called_once(); trae.assert_called_once_with(self.data)

    def test_foreign_package_or_tampered_snapshot_never_reaches_formal_apply(self):
        saved = json.loads(self.report.read_text())
        saved['plan']['packages'][0]['name'] = 'another-project'
        self.report.write_text(json.dumps(saved))
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(lifecycle.install, 'apply_plan') as formal:
            with self.assertRaises(RuntimeError):
                lifecycle.install_with_integrations(self.data, retained=True)
        formal.assert_not_called()

    def test_no_successful_report_matching_locator_refuses_recovery(self):
        self.report.write_text(json.dumps({'ok': False, 'plan': self.plan}))
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(lifecycle.install, 'apply_plan') as formal:
            with self.assertRaisesRegex(RuntimeError, 'No successful own installation'):
                lifecycle.install_with_integrations(self.data, retained=True)
        formal.assert_not_called()


if __name__ == '__main__':
    unittest.main()
