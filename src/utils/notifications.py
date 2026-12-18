"""
src/utils/notifications.py
Handles TrueNAS middlewared mail auto-discovery, manual SMTP & OAuth 2.0 configuration,
SASL XOAUTH2 token exchange, and direct email delivery.
Standardized for MultiReport Studio with dynamic source attribution and two-way config synchronization.
Uses RFC-compliant email.utils.formataddr to prevent ill-formed From address DKIM failures.
"""

import os
import json
import base64
import smtplib
import subprocess
import shutil
import logging
import html
from datetime import datetime
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from typing import Tuple, Dict, Any
import requests

from src.config.models import NotificationConfig

logger = logging.getLogger("multireport.notifications")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _get_mail_config_path() -> Path:
    """
    Resolves the persistent mail configuration file under /config/user/mail_config.json.
    Automatically migrates any legacy root /config/mail_config.json to prevent duplicate ghost files.
    """
    if Path("/config").exists() and os.access("/config", os.W_OK):
        user_file = Path("/config/user/mail_config.json")
        legacy_root_file = Path("/config/mail_config.json")
    else:
        user_file = PROJECT_ROOT / "config" / "user" / "mail_config.json"
        legacy_root_file = PROJECT_ROOT / "config" / "mail_config.json"

    # Migrate legacy root file into /config/user/ if present
    if not user_file.exists() and legacy_root_file.exists():
        user_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy(str(legacy_root_file), str(user_file))
            legacy_root_file.unlink(missing_ok=True)
            logger.info(f"Migrated legacy {legacy_root_file} to {user_file}")
        except Exception as e:
            logger.warning(f"Could not migrate legacy mail config: {e}")

    return user_file


