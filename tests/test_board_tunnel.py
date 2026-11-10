"""The reverse tunnel uses only the board's dedicated key when one exists."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'board_tunnel.sh'


def args(data, **env):
    result = subprocess.run(['/bin/sh', str(SCRIPT)], capture_output=True, text=True, timeout=10,
                            env={'PATH': '/usr/bin:/bin', 'HOME': str(data.parent), 'BOARD_DATA_DIR': str(data),
                                 'BOARD_TUNNEL_DRY_RUN': '1', **env})
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


class TunnelScriptTests(unittest.TestCase):
    def test_dedicated_key_ignores_user_ssh_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            data.mkdir()
            (data / 'tunnel-ed25519').write_text('key')
            value = args(data)
        self.assertEqual(value[:5], ['-F', '/dev/null', '-i', str(data / 'tunnel-ed25519'), '-o'])
        self.assertIn('IdentitiesOnly=yes', value)
        self.assertIn('127.0.0.1:50542:127.0.0.1:50544', value)
        self.assertIn('StrictHostKeyChecking=yes', value)
        self.assertEqual(value[-1], 'root@47.113.223.247')

    def test_per_mac_remote_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            data.mkdir()
            (data / 'tunnel-remote-port').write_text('50552\n')
            self.assertIn('127.0.0.1:50552:127.0.0.1:50544', args(data))
            for bad in ('80', '5055x', '70000', ''):
                (data / 'tunnel-remote-port').write_text(bad)
                result = subprocess.run(['/bin/sh', str(SCRIPT)], capture_output=True, text=True, timeout=10,
                                        env={'PATH': '/usr/bin:/bin', 'HOME': tmp, 'BOARD_DATA_DIR': str(data),
                                             'BOARD_TUNNEL_DRY_RUN': '1'})
                self.assertEqual(result.returncode, 64, bad)

    def test_without_dedicated_key_behaviour_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            data.mkdir()
            value = args(data, BOARD_TUNNEL_TARGET='board@example.test')
        self.assertEqual(value[0], '-N')
        self.assertNotIn('-i', value)
        self.assertEqual(value[-1], 'board@example.test')


if __name__ == '__main__':
    unittest.main()
