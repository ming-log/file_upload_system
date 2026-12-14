#!/usr/bin/env python3
"""Isolated SMTP receiver for the Compose deployment drill.

The receiver is intentionally tiny and standard-library-only so the drill does not
need a third-party mail image.  It accepts messages only from the drill Compose
network, stores each envelope as an ``.eml`` file in a private volume, and records
the negotiated TLS version/cipher plus whether authentication was offered and
validated.  Authentication credentials are read from environment variables,
compared in constant time, and never logged or persisted.  It is a test service,
not a production mail server.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import socket
import socketserver
import ssl
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


_WRITE_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _Handler(socketserver.StreamRequestHandler):
    server: "_Server"

    def _send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("ascii"))
        self.wfile.flush()

    def _tls_metadata(self) -> dict[str, object]:
        connection = self.connection
        if not isinstance(connection, ssl.SSLSocket):
            return {"enabled": False}
        cipher = connection.cipher()
        return {
            "enabled": True,
            "version": connection.version(),
            "cipher": cipher[0] if cipher else None,
        }

    def _record(
        self,
        body: bytes,
        envelope_from: str,
        recipients: list[str],
        auth: dict[str, object],
    ) -> str:
        message_id = uuid.uuid4().hex
        output = self.server.output_dir
        message_dir = output / "messages"
        message_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        message_path = message_dir / f"{message_id}.eml"
        with message_path.open("xb") as stream:
            stream.write(body)
        event = {
            "event": "smtp_message_captured",
            "capturedAt": _utc_now(),
            "messageId": message_id,
            "messageFile": f"messages/{message_id}.eml",
            "bytes": len(body),
            "envelopeFrom": envelope_from,
            "recipientCount": len(recipients),
            "recipients": recipients,
            "tls": self._tls_metadata(),
            "auth": auth,
        }
        with _WRITE_LOCK:
            events_path = output / "events.jsonl"
            with events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        return message_id

    def handle(self) -> None:
        self._send("220 smtp-capture ESMTP")
        tls_active = False
        envelope_from = ""
        recipients: list[str] = []
        auth_advertised = False
        auth_attempts = 0
        auth_authenticated = False
        auth_mechanism: str | None = None
        try:
            while True:
                raw_line = self.rfile.readline(65537)
                if not raw_line:
                    return
                if len(raw_line) > 65536:
                    self._send("500 5.5.2 line too long")
                    return
                line = raw_line.rstrip(b"\r\n")
                command, _, argument = line.partition(b" ")
                upper = command.upper()

                if upper in {b"EHLO", b"HELO"}:
                    self._send("250-smtp-capture")
                    if not tls_active:
                        self._send("250-STARTTLS")
                    elif self.server.auth_mode == "required":
                        auth_advertised = True
                        self._send("250-AUTH PLAIN LOGIN")
                    self._send("250 SIZE 10485760")
                elif upper == b"STARTTLS":
                    if tls_active:
                        self._send("503 5.5.1 TLS already active")
                        continue
                    self._send("220 2.0.0 Ready to start TLS")
                    self.connection = self.server.tls_context.wrap_socket(
                        self.connection, server_side=True
                    )
                    self.rfile = self.connection.makefile("rb")
                    self.wfile = self.connection.makefile("wb")
                    tls_active = True
                elif upper == b"MAIL":
                    if self.server.auth_mode == "required" and not auth_authenticated:
                        self._send("530 5.7.0 Authentication required")
                        continue
                    envelope_from = argument.decode("utf-8", "replace")
                    recipients = []
                    self._send("250 2.1.0 sender accepted")
                elif upper == b"RCPT":
                    recipients.append(argument.decode("utf-8", "replace"))
                    self._send("250 2.1.5 recipient accepted")
                elif upper == b"DATA":
                    if not recipients:
                        self._send("503 5.5.1 need RCPT before DATA")
                        continue
                    self._send("354 End data with <CR><LF>.<CR><LF>")
                    chunks: list[bytes] = []
                    total = 0
                    complete = False
                    while total <= self.server.max_message_bytes:
                        data_line = self.rfile.readline(65537)
                        if not data_line:
                            return
                        if data_line in {b".\r\n", b".\n"}:
                            complete = True
                            break
                        if data_line.startswith(b".."):
                            data_line = data_line[1:]
                        total += len(data_line)
                        chunks.append(data_line)
                    if not complete:
                        self._send("552 5.3.4 message too large")
                        continue
                    message_id = self._record(
                        b"".join(chunks),
                        envelope_from,
                        recipients,
                        auth={
                            "mode": self.server.auth_mode,
                            "advertised": auth_advertised,
                            "attempts": auth_attempts,
                            "authenticated": auth_authenticated,
                            "mechanism": auth_mechanism,
                        },
                    )
                    self.server.captured_count += 1
                    self._send(f"250 2.0.0 queued as {message_id}")
                elif upper == b"RSET":
                    envelope_from = ""
                    recipients = []
                    self._send("250 2.0.0 reset")
                elif upper == b"NOOP":
                    self._send("250 2.0.0 ok")
                elif upper == b"QUIT":
                    self._send("221 2.0.0 bye")
                    return
                elif upper == b"AUTH":
                    auth_attempts += 1
                    if not tls_active or self.server.auth_mode != "required":
                        self._send("502 5.5.1 authentication not enabled")
                        continue
                    mechanism, _, initial_response = argument.partition(b" ")
                    mechanism_text = mechanism.decode("ascii", "replace").upper()
                    username = password = None
                    if mechanism_text == "PLAIN":
                        response = initial_response.strip()
                        if not response:
                            self._send("334 ")
                            response = self.rfile.readline(4096).strip()
                        try:
                            decoded = base64.b64decode(response, validate=True)
                            _, decoded_user, decoded_password = decoded.split(b"\x00", 2)
                            username = decoded_user
                            password = decoded_password
                        except (binascii.Error, ValueError):
                            username = password = None
                    elif mechanism_text == "LOGIN":
                        self._send("334 VXNlcm5hbWU6")
                        encoded_user = self.rfile.readline(4096).strip()
                        self._send("334 UGFzc3dvcmQ6")
                        encoded_password = self.rfile.readline(4096).strip()
                        try:
                            username = base64.b64decode(encoded_user, validate=True)
                            password = base64.b64decode(encoded_password, validate=True)
                        except binascii.Error:
                            username = password = None
                    else:
                        self._send("504 5.5.4 unsupported authentication mechanism")
                        continue
                    expected_user = self.server.auth_username.encode("utf-8")
                    expected_password = self.server.auth_password.encode("utf-8")
                    valid = (
                        username is not None
                        and password is not None
                        and hmac.compare_digest(username, expected_user)
                        and hmac.compare_digest(password, expected_password)
                    )
                    if valid:
                        auth_authenticated = True
                        auth_mechanism = mechanism_text
                        self._send("235 2.7.0 Authentication successful")
                    else:
                        auth_authenticated = False
                        auth_mechanism = None
                        self._send("535 5.7.8 Authentication credentials invalid")
                else:
                    self._send("502 5.5.2 command not implemented")
        except (ssl.SSLError, ConnectionError, socket.timeout, OSError):
            # Client-visible errors are deliberately not logged with message data.
            return


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        tls_context: ssl.SSLContext,
        output_dir: Path,
        max_message_bytes: int,
        auth_mode: str,
        auth_username: str,
        auth_password: str,
    ) -> None:
        super().__init__(server_address, _Handler)
        self.tls_context = tls_context
        self.output_dir = output_dir
        self.max_message_bytes = max_message_bytes
        self.auth_mode = auth_mode
        self.auth_username = auth_username
        self.auth_password = auth_password
        self.captured_count = 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=587)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-message-bytes", type=int, default=10 * 1024 * 1024)
    parser.add_argument("--auth-mode", choices=("none", "required"), default="none")
    parser.add_argument("--username-env", default="DRILL_SMTP_USERNAME")
    parser.add_argument("--password-env", default="DRILL_SMTP_PASSWORD")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert, args.key)
    auth_username = os.getenv(args.username_env, "")
    auth_password = os.getenv(args.password_env, "")
    if args.auth_mode == "required" and (
        not auth_username.strip() or not auth_password
    ):
        raise SystemExit("required SMTP auth needs non-empty environment credentials")
    with _Server(
        (args.host, args.port),
        tls_context=context,
        output_dir=output,
        max_message_bytes=args.max_message_bytes,
        auth_mode=args.auth_mode,
        auth_username=auth_username,
        auth_password=auth_password,
    ) as server:
        server.serve_forever(poll_interval=0.25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