class EmailNotifier:
    """Direct Python SMTP dispatcher supporting standard passwords and XOAUTH2."""

    @classmethod
    def auto_discover_truenas_mail(cls) -> Tuple[bool, str, Dict[str, Any]]:
        """
        Attempts to discover mail configuration:
        1. Reads existing /config/user/mail_config.json if already present.
        2. Probes TrueNAS host middlewared API via nsenter (requires pid: host).
        """
        # Step 1: Check existing persistent user file
        mail_file = _get_mail_config_path()
        if mail_file.exists():
            try:
                with open(mail_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    server = data.get("outgoingserver") or data.get("server")
                    if server:
                        source_label = data.get("source", f"Saved File ({mail_file.name})")
                        return True, f"Loaded settings ({source_label}) for {server}:{data.get('port', 587)}", data
            except Exception as e:
                logger.debug(f"Could not parse existing {mail_file}: {e}")

        # Step 2: Query TrueNAS host middleware via nsenter
        nsenter_bin = shutil.which("nsenter")
        if nsenter_bin and Path("/etc/version").exists():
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
                        data["source"] = "TrueNAS middlewared (Auto-Imported)"
                        cls.save_mail_config(data)
                        return True, f"Imported TrueNAS host settings for {server}:{data.get('port', 587)}", data
            except Exception as e:
                logger.debug(f"nsenter midclt attempt failed: {e}")

        return False, "No active TrueNAS middlewared socket or saved mail_config.json detected. Please configure SMTP credentials below.", {}

    @classmethod
    def save_mail_config(cls, data: Dict[str, Any]) -> bool:
        """Saves SMTP/OAuth credentials to config/user/mail_config.json atomically."""
        try:
            target = _get_mail_config_path()
            target.parent.mkdir(parents=True, exist_ok=True)

            if "source" not in data:
                data["source"] = "MultiReport Studio (/config/user/mail_config.json)"

            temp = target.with_suffix(".tmp")
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            try:
                temp.replace(target)
            except OSError:
                shutil.move(str(temp), str(target))
            return True
        except Exception as e:
            logger.error(f"Error saving mail config: {e}")
            return False

    @classmethod
    def get_smtp_credentials(
        cls,
        notif_cfg: NotificationConfig,
        host_name: str = "",
    ) -> Dict[str, Any]:
        """
        Resolves active SMTP credentials from /config/user/mail_config.json
        or master_config.json fallback with dynamic source attribution and host-branded sender name.
        Guarantees that a user-configured notif_cfg.from_address is not shadowed by a stale default.
        """
        default_from_name = f"MultiReport [{host_name}]" if host_name else "MultiReport Storage Monitor"
        mail_file = _get_mail_config_path()

        if mail_file.exists():
            try:
                with open(mail_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    server = data.get("outgoingserver") or data.get("server", "")
                    if server:
                        source = data.get("source")
                        if not source:
                            source = "MultiReport Studio (/config/user/mail_config.json)"

                        from_name = data.get("fromname") or default_from_name
                        from_email = (data.get("fromemail") or data.get("from_addr") or "").strip()

                        # Prevent stale "email@example.com" in mail_config.json from overriding user configuration
                        configured_from = (notif_cfg.from_address or "").strip()
                        if (not from_email or from_email == "email@example.com") and configured_from and configured_from != "email@example.com":
                            from_email = configured_from

                        return {
                            "server": server,
                            "port": int(data.get("port", 587)),
                            "security": data.get("security", "TLS"),
                            "user": data.get("user", ""),
                            "password": data.get("pass") or data.get("password", ""),
                            "from_addr": from_email or configured_from or "email@example.com",
                            "from_name": from_name,
                            "source": source,
                            "oauth": data.get("oauth", {}),
                            "smtp": data.get("smtp", True),
                        }
            except Exception as e:
                logger.warning(f"Could not read {mail_file}: {e}")

        # Fallback to master_config.json notifications settings
        return {
            "server": notif_cfg.smtp_server,
            "port": notif_cfg.smtp_port,
            "security": "SSL" if notif_cfg.smtp_port == 465 else "TLS",
            "user": notif_cfg.smtp_username,
            "password": notif_cfg.smtp_password,
            "from_addr": notif_cfg.from_address,
            "from_name": default_from_name,
            "source": "Application Settings (master_config.json)",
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

        # 1. XOAUTH2 Authentication Flow (Google / Microsoft 365)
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

        # 2. Standard Password / App Password Authentication
        if user and password:
            s.login(user, password)
            logger.info(f"Successfully authenticated via SMTP login for {user}")

    @classmethod
    def send_test_email(
        cls,
        notif_cfg: NotificationConfig,
        host_name: str = "",
    ) -> Tuple[bool, str]:
        """Dispatches an instant test message to verify mail delivery using RFC-compliant formataddr."""
        creds = cls.get_smtp_credentials(notif_cfg, host_name=host_name)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        from_email = (creds["from_addr"] or user or "").strip()
        from_name = (creds.get("from_name") or f"MultiReport [{host_name or 'Server'}]").strip()
        to_addrs = [a.strip() for a in notif_cfg.to_addresses if a.strip()]

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured. Please enter SMTP details below."
        if not from_email:
            return False, "No sender From Address configured."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"[MultiReport Studio] SMTP Test Notification ({host_name or 'Server'})"
            # Format From address compliant with RFC 5322 / RFC 6376 (handles special chars like '!')
            msg["From"] = formataddr((from_name, from_email))
            msg["To"] = ", ".join(to_addrs)

            auth_mode = "OAuth 2.0 (XOAUTH2)" if creds.get("oauth", {}).get("client_id") else "Password / App Password"

            html_body = f"""
            <html>
            <body style="font-family: sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
                <div style="max-width: 600px; margin: 0 auto; background: white; border: 1px solid #cbd5e1; border-radius: 8px; padding: 24px;">
                    <h2 style="color: #0284c7; margin-top: 0;">MultiReport Studio — Test Notification</h2>
                    <p>This notification confirms that outgoing mail delivery is operational.</p>
                    <table style="width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 14px;">
                        <tr><td style="padding: 6px; font-weight: bold;">Configuration Source:</td><td style="padding: 6px;">{creds['source']}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Authentication Mode:</td><td style="padding: 6px;">{auth_mode}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Outgoing SMTP Server:</td><td style="padding: 6px;">{server_host}:{port}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Security Protocol:</td><td style="padding: 6px;">{security}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Sender:</td><td style="padding: 6px;">{msg['From']}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Recipients:</td><td style="padding: 6px;">{', '.join(to_addrs)}</td></tr>
                    </table>
                    <p style="margin-top: 20px; font-size: 12px; color: #64748b;">Dispatched by MultiReport Studio Native Engine</p>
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

            logger.info(f"Test email successfully sent to {to_addrs} from {msg['From']}")
            return True, f"Test email successfully delivered to {', '.join(to_addrs)}!"

        except smtplib.SMTPAuthenticationError as auth_err:
            return False, f"Authentication Error ({auth_err.smtp_code}): {auth_err.smtp_error}"
        except Exception as e:
            logger.error(f"Failed to send test email: {e}")
            return False, f"SMTP Error: {e}"

    @classmethod
    def send_report_email(
        cls,
        notif_cfg: NotificationConfig,
        subject: str,
        html_body: str,
        host_name: str = "",
    ) -> Tuple[bool, str]:
        """Dispatches the compiled HTML storage report using RFC-compliant formataddr."""
        creds = cls.get_smtp_credentials(notif_cfg, host_name=host_name)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        from_email = (creds["from_addr"] or user or "").strip()
        from_name = (creds.get("from_name") or f"MultiReport [{host_name or 'Server'}]").strip()
        to_addrs = [a.strip() for a in notif_cfg.to_addresses if a.strip()]

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured."
        if not from_email:
            return False, "No sender From Address configured."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            # Format From address compliant with RFC 5322 / RFC 6376
            msg["From"] = formataddr((from_name, from_email))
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

            logger.info(f"Report email successfully delivered to {to_addrs} from {msg['From']}")
            return True, f"Report emailed to {', '.join(to_addrs)}"

        except Exception as e:
            logger.error(f"Failed to send report email: {e}")
            return False, f"SMTP Error: {e}"

    @classmethod
    def send_self_test_failure_email(
        cls,
        notif_cfg: NotificationConfig,
        host_name: str,
        device: str,
        serial: str,
        model: str,
        test_type: str,
        result: str,
    ) -> Tuple[bool, str]:
        """Sends a separate alert for a confirmed SMART self-test failure."""
        if not notif_cfg.email_enabled:
            return False, "Email delivery is disabled."
        if not notif_cfg.email_on_long_test_failure:
            return False, "Long SMART self-test failure emails are disabled."

        creds = cls.get_smtp_credentials(notif_cfg, host_name=host_name)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        from_email = (creds["from_addr"] or user or "").strip()
        from_name = (creds.get("from_name") or f"MultiReport [{host_name or 'Server'}]").strip()
        alert_recipient = notif_cfg.alert_email.strip()
        if alert_recipient and alert_recipient.casefold() != "email@example.com":
            to_addrs = [alert_recipient]
        else:
            to_addrs = [address.strip() for address in notif_cfg.to_addresses if address.strip()]

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured."
        if not from_email:
            return False, "No sender From Address configured."

        safe_host = html.escape(host_name or "Server")
        safe_device = html.escape(device)
        safe_serial = html.escape(serial or "—")
        safe_model = html.escape(model or "Unknown model")
        safe_test_type = html.escape(test_type.upper())
        safe_result = html.escape(result)
        subject = f"[SMART {test_type.upper()} TEST FAILED] {host_name or 'Server'}"
        body = f"""<!DOCTYPE html>
<html lang="en">
<body style="font-family: Arial, sans-serif; color: #0f172a;">
  <h2 style="color: #b91c1c;">SMART {safe_test_type} self-test failed</h2>
  <p>Host: <strong>{safe_host}</strong></p>
  <p>Drive: <strong>/dev/{safe_device}</strong> ({safe_model})</p>
  <p>Serial: <code>{safe_serial}</code></p>
  <p>Result: {safe_result}</p>
  <p>Observed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</body>
</html>"""

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = formataddr((from_name, from_email))
            msg["To"] = ", ".join(to_addrs)
            msg.attach(MIMEText(
                f"SMART {test_type.upper()} self-test failed on /dev/{device} "
                f"({model or 'Unknown model'}, serial {serial or '—'}).\n"
                f"Result: {result}\nHost: {host_name or 'Server'}",
                "plain",
            ))
            msg.attach(MIMEText(body, "html"))

            if security == "SSL" or port == 465:
                with smtplib.SMTP_SSL(server_host, port, timeout=25) as smtp:
                    cls._authenticate_smtp(smtp, creds)
                    smtp.sendmail(from_email, to_addrs, msg.as_string())
            else:
                with smtplib.SMTP(server_host, port, timeout=25) as smtp:
                    if security == "TLS" or port == 587:
                        smtp.starttls()
                    cls._authenticate_smtp(smtp, creds)
                    smtp.sendmail(from_email, to_addrs, msg.as_string())

            logger.info(f"SMART self-test failure alert sent to {to_addrs}")
            return True, f"SMART self-test failure alert sent to {', '.join(to_addrs)}."
        except smtplib.SMTPAuthenticationError as auth_err:
            return False, f"Authentication Error ({auth_err.smtp_code}): {auth_err.smtp_error}"
        except Exception as e:
            logger.error(f"Failed to send SMART self-test failure alert: {e}")
            return False, f"SMTP Error: {e}"
