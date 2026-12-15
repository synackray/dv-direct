"""Optional notifications through Apprise (ntfy, Gotify, Home Assistant, email, ...)."""
from __future__ import annotations

import logging

log = logging.getLogger("dvdirect.notify")


def send(s, title: str, body: str) -> bool:
    if not s.notify_url:
        return False
    try:
        import apprise
    except ImportError:
        log.warning("notify_url is set but apprise is not installed")
        return False
    a = apprise.Apprise()
    for url in s.notify_url.split():
        a.add(url)
    ok = bool(a.notify(title=title, body=body))
    if not ok:
        log.warning("notification failed")
    return ok


def after_run(s, summary) -> None:
    """Send a message for a scheduled run, according to notify_on."""
    if s.notify_on == "never":
        return
    if s.notify_on == "failures" and not summary.failed:
        return
    lines = [summary.line()]
    for j in summary.jobs:
        if j.result == "failed":
            lines.append(f"FAILED {j.path}: {j.message[:200]}")
    send(s, "dv-direct: " + ("failures last night" if summary.failed else "nightly run"),
         "\n".join(lines))
