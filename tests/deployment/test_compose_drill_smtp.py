"""Protocol checks for the isolated SMTP capture service."""

from __future__ import annotations

import json
import os
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("compose_drill_smtp.py")


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class ComposeDrillSmtpTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("openssl") is None:
            self.skipTest("openssl is required for the local SMTP TLS test")
        self.temp = tempfile.TemporaryDirectory(prefix="compose-smtp-test-")
        self.root = Path(self.temp.name)
        self.ca = self.root / "ca.crt"
        self.cert = self.root / "server.crt"
        self.key = self.root / "server.key"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=SMTP Test CA",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout", str(self.root / "ca.key"), "-out", str(self.ca),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ext = self.root / "server.ext"
        ext.write_text(
            "subjectAltName=DNS:smtp-capture,DNS:localhost,IP:127.0.0.1\n"
            "extendedKeyUsage=serverAuth\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=smtp-capture",
                "-keyout", str(self.key), "-out", str(self.root / "server.csr"),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "openssl", "x509", "-req", "-days", "1", "-in", str(self.root / "server.csr"),
                "-CA", str(self.ca), "-CAkey", str(self.root / "ca.key"),
                "-CAcreateserial", "-extfile", str(ext), "-out", str(self.cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _run_capture(self, auth_mode: str) -> tuple[subprocess.Popen, Path, int]:
        output = self.root / f"capture-{auth_mode}"
        output.mkdir()
        port = _free_port()
        process_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DRILL_SMTP_USERNAME": "drill-local-user",
            "DRILL_SMTP_PASSWORD": "synthetic-smtp-password",
        }
        process = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT),
                "--host", "127.0.0.1",
                "--port", str(port),
                "--cert", str(self.cert),
                "--key", str(self.key),
                "--output", str(output),
                "--auth-mode", auth_mode,
            ],
            env=process_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return process, output, port
            except OSError:
                if process.poll() is not None:
                    stdout, stderr = process.communicate(timeout=1)
                    raise AssertionError(f"SMTP capture exited: {stdout} {stderr}")
                time.sleep(0.05)
        process.terminate()
        raise AssertionError("SMTP capture did not become ready")

    def _stop(self, process: subprocess.Popen) -> None:
        process.terminate()
        process.communicate(timeout=5)

    def _events(self, output: Path) -> list[dict]:
        return [
            json.loads(line)
            for line in (output / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line
        ]

    def test_required_auth_is_advertised_and_synthetic_credentials_are_validated(self) -> None:
        process, output, port = self._run_capture("required")
        try:
            context = ssl.create_default_context(cafile=str(self.ca))
            with smtplib.SMTP("127.0.0.1", port, timeout=5) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                self.assertIn("auth", smtp.esmtp_features)
                smtp.login("drill-local-user", "synthetic-smtp-password")
                smtp.sendmail(
                    "no-reply@drill.invalid",
                    ["student@drill.invalid"],
                    "From: no-reply@drill.invalid\r\nTo: student@drill.invalid\r\n"
                    "Subject: auth probe\r\n\r\nsynthetic\r\n",
                )
        finally:
            self._stop(process)
        event = self._events(output)[0]
        self.assertTrue(event["tls"]["enabled"])
        self.assertEqual(event["auth"]["mode"], "required")
        self.assertTrue(event["auth"]["advertised"])
        self.assertTrue(event["auth"]["authenticated"])
        self.assertEqual(event["auth"]["attempts"], 1)
        self.assertNotIn("synthetic-smtp-password", json.dumps(event))

    def test_noauth_mode_does_not_advertise_or_attempt_auth(self) -> None:
        process, output, port = self._run_capture("none")
        try:
            context = ssl.create_default_context(cafile=str(self.ca))
            with smtplib.SMTP("127.0.0.1", port, timeout=5) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                self.assertNotIn("auth", smtp.esmtp_features)
                smtp.sendmail(
                    "no-reply@drill.invalid",
                    ["student@drill.invalid"],
                    "From: no-reply@drill.invalid\r\nTo: student@drill.invalid\r\n"
                    "Subject: noauth probe\r\n\r\nsynthetic\r\n",
                )
        finally:
            self._stop(process)
        event = self._events(output)[0]
        self.assertTrue(event["tls"]["enabled"])
        self.assertEqual(event["auth"]["mode"], "none")
        self.assertFalse(event["auth"]["advertised"])
        self.assertFalse(event["auth"]["authenticated"])
        self.assertEqual(event["auth"]["attempts"], 0)


if __name__ == "__main__":
    unittest.main()
