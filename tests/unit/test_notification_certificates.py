from __future__ import annotations

import shutil
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path

from m3undle_lab.notifications import ensure_test_certificates


@unittest.skipUnless(shutil.which("openssl"), "openssl is required")
class NotificationCertificateTests(unittest.TestCase):
    def test_setup_replaces_expired_certificates_and_crl(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            certs = ensure_test_certificates(directory)

            def openssl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
                result = subprocess.run(["openssl", *args], cwd=directory, capture_output=True, text=True)
                if check:
                    self.assertEqual(0, result.returncode, result.stderr)
                return result

            openssl("ca", "-batch", "-selfsign", "-keyfile", "ca.key", "-config", "ca.cnf",
                    "-in", "ca.csr", "-startdate", "20000101000000Z", "-enddate", "20000102000000Z",
                    "-extfile", "ca.ext", "-out", "ca.crt", "-notext")
            (directory / "index.txt").write_text("")
            openssl("ca", "-batch", "-config", "ca.cnf", "-in", "server.csr",
                    "-startdate", "20000101000000Z", "-enddate", "20000102000000Z",
                    "-extfile", "san.cnf", "-out", "server.crt", "-notext")
            openssl("ca", "-config", "ca.cnf", "-gencrl", "-crl_lastupdate", "20000101000000Z",
                    "-crl_nextupdate", "20000102000000Z", "-out", "ca.pem.crl")
            openssl("crl", "-in", "ca.pem.crl", "-outform", "DER", "-out", "ca.der.crl")
            material = ("ca.crt", "server.crt", "untrusted.crt", "ca.der.crl")
            expired = {name: (directory / name).read_bytes() for name in material}
            self.assertNotEqual(0, openssl("verify", "-CAfile", "ca.crt", "server.crt", check=False).returncode)

            certs = ensure_test_certificates(directory)

            for name in material:
                with self.subTest(file=name):
                    self.assertNotEqual(expired[name], (directory / name).read_bytes())
            openssl("verify", "-CAfile", "ca.crt", "-CRLfile", "ca.der.crl", "-crl_check",
                    "-purpose", "sslserver", "-verify_ip", "127.0.0.1", "server.crt")
            openssl("x509", "-in", "untrusted.crt", "-checkend", "86400", "-noout")
            self.assertNotEqual(0, openssl("verify", "-CAfile", "ca.crt", "untrusted.crt", check=False).returncode)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certs.server_cert, certs.server_key)
            context.load_cert_chain(certs.untrusted_cert, certs.untrusted_key)
