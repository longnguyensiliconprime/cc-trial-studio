import logging

from django.core.mail import send_mail

log = logging.getLogger(__name__)


def send(to: str, subject: str, body: str) -> None:
    """Send one plain-text email over SMTP. Callers send after their transaction commits."""
    send_mail(subject, body, None, [to], fail_silently=False)
    log.info("email sent to=%s subject=%s", to, subject)


def send_quietly(to: str, subject: str, body: str) -> None:
    """For emails triggered by a request: a mail outage must not fail the user's action."""
    try:
        send(to, subject, body)
    except Exception:  # noqa: BLE001
        log.exception("email failed to=%s subject=%s", to, subject)
