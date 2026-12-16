"""Hand-written iCalendar (RFC 5545) output: CRLF line endings, lines folded at 75 octets, TEXT escaping, UTC times."""

from datetime import UTC, datetime

PRODID = "-//Studio//Studio Booking//VI"
LOCATION = "Studio"
CRLF = "\r\n"
MAX_OCTETS = 75


def uid_for(booking_id) -> str:
    """The event UID for a booking; the same in the feed and in the confirmation email attachment."""
    return f"booking-{booking_id}@studio.local"


def escape(text: str) -> str:
    """Escape a TEXT value: backslash, semicolon, comma and newlines."""
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")


def utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def fold(line: str) -> str:
    """Fold a content line into chunks of at most 75 octets (UTF-8), never splitting a character.

    Continuation lines start with one space, which counts toward their 75 octets.
    """
    out, current, size = [], "", 0
    for ch in line:
        n = len(ch.encode())
        if size + n > MAX_OCTETS:
            out.append(current)
            current, size = " ", 1
        current += ch
        size += n
    out.append(current)
    return CRLF.join(out)


def event_lines(booking, dtstamp: datetime) -> list[str]:
    cls = booking.studio_class
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid_for(booking.id)}",
        f"DTSTAMP:{utc(dtstamp)}",
        f"DTSTART:{utc(cls.starts_at)}",
        f"DTEND:{utc(cls.ends_at)}",
        f"SUMMARY:{escape(cls.title)}",
        f"LOCATION:{LOCATION}",
    ]
    if cls.instructor_id:
        lines.append(f"DESCRIPTION:{escape('Giảng viên: ' + cls.instructor.full_name)}")
    lines.append("END:VEVENT")
    return lines


def calendar(bookings, dtstamp: datetime, name: str | None = None, method: str | None = None) -> str:
    """A VCALENDAR with one VEVENT per booking, as a string ready to encode as UTF-8."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN"]
    if method:
        lines.append(f"METHOD:{method}")
    if name:
        lines.append(f"X-WR-CALNAME:{escape(name)}")
    for b in bookings:
        lines += event_lines(b, dtstamp)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + CRLF for line in lines)
