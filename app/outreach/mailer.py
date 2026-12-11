from __future__ import annotations

import asyncio
import json
import smtplib
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.db import utc_now_iso


class MailDeliveryError(RuntimeError):
    def __init__(self, message: str, is_bounce: bool = False) -> None:
        super().__init__(message)
        self.is_bounce = is_bounce


@dataclass
class SendReceipt:
    provider: str
    message_id: str
    thread_id: str
    dry_run: bool


class LocalMockSMTPServer:
    """Lightweight in-process async SMTP server for safe local testing and dry-run verification."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, outbox_dir: str | Path | None = None) -> None:
        self.host = host
        self.port = port
        self.outbox_dir = Path(outbox_dir) if outbox_dir else None
        self.server: asyncio.AbstractServer | None = None
        self.received_messages: list[dict[str, Any]] = []

    async def start(self) -> int:
        if self.outbox_dir:
            self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        mail_from = ""
        rcpt_to: list[str] = []
        in_data = False
        data_lines: list[str] = []

        writer.write(b"220 localhost LocalMockSMTP ready\r\n")
        await writer.drain()

        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")

                if in_data:
                    if line == ".":
                        in_data = False
                        raw_msg = "\n".join(data_lines)
                        record = {
                            "mail_from": mail_from,
                            "rcpt_to": list(rcpt_to),
                            "raw": raw_msg,
                            "received_at": utc_now_iso(),
                        }
                        self.received_messages.append(record)
                        if self.outbox_dir:
                            fname = f"mock_smtp_{len(self.received_messages):04d}_{uuid.uuid4().hex[:6]}.json"
                            (self.outbox_dir / fname).write_text(
                                json.dumps(record, indent=2), encoding="utf-8"
                            )
                        data_lines.clear()
                        writer.write(b"250 2.0.0 OK queued\r\n")
                        await writer.drain()
                    else:
                        if line.startswith(".."):
                            line = line[1:]
                        data_lines.append(line)
                    continue

                upper = line.upper()
                if upper.startswith("EHLO") or upper.startswith("HELO"):
                    writer.write(b"250-localhost Hello\r\n250 SIZE 10485760\r\n")
                elif upper.startswith("MAIL FROM:"):
                    mail_from = line.split(":", 1)[1].strip()
                    rcpt_to.clear()
                    writer.write(b"250 2.1.0 Ok\r\n")
                elif upper.startswith("RCPT TO:"):
                    rcpt_to.append(line.split(":", 1)[1].strip())
                    writer.write(b"250 2.1.5 Ok\r\n")
                elif upper == "DATA":
                    in_data = True
                    data_lines.clear()
                    writer.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                elif upper == "RSET":
                    mail_from = ""
                    rcpt_to.clear()
                    writer.write(b"250 2.0.0 Ok\r\n")
                elif upper == "NOOP":
                    writer.write(b"250 2.0.0 Ok\r\n")
                elif upper == "QUIT":
                    writer.write(b"221 2.0.0 Bye\r\n")
                    await writer.drain()
                    break
                else:
                    writer.write(b"250 Ok\r\n")
                await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def build_compliance_footer(settings: Settings) -> str:
    return (
        "\n\n---\n"
        "If you'd prefer not to receive emails from me, just reply with \"unsubscribe\" and I'll remove your address right away.\n"
        f"{settings.sender_name} | {settings.my_mailing_address} | {settings.sender_email} | {settings.sender_phone}"
    )


class Mailer:
    """Delivers emails via SMTP, Resend API, Local Mock SMTP, or Dry-Run outbox."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def render_message(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
    ) -> tuple[EmailMessage, str, str]:
        msg_id = make_msgid(domain=self.settings.sender_email.split("@", 1)[1])
        effective_thread_id = thread_id or msg_id
        full_body = body.rstrip() + build_compliance_footer(self.settings)

        msg = EmailMessage()
        msg["From"] = formataddr((self.settings.sender_name, self.settings.sender_email))
        msg["To"] = to_email
        msg["Reply-To"] = self.settings.sender_reply_to
        msg["Subject"] = subject
        msg["Message-ID"] = msg_id
        if thread_id:
            msg["In-Reply-To"] = thread_id
            msg["References"] = thread_id
        msg.set_content(full_body)
        return msg, msg_id, effective_thread_id

    async def send(
        self,
        to_email: str,
        subject: str,
        body: str,
        dry_run_override: bool | None = None,
        thread_id: str | None = None,
    ) -> SendReceipt:
        is_dry_run = self.settings.dry_run if dry_run_override is None else dry_run_override
        msg, msg_id, effective_thread_id = self.render_message(
            to_email=to_email,
            subject=subject,
            body=body,
            thread_id=thread_id,
        )

        # If using local mock_smtp, actually send over SMTP to the local mock server even in dry_run!
        if self.settings.mail_provider == "mock_smtp":
            await self._send_smtp(
                msg=msg,
                host=self.settings.mock_smtp_host,
                port=self.settings.mock_smtp_port,
                username=None,
                password=None,
                use_tls=False,
                use_ssl=False,
            )
            return SendReceipt(
                provider="mock_smtp",
                message_id=msg_id,
                thread_id=effective_thread_id,
                dry_run=True,
            )

        if is_dry_run:
            outbox = Path(self.settings.mock_outbox_dir)
            outbox.mkdir(parents=True, exist_ok=True)
            record = {
                "from": msg["From"],
                "to": msg["To"],
                "reply_to": msg["Reply-To"],
                "subject": subject,
                "message_id": msg_id,
                "thread_id": effective_thread_id,
                "body": msg.get_content(),
                "saved_at": utc_now_iso(),
            }
            fname = f"dry_run_{uuid.uuid4().hex[:10]}.json"
            (outbox / fname).write_text(json.dumps(record, indent=2), encoding="utf-8")
            return SendReceipt(
                provider="dry_run",
                message_id=msg_id,
                thread_id=effective_thread_id,
                dry_run=True,
            )

        if self.settings.mail_provider == "resend":
            return await self._send_resend(msg, msg_id, effective_thread_id, in_reply_to=thread_id)

        if not self.settings.smtp_username or not self.settings.smtp_password:
            raise MailDeliveryError(
                "SMTP_USERNAME and SMTP_PASSWORD must be configured in .env when MAIL_PROVIDER=smtp and DRY_RUN=false."
            )

        await self._send_smtp(
            msg=msg,
            host=self.settings.smtp_host,
            port=self.settings.smtp_port,
            username=self.settings.smtp_username,
            password=self.settings.smtp_password,
            use_tls=self.settings.smtp_use_tls,
            use_ssl=self.settings.smtp_use_ssl,
        )
        return SendReceipt(
            provider="smtp",
            message_id=msg_id,
            thread_id=effective_thread_id,
            dry_run=False,
        )

    async def _send_smtp(
        self,
        msg: EmailMessage,
        host: str,
        port: int,
        username: str | None,
        password: str | None,
        use_tls: bool,
        use_ssl: bool,
    ) -> None:
        def _sync_send() -> None:
            try:
                if use_ssl:
                    with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
                        if username and password:
                            smtp.login(username, password)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=20) as smtp:
                        smtp.ehlo()
                        if use_tls:
                            smtp.starttls()
                            smtp.ehlo()
                        if username and password:
                            smtp.login(username, password)
                        smtp.send_message(msg)
            except smtplib.SMTPRecipientsRefused as exc:
                raise MailDeliveryError(f"Recipient refused: {exc}", is_bounce=True) from exc
            except Exception as exc:
                raise MailDeliveryError(f"SMTP send failed: {exc}", is_bounce=False) from exc

        await asyncio.to_thread(_sync_send)

    async def verify_smtp_connection(self) -> None:
        """Verify SMTP connectivity and login credentials without sending an email."""
        if not self.settings.smtp_username or not self.settings.smtp_password:
            raise MailDeliveryError("SMTP_USERNAME and SMTP_PASSWORD are required.")

        def _sync_verify() -> None:
            try:
                if self.settings.smtp_use_ssl:
                    with smtplib.SMTP_SSL(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as smtp:
                        smtp.login(self.settings.smtp_username, self.settings.smtp_password)
                        smtp.noop()
                else:
                    with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as smtp:
                        smtp.ehlo()
                        if self.settings.smtp_use_tls:
                            smtp.starttls()
                            smtp.ehlo()
                        smtp.login(self.settings.smtp_username, self.settings.smtp_password)
                        smtp.noop()
            except Exception as exc:
                raise MailDeliveryError(f"SMTP verification failed: {exc}") from exc

        await asyncio.to_thread(_sync_verify)

    async def _send_resend(
        self,
        msg: EmailMessage,
        msg_id: str,
        thread_id: str,
        in_reply_to: str | None = None,
    ) -> SendReceipt:
        if not self.settings.resend_api_key:
            raise MailDeliveryError("RESEND_API_KEY is not configured")
        payload: dict[str, Any] = {
            "from": msg["From"],
            "to": [msg["To"]],
            "reply_to": self.settings.sender_reply_to,
            "subject": msg["Subject"],
            "text": msg.get_content(),
        }
        if in_reply_to:
            payload["headers"] = {"In-Reply-To": in_reply_to, "References": in_reply_to}
        headers = {
            "Authorization": f"Bearer {self.settings.resend_api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post("https://api.resend.com/emails", json=payload, headers=headers)
            if resp.status_code >= 400:
                is_bounce = resp.status_code in (400, 422)
                raise MailDeliveryError(f"Resend API error {resp.status_code}: {resp.text[:300]}", is_bounce=is_bounce)
            data = resp.json()
        return SendReceipt(
            provider="resend",
            message_id=str(data.get("id") or msg_id),
            thread_id=thread_id,
            dry_run=False,
        )
