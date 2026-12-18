import html
import smtplib
import ssl
import uuid
from datetime import datetime
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any
from urllib.parse import quote

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import ExternalProviderException
from app.core.logging import get_logger
from app.utils.time import format_datetime_display, utc_after

logger = get_logger(__name__)


class EmailService:
    """Transactional email sender using TLS-secured SMTP (Gmail App Password) with Celery support."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def build_verification_email(
        self, *, name: str, token: str, expires_at: datetime | None = None
    ) -> tuple[str, str, str]:
        frontend_ok, issue = self.settings.validate_frontend_url()
        if not frontend_ok:
            raise ValueError(issue or "Invalid FRONTEND_URL configuration.")

        safe_name = html.escape(name)
        safe_app = html.escape(self.settings.APP_NAME)
        base_url = self.settings.FRONTEND_URL.strip().rstrip("/")
        verify_url = f"{base_url}/verify-email?token={quote(token, safe='')}"
        safe_url = html.escape(verify_url, quote=True)
        exp_dt = expires_at or utc_after(minutes=self.settings.EMAIL_VERIFICATION_EXPIRE_MINUTES)
        exp_ist = format_datetime_display(exp_dt)
        subject = f"Verify your email address — {self.settings.APP_NAME}"
        html_body = (
            '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,sans-serif;'
            'max-width:600px;margin:0 auto;padding:32px 24px;background:#f9fafb;">'
            '<div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;padding:32px;">'
            f'<h1 style="margin:0 0 16px;font-size:22px;color:#111827;">Welcome to {safe_app}!</h1>'
            f'<p style="margin:0 0 12px;font-size:15px;line-height:1.6;color:#111827;">Hi {safe_name},</p>'
            '<p style="margin:0 0 24px;font-size:15px;line-height:1.6;color:#374151;">'
            "Thank you for creating your account. Please verify your email address to unlock "
            "social media account connections, content creation and publishing features.</p>"
            '<p style="margin:28px 0;">'
            f'<a href="{safe_url}" '
            'style="display:inline-block;background-color:#2563eb;color:#ffffff;'
            'font-size:15px;font-weight:600;text-decoration:none;padding:12px 28px;'
            'border-radius:8px;">Verify Email Address</a>'
            "</p>"
            '<p style="margin:0 0 12px;font-size:13px;color:#6b7280;">'
            f"This verification link expires in {self.settings.EMAIL_VERIFICATION_EXPIRE_MINUTES} "
            f"minutes ({html.escape(exp_ist)}).</p>"
            '<p style="margin:0 0 12px;font-size:13px;color:#6b7280;">'
            "If the button above does not work, copy and paste this link into your browser:<br />"
            f'<a href="{safe_url}" style="color:#2563eb;word-break:break-all;">{safe_url}</a></p>'
            '<hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 16px;" />'
            '<p style="margin:0;font-size:12px;color:#9ca3af;">'
            "If you did not create this account, you can safely ignore this email."
            "</p></div></div>"
        )
        text_body = (
            f"Welcome to {self.settings.APP_NAME}!\n\n"
            f"Hi {name},\n\n"
            "Thank you for creating your account. Please verify your email address to unlock "
            "social media account connections, content creation and publishing features.\n\n"
            f"Verify Email Address: {verify_url}\n\n"
            f"This verification link expires in {self.settings.EMAIL_VERIFICATION_EXPIRE_MINUTES} "
            f"minutes ({exp_ist}).\n\n"
            "If you did not create this account, you can safely ignore this email.\n"
        )
        return subject, html_body, text_body

    def _render_branded_email(
        self,
        *,
        badge: str,
        heading: str,
        greeting: str,
        intro: str,
        body_html: str,
        footer_note: str,
    ) -> str:
        safe_app = html.escape(self.settings.APP_NAME)
        safe_badge = html.escape(badge)
        safe_heading = html.escape(heading)
        safe_greeting = html.escape(greeting)
        safe_intro = html.escape(intro)
        safe_footer = html.escape(footer_note)
        return (
            '<!DOCTYPE html><html lang="en"><body style="margin:0;padding:0;background:#F5F1E8;">'
            '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,sans-serif;'
            'max-width:600px;margin:0 auto;padding:32px 20px;background:#F5F1E8;">'
            '<div style="background:#FFFFFF;border:1px solid #E2DDD2;border-radius:16px;overflow:hidden;">'
            '<div style="background:#1B1B1B;padding:18px 28px;display:flex;align-items:center;">'
            f'<span style="font-size:16px;font-weight:800;letter-spacing:0.06em;color:#F5F1E8;text-transform:uppercase;">{safe_app}</span>'
            f'<span style="margin-left:auto;display:inline-block;background:#7FB23A;color:#1B1B1B;font-size:11px;font-weight:700;padding:4px 10px;border-radius:999px;">{safe_badge}</span>'
            "</div>"
            '<div style="padding:28px;">'
            f'<h1 style="margin:0 0 14px;font-size:21px;line-height:1.3;color:#1B1B1B;">{safe_heading}</h1>'
            f'<p style="margin:0 0 12px;font-size:15px;line-height:1.6;color:#1B1B1B;">{safe_greeting}</p>'
            f'<p style="margin:0 0 20px;font-size:15px;line-height:1.6;color:#3F3F46;">{safe_intro}</p>'
            f"{body_html}"
            '<hr style="border:none;border-top:1px solid #E5E7EB;margin:24px 0 16px;" />'
            f'<p style="margin:0;font-size:12px;line-height:1.5;color:#6B7280;">{safe_footer}</p>'
            "</div></div>"
            f'<p style="margin:14px 0 0;text-align:center;font-size:11px;color:#71717A;">'
            f"Security notification from {safe_app}. Never reply with passwords or verification codes.</p>"
            "</div></body></html>"
        )

    def _build_otp_email(
        self,
        *,
        name: str,
        otp: str,
        expires_at: datetime,
        subject: str,
        badge: str,
        heading: str,
        intro: str,
        unexpected_instruction: str,
    ) -> tuple[str, str, str]:
        exp_ist = format_datetime_display(expires_at)
        safe_otp = html.escape(otp)
        safe_exp_ist = html.escape(exp_ist)
        body_html = (
            '<div style="margin:22px 0;padding:20px;border-radius:12px;background:#F7FAF2;'
            'border:1px solid #C5DF9B;text-align:center;">'
            '<p style="margin:0 0 8px;font-size:11px;font-weight:700;letter-spacing:0.1em;'
            'color:#4A6B2A;text-transform:uppercase;">6-Digit Verification Code</p>'
            f'<p style="margin:0;font-family:\'SFMono-Regular\',Consolas,\'Liberation Mono\',Menlo,monospace;'
            f'font-size:34px;font-weight:800;letter-spacing:0.28em;color:#1B1B1B;">{safe_otp}</p>'
            "</div>"
            '<p style="margin:0 0 12px;font-size:13px;line-height:1.6;color:#3F3F46;">'
            f"<strong>Expires in {self.settings.OTP_EXPIRE_MINUTES} minutes</strong> ({safe_exp_ist}). "
            "This code is single-use and allows up to 5 verification attempts.</p>"
            '<div style="margin:16px 0 0;padding:12px 14px;border-radius:10px;background:#FEF2F2;'
            'border:1px solid #FECACA;">'
            '<p style="margin:0;font-size:12px;line-height:1.5;color:#991B1B;">'
            "<strong>Security warning:</strong> Never share this verification code with anyone. "
            f"{html.escape(self.settings.APP_NAME)} support will never ask for your code.</p>"
            "</div>"
        )
        html_body = self._render_branded_email(
            badge=badge,
            heading=heading,
            greeting=f"Hi {name},",
            intro=intro,
            body_html=body_html,
            footer_note=unexpected_instruction,
        )
        text_body = (
            f"{self.settings.APP_NAME} — {heading}\n\n"
            f"Hi {name},\n\n"
            f"{intro}\n\n"
            f"Your 6-digit verification code: {otp}\n\n"
            f"This code expires in {self.settings.OTP_EXPIRE_MINUTES} minutes ({exp_ist}) "
            "and can only be used once.\n\n"
            f"Security warning: Never share this verification code with anyone. "
            f"{self.settings.APP_NAME} will never ask for it.\n\n"
            f"{unexpected_instruction}\n"
        )
        return subject, html_body, text_body

    def build_password_reset_otp_email(
        self, *, name: str, otp: str, expires_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_otp_email(
            name=name,
            otp=otp,
            expires_at=expires_at,
            subject=f"Password Reset Verification Code — {self.settings.APP_NAME}",
            badge="Password Reset",
            heading="Reset your SocialSphere password",
            intro="We received a request to reset your password. Enter the verification code below to continue:",
            unexpected_instruction=(
                "If you did not request a password reset, you can safely ignore this email. "
                "Your password will remain unchanged."
            ),
        )

    def build_login_2fa_otp_email(
        self, *, name: str, otp: str, expires_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_otp_email(
            name=name,
            otp=otp,
            expires_at=expires_at,
            subject=f"Your Login Verification Code — {self.settings.APP_NAME}",
            badge="2-Step Verification",
            heading="Verify your sign-in",
            intro="Use the 6-digit verification code below to complete signing in to your SocialSphere account:",
            unexpected_instruction=(
                "If you did not try to sign in, someone may know your password. "
                "Reset your password immediately and review your active sessions in Settings."
            ),
        )

    def build_enable_2fa_otp_email(
        self, *, name: str, otp: str, expires_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_otp_email(
            name=name,
            otp=otp,
            expires_at=expires_at,
            subject=f"Confirm Enabling Two-Step Verification — {self.settings.APP_NAME}",
            badge="Security Setup",
            heading="Enable Two-Step Verification",
            intro="Enter the verification code below to turn on email Two-Step Verification for your account:",
            unexpected_instruction=(
                "If you did not request to enable Two-Step Verification, ignore this email, "
                "change your password, and revoke unfamiliar sessions."
            ),
        )

    def build_disable_2fa_otp_email(
        self, *, name: str, otp: str, expires_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_otp_email(
            name=name,
            otp=otp,
            expires_at=expires_at,
            subject=f"Confirm Disabling Two-Step Verification — {self.settings.APP_NAME}",
            badge="Security Alert",
            heading="Disable Two-Step Verification",
            intro="Enter the verification code below to confirm turning off Two-Step Verification on your account:",
            unexpected_instruction=(
                "If you did not request to disable Two-Step Verification, do not share this code "
                "and secure your account immediately."
            ),
        )

    def _build_security_alert_email(
        self,
        *,
        name: str,
        subject: str,
        badge: str,
        heading: str,
        intro: str,
        detail: str,
        changed_at: datetime,
        unexpected_instruction: str,
    ) -> tuple[str, str, str]:
        when_ist = format_datetime_display(changed_at)
        body_html = (
            '<div style="margin:18px 0;padding:16px;border-radius:12px;background:#F9FAFB;'
            'border:1px solid #E5E7EB;">'
            f'<p style="margin:0 0 6px;font-size:14px;font-weight:600;color:#1B1B1B;">{html.escape(detail)}</p>'
            f'<p style="margin:0;font-size:12px;color:#6B7280;">Timestamp: {html.escape(when_ist)}</p>'
            "</div>"
        )
        html_body = self._render_branded_email(
            badge=badge,
            heading=heading,
            greeting=f"Hi {name},",
            intro=intro,
            body_html=body_html,
            footer_note=unexpected_instruction,
        )
        text_body = (
            f"{self.settings.APP_NAME} — {heading}\n\n"
            f"Hi {name},\n\n"
            f"{intro}\n\n"
            f"{detail}\n"
            f"Timestamp: {when_ist}\n\n"
            f"{unexpected_instruction}\n"
        )
        return subject, html_body, text_body

    def build_password_changed_email(
        self, *, name: str, changed_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_security_alert_email(
            name=name,
            subject=f"Your Password Was Changed — {self.settings.APP_NAME}",
            badge="Security Update",
            heading="Password changed successfully",
            intro="Your SocialSphere account password has been updated and all previous login sessions were signed out.",
            detail="Action: Password reset completed",
            changed_at=changed_at,
            unexpected_instruction=(
                "If you did not make this change, contact support immediately and secure your email account."
            ),
        )

    def build_2fa_enabled_email(
        self, *, name: str, changed_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_security_alert_email(
            name=name,
            subject=f"Two-Step Verification Enabled — {self.settings.APP_NAME}",
            badge="2FA Enabled",
            heading="Two-Step Verification is now active",
            intro="You have enabled email-based Two-Step Verification on your SocialSphere account.",
            detail="Method: Email 6-digit verification code during login",
            changed_at=changed_at,
            unexpected_instruction=(
                "If you did not authorize this change, sign in and review your security settings immediately."
            ),
        )

    def build_2fa_disabled_email(
        self, *, name: str, changed_at: datetime
    ) -> tuple[str, str, str]:
        return self._build_security_alert_email(
            name=name,
            subject=f"Two-Step Verification Disabled — {self.settings.APP_NAME}",
            badge="2FA Disabled",
            heading="Two-Step Verification has been turned off",
            intro="Email-based Two-Step Verification was disabled for your SocialSphere account.",
            detail="Status: Two-Step Verification disabled",
            changed_at=changed_at,
            unexpected_instruction=(
                "If you did not make this change, reset your password immediately and re-enable Two-Step Verification."
            ),
        )

    def build_password_reset_email(
        self, *, name: str, token: str, expires_at: datetime | None = None
    ) -> tuple[str, str, str]:
        safe_name = html.escape(name)
        reset_url = (
            f"{self.settings.FRONTEND_URL.strip().rstrip('/')}"
            f"/reset-password?token={quote(token, safe='')}"
        )
        exp_dt = expires_at or utc_after(minutes=self.settings.PASSWORD_RESET_EXPIRE_MINUTES)
        exp_ist = format_datetime_display(exp_dt)
        subject = f"Reset your {self.settings.APP_NAME} password"
        html_body = (
            f"<p>Hi {safe_name},</p>"
            "<p>We received a request to reset your password.</p>"
            f'<p><a href="{html.escape(reset_url, quote=True)}">Reset Password</a></p>'
            f"<p>This link expires in {self.settings.PASSWORD_RESET_EXPIRE_MINUTES} minutes ({html.escape(exp_ist)}).</p>"
            "<p>If you did not request this, you can safely ignore this message.</p>"
        )
        text_body = (
            f"Hi {name},\n\n"
            f"Reset your password here:\n{reset_url}\n\n"
            f"This link expires in {self.settings.PASSWORD_RESET_EXPIRE_MINUTES} minutes ({exp_ist}).\n"
        )
        return subject, html_body, text_body

    def _normalized_smtp_password(self) -> str:
        raw = self.settings.SMTP_PASSWORD.strip()
        if "gmail" in self.settings.SMTP_HOST.lower():
            return raw.replace(" ", "")
        return raw

    def send_email_sync(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> dict[str, Any]:
        """Deliver a transactional email synchronously over TLS-secured SMTP."""
        if not self.settings.email_configured:
            logger.info(
                "email_delivery_skipped_unconfigured",
                provider=self.settings.EMAIL_PROVIDER,
                subject=subject,
            )
            return {"delivered": False, "status": "unconfigured"}

        provider = self.settings.EMAIL_PROVIDER.lower().strip()
        if provider != "smtp":
            return {"delivered": False, "status": "unsupported_provider"}

        from_addr = self.settings.EMAIL_FROM.strip()
        from_name = (self.settings.EMAIL_FROM_NAME or self.settings.APP_NAME).strip()
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{from_name} <{from_addr}>"
        msg["To"] = to_email.strip()
        msg["Message-ID"] = make_msgid(domain=from_addr.split("@")[-1] if "@" in from_addr else None)
        msg["X-Entity-Ref-ID"] = uuid.uuid4().hex
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")

        host = self.settings.SMTP_HOST.strip()
        port = int(self.settings.SMTP_PORT)
        username = self.settings.SMTP_USERNAME.strip()
        password = self._normalized_smtp_password()
        ssl_context = ssl.create_default_context()

        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, context=ssl_context, timeout=15) as server:
                    server.ehlo()
                    server.login(username, password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=15) as server:
                    server.ehlo()
                    if self.settings.SMTP_USE_TLS:
                        server.starttls(context=ssl_context)
                        server.ehlo()
                    server.login(username, password)
                    server.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            logger.error("smtp_authentication_failed", host=host, port=port)
            raise ExternalProviderException(
                message=(
                    "Email delivery failed due to SMTP authentication error. "
                    "Verify SMTP_USERNAME and Gmail App Password."
                ),
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc
        except (smtplib.SMTPConnectError, TimeoutError, OSError) as exc:
            logger.error("smtp_connection_failed", host=host, port=port, error=type(exc).__name__)
            raise ExternalProviderException(
                message="Failed to connect to the SMTP mail server. Check network and SMTP host/port.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc
        except smtplib.SMTPException as exc:
            logger.error("smtp_delivery_failed", host=host, error=type(exc).__name__)
            raise ExternalProviderException(
                message="Email delivery failed while communicating with the SMTP server.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc

        logger.info("email_delivered_smtp", host=host, subject=subject)
        return {
            "delivered": True,
            "provider": "smtp",
            "host": host,
        }

    def enqueue_email(
        self,
        *,
        to_email: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> str | None:
        """Dispatch email via Celery when workers are eager/online; fallback to direct SMTP in dev."""
        from app.workers.celery_app import celery_app
        from app.workers.email_tasks import send_email_task

        if self.settings.is_test or self.settings.CELERY_TASK_ALWAYS_EAGER:
            try:
                res = send_email_task.delay(
                    to_email=to_email,
                    subject=subject,
                    html_body=html_body,
                    text_body=text_body,
                )
                return str(res.id)
            except Exception as exc:
                logger.warning("email_celery_enqueue_failed", error=type(exc).__name__)
                return None

        # Check quickly whether a Celery worker is active before deferring to the queue
        worker_online = False
        try:
            replies = celery_app.control.ping(timeout=0.35)
            worker_online = bool(replies)
        except Exception:
            worker_online = False

        if worker_online:
            try:
                res = send_email_task.delay(
                    to_email=to_email,
                    subject=subject,
                    html_body=html_body,
                    text_body=text_body,
                )
                return str(res.id)
            except Exception as exc:
                logger.warning("email_celery_enqueue_failed", error=type(exc).__name__)

        outcome = self.send_email_sync(
            to_email=to_email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
        return "smtp-direct" if outcome.get("delivered") else None
