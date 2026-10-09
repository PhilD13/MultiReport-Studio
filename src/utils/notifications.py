import os
import json
import smtplib
import logging
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Tuple, Dict, Any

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


MAIL_CONFIG_PATH = _get_mail_config_path()


class EmailNotifier:
    """Direct Python SMTP dispatcher for testing and system alerts."""

    @classmethod
    def _get_smtp_credentials(cls, notif_cfg: NotificationConfig) -> Dict[str, Any]:
        """Reads credentials from TrueNAS exported mail_config.json or master config."""
        mail_file = _get_mail_config_path()
        if mail_file.exists():
            try:
                with open(mail_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return {
                        "server": data.get("outgoingserver", ""),
                        "port": int(data.get("port", 465)),
                        "security": data.get("security", "SSL"),
                        "user": data.get("user", ""),
                        "password": data.get("pass", ""),
                        "from_addr": data.get("fromemail", notif_cfg.from_address),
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
        }

    @classmethod
    def send_test_email(cls, notif_cfg: NotificationConfig) -> Tuple[bool, str]:
        """Dispatches an instant test message to verify mail delivery."""
        creds = cls._get_smtp_credentials(notif_cfg)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        password = creds["password"]
        from_email = creds["from_addr"] or user

        to_addrs = notif_cfg.to_addresses
        if not to_addrs:
            return False, "No recipient email address configured."

        if not server_host:
            return False, "No outgoing SMTP server configured. Export via 'midclt call mail.config > config/user/mail_config.json'."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = "[Multi-Report] SMTP Test Notification"
            msg["From"] = f"TrueNAS Storage Monitor <{from_email}>"
            msg["To"] = ", ".join(to_addrs)

            html_body = f"""
            <html>
            <body style="font-family: sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
                <div style="max-width: 600px; margin: 0 auto; background: white; border: 1px solid #cbd5e1; border-radius: 8px; padding: 24px;">
                    <h2 style="color: #0284c7; margin-top: 0;">Multi-Report Test Email</h2>
                    <p>This is a test notification confirming that email delivery from your TrueNAS storage container is fully operational.</p>
                    <table style="width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 14px;">
                        <tr><td style="padding: 6px; font-weight: bold;">SMTP Server:</td><td style="padding: 6px;">{server_host}:{port}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Security:</td><td style="padding: 6px;">{security}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Sender:</td><td style="padding: 6px;">{from_email}</td></tr>
                        <tr><td style="padding: 6px; font-weight: bold;">Recipients:</td><td style="padding: 6px;">{', '.join(to_addrs)}</td></tr>
                    </table>
                    <p style="margin-top: 20px; font-size: 12px; color: #64748b;">Dispatched by multireport-gui v5.0 Native</p>
                </div>
            </body>
            </html>
            """
            msg.attach(MIMEText(html_body, "html"))

            if security == "SSL" or port == 465:
                with smtplib.SMTP_SSL(server_host, port, timeout=15) as s:
                    if user and password:
                        s.login(user, password)
                    s.sendmail(from_email, to_addrs, msg.as_string())
            else:
                with smtplib.SMTP(server_host, port, timeout=15) as s:
                    if security == "TLS" or port == 587:
                        s.starttls()
                    if user and password:
                        s.login(user, password)
                    s.sendmail(from_email, to_addrs, msg.as_string())

            logger.info(f"Test email successfully sent to {to_addrs}")
            return True, f"Test email sent to {', '.join(to_addrs)}!"

        except Exception as e:
            logger.error(f"Failed to send test email: {e}")
            return False, f"SMTP Error: {e}"

    @classmethod
    def send_report_email(cls, notif_cfg: NotificationConfig, subject: str, html_body: str) -> Tuple[bool, str]:
        """Dispatches the compiled HTML storage report using TrueNAS SMTP settings."""
        creds = cls._get_smtp_credentials(notif_cfg)
        server_host = creds["server"]
        port = creds["port"]
        security = creds["security"]
        user = creds["user"]
        password = creds["password"]
        from_email = creds["from_addr"] or user
        to_addrs = notif_cfg.to_addresses

        if not to_addrs:
            return False, "No recipient email address configured."
        if not server_host:
            return False, "No outgoing SMTP server configured in /config/user/mail_config.json."

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"TrueNAS Storage Monitor <{from_email}>"
            msg["To"] = ", ".join(to_addrs)
            msg.attach(MIMEText(html_body, "html"))

            if security == "SSL" or port == 465:
                with smtplib.SMTP_SSL(server_host, port, timeout=25) as s:
                    if user and password:
                        s.login(user, password)
                    s.sendmail(from_email, to_addrs, msg.as_string())
            else:
                with smtplib.SMTP(server_host, port, timeout=25) as s:
                    if security == "TLS" or port == 587:
                        s.starttls()
                    if user and password:
                        s.login(user, password)
                    s.sendmail(from_email, to_addrs, msg.as_string())

            logger.info(f"Report email successfully delivered to {to_addrs}")
            return True, f"Report emailed to {', '.join(to_addrs)}"

        except Exception as e:
            logger.error(f"Failed to send report email: {e}")
            return False, f"SMTP Error: {e}"
