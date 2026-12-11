from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "se-lab"))

from agent.fixtures import tls
from m3undle_lab import notifications


class NotificationCertificateTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "openssl is required")
    def test_notification_fixture_uses_shared_tls_with_its_required_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            certs = notifications.ensure_test_certificates(Path(temporary))
            self.assertIsInstance(certs, tls.TestCertificates)
            result = subprocess.run(["openssl", "verify", "-CAfile", str(certs.ca_cert),
                "-verify_hostname", "notif-smtp", str(certs.server_cert)], capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)

    def test_notification_crl_server_keeps_the_lab_port_as_product_policy(self):
        certs = tls.TestCertificates(Path("unused"))
        with patch.object(tls, "serve_crl", return_value="server") as serve:
            self.assertEqual("server", notifications.serve_crl(certs))
            serve.assert_called_once_with(certs, bind="0.0.0.0", port=18099)
