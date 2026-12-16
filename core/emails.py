import logging

from django.core.mail import EmailMessage

log = logging.getLogger(__name__)


# (filename, content, mimetype), as for django.core.mail.EmailMessage.attach().
Attachment = tuple[str, bytes | str, str]


def send(to: str, subject: str, body: str, attachments: list[Attachment] | None = None) -> None:
    """Send one plain-text email (with optional attachments) over SMTP. Callers send after their transaction commits."""
    EmailMessage(subject, body, None, [to], attachments=attachments or None).send(fail_silently=False)
    log.info("email sent to=%s subject=%s", to, subject)


def send_quietly(to: str, subject: str, body: str, attachments: list[Attachment] | None = None) -> None:
    """For emails triggered by a request: a mail outage must not fail the user's action."""
    try:
        send(to, subject, body, attachments)
    except Exception:  # noqa: BLE001
        log.exception("email failed to=%s subject=%s", to, subject)
