"""launchd may refuse a bootstrap right after bootout; the tunnel installer waits it out."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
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


if __name__=='__main__':
    unittest.main()
