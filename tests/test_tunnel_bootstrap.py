"""launchd may refuse a bootstrap right after bootout; the tunnel installer waits it out."""
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import tunnel_control


class TunnelBootstrapTest(unittest.TestCase):
    def test_transient_io_error_is_retried(self):
        results=[SimpleNamespace(returncode=5,stderr='Bootstrap failed: 5: Input/output error'),
                 SimpleNamespace(returncode=5,stderr='Bootstrap failed: 5: Input/output error'),
                 SimpleNamespace(returncode=0,stderr='')]
        with patch.object(tunnel_control.subprocess,'run',side_effect=results) as run,\
             patch.object(tunnel_control.time,'sleep') as sleep:
            tunnel_control._bootstrap('gui/501','/x.plist')
        self.assertEqual(run.call_count,3);self.assertEqual(sleep.call_count,2)

    def test_persistent_failure_still_raises(self):
        failure=SimpleNamespace(returncode=5,stderr='Bootstrap failed: 5: Input/output error')
        with patch.object(tunnel_control.subprocess,'run',return_value=failure),\
             patch.object(tunnel_control.time,'sleep'):
            with self.assertRaisesRegex(RuntimeError,'Bootstrap failed'):
                tunnel_control._bootstrap('gui/501','/x.plist')

    def test_gateway_deploy_configures_sshd_keepalive_and_rolls_back_on_invalid_config(self):
        script=ROOT/'deploy/add_mac_gateway.sh'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            sshd_cfg=root/'sshd_config'
            dropin_dir=root/'sshd_config.d'
            dropin_dir.mkdir()
            sshd_cfg.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
            reloaded=root/'reloaded.log'
            ok_sshd=root/'sshd-ok'; ok_sshd.write_text('#!/bin/sh\nexit 0\n'); ok_sshd.chmod(0o755)
            bad_sshd=root/'sshd-bad'; bad_sshd.write_text('#!/bin/sh\nexit 1\n'); bad_sshd.chmod(0o755)
            fake_ctl=root/'systemctl'; fake_ctl.write_text(f'#!/bin/sh\necho "$@" >> "{reloaded}"\nexit 0\n'); fake_ctl.chmod(0o755)

            bad_run=subprocess.run(
                ['/bin/bash','-c',f'source "{script}" --source-only && ensure_sshd_keepalive'],
                env={'PATH':'/usr/bin:/bin','SSHD_CONFIG':str(sshd_cfg),'SSHD_DROPIN_DIR':str(dropin_dir),
                     'SSHD_BIN':str(bad_sshd),'SYSTEMCTL_BIN':str(fake_ctl)},
                capture_output=True,text=True,timeout=5)
            self.assertNotEqual(bad_run.returncode,0)
            self.assertFalse((dropin_dir/'session-board-keepalive.conf').exists())

            good_run=subprocess.run(
                ['/bin/bash','-c',f'source "{script}" --source-only && ensure_sshd_keepalive'],
                env={'PATH':'/usr/bin:/bin','SSHD_CONFIG':str(sshd_cfg),'SSHD_DROPIN_DIR':str(dropin_dir),
                     'SSHD_BIN':str(ok_sshd),'SYSTEMCTL_BIN':str(fake_ctl)},
                capture_output=True,text=True,timeout=5)
            self.assertEqual(good_run.returncode,0,good_run.stderr)
            content=(dropin_dir/'session-board-keepalive.conf').read_text()
            self.assertIn('ClientAliveInterval 15',content)
            self.assertIn('ClientAliveCountMax 3',content)
            self.assertIn('reload ssh',reloaded.read_text())


if __name__=='__main__':
    unittest.main()
