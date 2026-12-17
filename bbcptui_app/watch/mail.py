"""Reports about sent files by email."""

import smtplib
import socket
import ssl
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html import escape

from ..panel import format_size

# More than this makes mail that nobody reads and some servers refuse.
MOST_TRANSFERS, MOST_NAMES = 100, 50
FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
GREEN, RED, INK, DIM, LINE = "#1f7a4d", "#b3372f", "#1c2430", "#6b7684", "#e3e7ec"


def plural(number, what):
    return f"{number:,} {what}{'' if number == 1 else 's'}"


def duration(seconds):
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02} min {seconds:02} s" if hours else f"{minutes} min {seconds:02} s"


def clock(moment):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))


def speed(size, seconds):
    return f"{format_size(size / max(seconds, 0.001))}/s"


def clean(text):
    """Text that can be encoded. File names can hold bytes that are not text."""
    return text.encode("utf-8", "replace").decode()


def title(event):
    names = event["files"]
    return names[0][0] if len(names) == 1 else plural(len(names), "file")


def facts(event):
    return [("Size", format_size(event["size"])), ("Duration", duration(event["seconds"])),
            ("Average speed", "Continued after a break" if event.get("resumed") else speed(event["size"], event["seconds"])), ("Started", clock(event["started"])),
            ("Finished", clock(event["ended"])),
            ("Checked", "SHA-256 matches" if event["verified"] else "Checksums in transit")]


def subject(events):
    sent = [event for event in events if event["kind"] == "sent"]
    problems = [event for event in events if event["kind"] == "problem"]
    if not sent:
        return f"bbcp: {plural(len(problems), 'problem')} in {problems[0]['watch']}" if len(
            {event["watch"] for event in problems}) == 1 else f"bbcp: {plural(len(problems), 'problem')}"
    files = sum(len(event["files"]) for event in sent)
    what = sent[0]["files"][0][0] if files == 1 else plural(files, "file")
    done = "moved" if all(event["move"] for event in sent) else "copied" if not any(event["move"] for event in sent) else "sent"
    host = sent[0]["login"].rpartition("@")[2]
    place = f" to {host}" if len({event["login"] for event in sent}) == 1 else ""
    return f"bbcp: {what} {done}{place}" + (f", {plural(len(problems), 'problem')}" if problems else "")


