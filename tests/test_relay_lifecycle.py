"""A retained plugin cannot resurrect a project after an uninstall marker."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]


class RelayLauncherLifecycleTest(unittest.TestCase):
    def test_stable_launcher_honors_own_marker_without_a_runtime_locator(self):
        independent=ROOT.name=='SessionBoard'
        relative='plugins/session-board/scripts/relay_launcher.py' if independent else 'plugins/codex-topic-context/scripts/relay_launcher.py'
        data_name='session-board-ui' if independent else 'session-board'
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'.codex'/data_name;data.mkdir(parents=True)
            (data/'service-disabled.json').write_text('{"disabled":true}')
            env={**os.environ,'HOME':temp}
            result=subprocess.run([sys.executable,str(ROOT/relative)],env=env,capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertFalse((data/'runtime-location.json').exists())
            self.assertFalse((data/'native-relay-v2.sock').exists())


if __name__=='__main__':unittest.main()
