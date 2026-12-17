"""Short reports through the many services that Apprise knows."""

import logging
from importlib.util import find_spec

from ..panel import format_size
from .mail import clean, duration, speed, subject, title

MISSING = ("Other services need the Python package Apprise. Install it with your package manager or pip, "
           "or run “make watch-env”.")
# Phones show little, and some services refuse long texts.
MOST_LINES = 10


def available():
    return find_spec("apprise") is not None


def connect(addresses):
    """Raises ValueError for an address that Apprise does not understand."""
    if not available():
        raise ValueError(MISSING)
    import apprise

    # It logs addresses, which can contain secrets.
    logging.getLogger("apprise").setLevel(logging.CRITICAL)
    services = []
    for address in addresses:
        service = apprise.Apprise()
        if not service.add(address):
            # Do not repeat the address, because this ends up in the log.
            raise ValueError(f"The address that starts with “{address.partition('://')[0]}://” is not right. "
                             "The wiki of Apprise explains what each service needs.")
        services.append((address.partition("://")[0], service))
    return services


def check(addresses):
    if addresses:
        connect(addresses)


def text(events):
    lines = []
    for event in events[:MOST_LINES]:
        if event["kind"] == "problem":
            lines.append(f"Problem: {event['path'] or event['watch']}: {event['message']}")
        else:
            rate = "" if event.get("resumed") else f", {speed(event['size'], event['seconds'])}"
            lines.append(f"{title(event)}: {format_size(event['size'])} in {duration(event['seconds'])}{rate}")
    if len(events) > MOST_LINES:
        lines.append(f"and {len(events) - MOST_LINES:,} more")
    return clean("\n".join(lines))


def send(settings, events):
    """Send a report everywhere. Raises OSError with the services that failed."""
    services = connect(settings.services)
    failed = [name for name, service in services
              if not service.notify(title=clean(subject(events)), body=text(events), body_format="text")]
    if failed:
        # Trying again would send it twice to those that worked.
        problem = f"{', '.join(failed)} did not accept the report"
        if len(failed) == len(services):
            raise OSError(problem)
        logging.getLogger("bbcptui-watch").warning("Other services: %s", problem)