def html(events):
    sent = [event for event in events if event["kind"] == "sent"]
    problems = [event for event in events if event["kind"] == "problem"]
    text = f"margin:0;{FONT};color:{INK};font-size:14px;line-height:20px"
    parts = []

    def stat(label, value, width=160, size=14):
        # These wrap on phones, which table cells do not.
        return (f'<div style="display:inline-block;width:{width}px;vertical-align:top;padding:12px 8px 0 0;{FONT}">'
                f'<div style="font-size:11px;line-height:16px;color:{DIM}">{escape(label)}</div><div style="font-size:{size}px;'
                f'line-height:{size + 7}px;color:{INK};font-weight:{600 if size > 14 else 400}">{escape(value)}</div></div>')

    def block(color, content):
        parts.append(f'<tr><td style="padding:0 24px 16px"><table role="presentation" width="100%" cellpadding="0" '
                     f'cellspacing="0" style="border:1px solid {LINE};border-left:4px solid {color};border-radius:6px">'
                     f'<tr><td style="padding:14px 16px">{content}</td></tr></table></td></tr>')

    for event in problems[:MOST_TRANSFERS]:
        block(RED, f'<p style="{text};font-weight:600;word-break:break-word">{escape(event["path"] or event["watch"])}</p>'
                   f'<p style="{text};color:{RED};padding-top:4px;word-break:break-word">{escape(event["message"])}</p>'
                   f'<p style="{text};font-size:12px;color:{DIM};padding-top:4px">{escape(event["watch"])} · {clock(event["time"])}</p>')
    for event in sent[:MOST_TRANSFERS]:
        rows = f'<div>{"".join(stat(*fact) for fact in facts(event))}</div>'
        names = ""
        if len(event["files"]) > 1:
            listed = "".join(
                f'<tr><td style="{text};font-size:13px;padding:4px 12px 4px 0;border-top:1px solid {LINE};'
                f'word-break:break-word">{escape(name)}</td><td align="right" style="{text};font-size:13px;color:{DIM};'
                f'padding:4px 0;border-top:1px solid {LINE};white-space:nowrap">{format_size(size)}</td></tr>'
                for name, size in event["files"][:MOST_NAMES])
            more = len(event["files"]) - MOST_NAMES
            listed += f'<tr><td style="{text};font-size:13px;color:{DIM};padding:4px 0">and {more:,} more</td></tr>' if more > 0 else ""
            names = f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:14px">{listed}</table>'
        block(GREEN, f'<p style="{text};font-size:15px;font-weight:600;word-break:break-word">{escape(title(event))}</p>'
                     f'<p style="{text};font-size:12px;color:{DIM};padding-top:2px;word-break:break-word">'
                     f'{"Moved" if event["move"] else "Copied"} from {escape(event["source"])}<br>'
                     f'to {escape(event["login"])}:{escape(event["target"])}</p>{rows}{names}')
    left = max(0, len(problems) - MOST_TRANSFERS) + max(0, len(sent) - MOST_TRANSFERS)
    if left:
        parts.append(f'<tr><td style="padding:0 24px 16px"><p style="{text};color:{DIM}">and {left:,} more entries</p></td></tr>')
    summary = ""
    if sent:
        files, size = sum(len(event["files"]) for event in sent), sum(event["size"] for event in sent)
        seconds = sum(event["seconds"] for event in sent)
        figures = (("Files", f"{files:,}"), ("Total size", format_size(size)), ("Transfer time", duration(seconds)),
                   ("Average speed", "–" if any(event.get("resumed") for event in sent) else speed(size, seconds)))
        summary = (f'<tr><td style="padding:10px 24px 20px">{"".join(stat(*figure, width=125, size=18) for figure in figures)}'
                   '</td></tr>')
    else:
        summary = '<tr><td style="height:24px"></td></tr>'
    color = GREEN if sent else RED
    heading = subject(events).removeprefix("bbcp: ")
    heading = heading[:1].upper() + heading[1:]
    return clean(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{escape(heading)}</title></head>
<body style="margin:0;padding:0;background:#f1f3f6">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f3f6"><tr>
<td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;background:#ffffff;border-radius:10px">
<tr><td style="background:{color};border-radius:10px 10px 0 0;padding:22px 24px">
<h1 style="margin:0;{FONT};font-size:20px;line-height:27px;font-weight:600;color:#ffffff;word-break:break-word">{escape(heading)}</h1></td></tr>
{summary}
{"".join(parts)}
<tr><td style="padding:4px 24px 24px"><p style="{text};font-size:12px;color:{DIM}">Sent by bbcp on {escape(socket.gethostname())}</p></td></tr>
</table></td></tr></table></body></html>
""")


def plain(events):
    lines = []
    for event in events[:MOST_TRANSFERS]:
        if event["kind"] == "problem":
            lines += [f"PROBLEM: {event['path'] or event['watch']}", f"  {event['message']}",
                      f"  {event['watch']}, {clock(event['time'])}", ""]
            continue
        lines += [title(event), f"  {'Moved' if event['move'] else 'Copied'} from {event['source']}",
                  f"  to {event['login']}:{event['target']}", *(f"  {label + ':':<15}{value}" for label, value in facts(event))]
        if len(event["files"]) > 1:
            lines += [f"    {name}  ({format_size(size)})" for name, size in event["files"][:MOST_NAMES]]
        lines.append("")
    if len(events) > MOST_TRANSFERS:
        lines.append(f"and {len(events) - MOST_TRANSFERS:,} more entries")
    return clean("\n".join(lines) + f"\nSent by bbcp on {socket.gethostname()}\n")


def message(mail, events):
    result = EmailMessage()
    # Names can hold line breaks, which would end the header.
    result["Subject"] = clean("".join(letter if letter.isprintable() else " " for letter in subject(events))[:200])
    result["From"], result["To"] = f"bbcp <{mail.sender}>", ", ".join(mail.to)
    result["Date"] = formatdate(localtime=True)
    result["Message-ID"] = make_msgid(domain=mail.sender.rpartition("@")[2])
    # Keeps answering machines quiet.
    result["Auto-Submitted"] = "auto-generated"
    result.set_content(plain(events))
    result.add_alternative(html(events), subtype="html")
    return result


def example():
    """What a test mail shows."""
    now = time.time()
    return [{"kind": "sent", "watch": "Test", "move": False, "login": "you@server.example", "source": "~/Outbox",
             "target": "/srv/incoming", "files": [["This is a test.mkv", 734003200]], "size": 734003200, "seconds": 41.2,
             "started": now - 41.2, "ended": now, "verified": True}]


def trusted():
    """Check certificates, also in the Mac app, whose Python has none of its own."""
    context = ssl.create_default_context()
    if getattr(sys, "frozen", False):
        import certifi

        context.load_verify_locations(certifi.where())
    return context


def send(mail, events):
    """Send a report. Raises OSError with an explanation."""
    context = trusted()
    try:
        options = {"timeout": 30, "local_hostname": None}
        if mail.security == "TLS":
            server = smtplib.SMTP_SSL(mail.server, mail.actual_port, context=context, **options)
        else:
            server = smtplib.SMTP(mail.server, mail.actual_port, **options)
        with server:
            if mail.security == "STARTTLS":
                # This raises an error if the server does not offer it, so
                # nothing is ever sent without protection.
                server.starttls(context=context)
            if mail.user:
                server.login(mail.user, mail.secret())
            server.send_message(message(mail, events), mail.sender, list(mail.to))
    except ssl.SSLCertVerificationError as error:
        raise OSError(f"The certificate of {mail.server} is not valid: {error.verify_message}") from error
    except ssl.SSLError as error:
        hint = " Port 465 usually needs TLS, and 587 needs STARTTLS." if mail.security != "None" else ""
        raise OSError(f"No secure connection to {mail.server}:{mail.actual_port}: {error.reason}.{hint}") from error
    except smtplib.SMTPAuthenticationError as error:
        raise OSError(f"The mail server refused the login: {answer(error.smtp_error)}") from error
    except smtplib.SMTPNotSupportedError as error:
        raise OSError(f"The mail server does not support this: {error}") from error
    except smtplib.SMTPRecipientsRefused as error:
        raise OSError("The mail server refused the recipient: " + "; ".join(
            f"{address}: {answer(text)}" for address, (_, text) in error.recipients.items())) from error
    except smtplib.SMTPResponseException as error:
        raise OSError(f"The mail server answered: {answer(error.smtp_error)}") from error
    except smtplib.SMTPServerDisconnected as error:
        raise OSError(f"{mail.server}:{mail.actual_port} did not answer as a mail server with {mail.security} does. "
                      "Port 465 usually needs TLS, and 587 needs STARTTLS.") from error
    except smtplib.SMTPException as error:
        raise OSError(f"Could not send mail: {error}") from error
    except OSError as error:
        if isinstance(error, TimeoutError):
            raise OSError(f"{mail.server}:{mail.actual_port} did not answer") from error
        raise OSError(f"Could not reach {mail.server}:{mail.actual_port}: {error.strerror or error}") from error


def answer(text):
    return " ".join((text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)).split())
