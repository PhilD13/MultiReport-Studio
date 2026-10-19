"""
src/utils/notifications.py
Handles TrueNAS middlewared mail auto-discovery, manual SMTP & OAuth 2.0 configuration,
SASL XOAUTH2 token exchange, and direct email delivery.
"""

import os
import json
import base64
import smtplib
import subprocess
import shutil
import logging
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Tuple, Dict, Any, Optional
import requests

from src.config.models import NotificationConfig

logger = logging.getLogger("multireport.notifications")


def _get_mail_config_path() -> Path:
    """Finds TrueNAS exported mail settings across user_config and container mounts."""
    search_paths = (
        Path("/config/user/mail_config.json"),
        Path("/config/mail_config.json"),
        Path(__file__).resolve().parents[2] / "config" / "user" / "mail_config.json",
        Path(__file__).resolve().parents[2] / "config" / "mail_config.json",
    )
    for p in search_paths:
        if p.exists():
            return p
    return Path("/config/user/mail_config.json")


class EmailNotifier:
    """Direct Python SMTP dispatcher supporting standard passwords and XOAUTH2."""

    @classmethod
    def auto_discover_truenas_mail(cls) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Attempts to discover TrueNAS mail configuration:
        1. Reads existing mail_config.json if already present.
        2. Executes midclt in the host mount namespace via nsenter.
        """
        # Step 1: Check existing files on disk
        existing_file = _get_mail_config_path()
        if existing_file.exists():
            try:
                with open(existing_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    server = data.get("outgoingserver") or data.get("server")
                    if server:
                        cls.save_mail_config(data)
                        return True, f"Loaded settings for {server}:{data.get('port', 587)}", data
            except Exception as e:
                logger.debug(f"Could not parse existing {existing_file}: {e}")

        # Step 2: Query host via nsenter in host mount namespace
        nsenter_bin = shutil.which("nsenter")
        if nsenter_bin:
            try:
                proc = subprocess.run(
                    [nsenter_bin, "-t", "1", "-m", "/usr/bin/midclt", "call", "mail.config"],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout.strip())
                    server = data.get("outgoingserver", "")
                    if server:
                        cls.save_mail_config(data)
                        return True, f"Imported TrueNAS host settings for {server}:{data.get('port', 587)}", data
            except Exception as e:
                logger.debug(f"nsenter midclt attempt failed: {e}")

        return False, "Could not automatically probe TrueNAS settings. Please enter SMTP details below.", {}

    @classmethod
    def save_mail_config(cls, data: Dict[str, Any]) -> bool:
        """Saves SMTP/OAuth credentials to config/user/mail_config.json atomically."""
        try:
            target = Path("/config/user/mail_config.json")
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_suffix(".tmp")
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            temp.replace(target)
            return True
        except Exception as e:
            logger.error(f"Error saving mail config: {e}")
            return False

    @classmethod
    def get_smtp_credentials(cls, notif_cfg: NotificationConfig) -> Dict[str, Any]:
        """Resolves credentials from mail_config.json or master_config fallback."""
        mail_file = _get_mail_config_path()
        if mail_file.exists():
            try:
                with open(mail_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    server = data.get("outgoingserver") or data.get("server", "")
                    if server:
                        return {
                            "server": server,
                            "port": int(data.get("port", 587)),
                            "security": data.get("security", "TLS"),
                            "user": data.get("user", ""),
                            "password": data.get("pass") or data.get("password", ""),
                            "from_addr": data.get("fromemail") or data.get("from_addr", notif_cfg.from_address),
                            "from_name": data.get("fromname", "TrueNAS Storage Monitor"),
                            "source": "TrueNAS mail_config.json",
                            "oauth": data.get("oauth", {}),
                            "smtp": data.get("smtp", True),
                        }
            except Exception as e:
                logger.warning(f"Could not read {mail_file}: {e}")

        return {
            "server": notif_cfg.smtp_server,
            "port": notif_cfg.smtp_port,
            "security": "SSL" if notif_cfg.smtp_port == 465 else "TLS",
            "user": notif_cfg.smtp_username,
            "password": notif_cfg.smtp_password,
            "from_addr": notif_cfg.from_address,
            "from_name": "TrueNAS Storage Monitor",
            "source": "Manual Configuration",
            "oauth": {},
            "smtp": True,
        }

    @classmethod
    def _authenticate_smtp(cls, s: smtplib.SMTP, creds: Dict[str, Any]):
        """Authenticates via standard password or Google/Microsoft SASL XOAUTH2."""
        user = creds.get("user", "").strip()
        password = creds.get("password", "")
        oauth = creds.get("oauth", {})
        client_id = oauth.get("client_id", "").strip()
        client_secret = oauth.get("client_secret", "").strip()
        refresh_token = oauth.get("refresh_token", "").strip()

        # -------------------------------------------------------------
        # 1. XOAUTH2 Authentication Flow (Google / Microsoft 365)
        # -------------------------------------------------------------
        if client_id and refresh_token:
            server = creds.get("server", "").lower()
            if "office365" in server or "outlook" in server:
                token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
            else:
                token_url = "https://oauth2.googleapis.com/token"

            token_payload = {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }

            try:
                resp = requests.post(token_url, data=token_payload, timeout=10)
                if resp.status_code != 200:
                    raise smtplib.SMTPAuthenticationError(
                        resp.status_code,
                        f"OAuth token refresh rejected: {resp.text[:120]}",
                    )
                access_token = resp.json().get("access_token")
                if not access_token:
                    raise smtplib.SMTPAuthenticationError(500, "OAuth response contained no access token.")
            except Exception as e:
                raise smtplib.SMTPAuthenticationError(500, f"OAuth token refresh error: {e}")

            # Construct SASL XOAUTH2 string
            auth_string = f"user={user}\x01auth=Bearer {access_token}\x01\x01"
            auth_b64 = base64.b64encode(auth_string.encode("utf-8")).decode("ascii")

            code, reply = s.docmd("AUTH", f"XOAUTH2 {auth_b64}")
            if code != 235:
                if code == 334:
                    code, reply = s.docmd("")
                if code != 235:
                    err_txt = reply.decode("utf-8", errors="replace") if isinstance(reply, bytes) else str(reply)
                    raise smtplib.SMTPAuthenticationError(code, f"XOAUTH2 authentication failed: {err_txt}")
            logger.info(f"Successfully authenticated via XOAUTH2 for {user}")
            return

        # -------------------------------------------------------------
        # 2. Standard Password / App Password Authentication
        # -------------------------------------------------------------
        if user and password:
            s.login(user, password)
            logger.info(f"Successfully authenticated via SMTP login for {user}")

    @classmethod
    def send_test_email(cls, notif_cfg: NotificationConfig) -> Tuple[bool, str]:
        """Dispatches an instant test message to verify mail delivery."""
        creds = cls.get_smtp_credentials(notif_cfg)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        from_email = creds["from_addr"] or user
        to_addrs = notif_cfg.to_addresses

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured. Use Auto-Import or enter SMTP details below."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = "[Multi-Report] SMTP Test Notification"
            msg["From"] = f"{creds.get('from_name', 'Storage Monitor')} <{from_email}>"
            msg["To"] = ", ".join(to_addrs)

            auth_mode = "OAuth 2.0 (XOAUTH2)" if creds.get("oauth", {}).get("client_id") else "Password / App Password"

            html_body = f"""
            <html>
            <body style="font-family: sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
                <div style="max-width: 600px; margin: 0 auto; background: white; border: 1px solid #cbd5e1; border-radius: 8px; padding: 24px;">
                    <h2 style="color: #0284c7; margin-top: 0;">Multi-Report Test Email</h2>
                    <p>This notification confirms that email delivery from your TrueNAS storage container is operational.</p>
                    <table style="width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 14px;">
                        <tr><td style="padding: 6px; font-weight: bold;">Authentication Mode:</td><td style="padding: 6px;">{auth_mode}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Configuration Source:</td><td style="padding: 6px;">{creds['source']}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">SMTP Server:</td><td style="padding: 6px;">{server_host}:{port}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Security Protocol:</td><td style="padding: 6px;">{security}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Sender Address:</td><td style="padding: 6px;">{from_email}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Recipients:</td><td style="padding: 6px;">{', '.join(to_addrs)}</td></tr>
                    </table>
                    <p style="margin-top: 20px; font-size: 12px; color: #64748b;">Dispatched by Multi-Report Native Engine</p>
                </div>
            </body>
            </html>
            """
            msg.attach(MIMEText(html_body, "html"))

            if security == "SSL" or port == 465:
                with smtplib.SMTP_SSL(server_host, port, timeout=15) as s:
                    cls._authenticate_smtp(s, creds)
                    s.sendmail(from_email, to_addrs, msg.as_string())
            else:
                with smtplib.SMTP(server_host, port, timeout=15) as s:
                    if security == "TLS" or port == 587:
                        s.starttls()
                    cls._authenticate_smtp(s, creds)
                    s.sendmail(from_email, to_addrs, msg.as_string())

            logger.info(f"Test email successfully sent to {to_addrs}")
            return True, f"Test email successfully delivered to {', '.join(to_addrs)}!"

        except smtplib.SMTPAuthenticationError as auth_err:
            return False, f"Authentication Error ({auth_err.smtp_code}): {auth_err.smtp_error}"
        except Exception as e:
            logger.error(f"Failed to send test email: {e}")
            return False, f"SMTP Error: {e}"

    @classmethod
    def send_report_email(cls, notif_cfg: NotificationConfig, subject: str, html_body: str) -> Tuple[bool, str]:
        """Dispatches the compiled HTML storage report."""
        creds = cls.get_smtp_credentials(notif_cfg)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        from_email = creds["from_addr"] or user
        to_addrs = notif_cfg.to_addresses

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"{creds.get('from_name', 'Storage Monitor')} <{from_email}>"
            msg["To"] = ", ".join(to_addrs)
            msg.attach(MIMEText(html_body, "html"))

            if security == "SSL" or port == 465:
                with smtplib.SMTP_SSL(server_host, port, timeout=25) as s:
                    cls._authenticate_smtp(s, creds)
                    s.sendmail(from_email, to_addrs, msg.as_string())
            else:
                with smtplib.SMTP(server_host, port, timeout=25) as s:
                    if security == "TLS" or port == 587:
                        s.starttls()
                    cls._authenticate_smtp(s, creds)
                    s.sendmail(from_email, to_addrs, msg.as_string())

            logger.info(f"Report email successfully delivered to {to_addrs}")
            return True, f"Report emailed to {', '.join(to_addrs)}"

        except Exception as e:
            logger.error(f"Failed to send report email: {e}")
            return False, f"SMTP Error: {e}"
