"""Alert delivery.

Pluggable notifiers behind one interface, chosen from the environment, so the
pipeline does not know or care where an alert goes.

## Why there is a heartbeat as well as alerts

An alert is sent *by the pipeline*. That covers a run which happened and went
wrong, but not a run which never happened — a disabled workflow, an expired
billing card, a deleted cron, a runner that no longer exists. In that state
nothing errors and no alert is sent; data simply stops arriving, which given a
7-day recovery window is the most expensive failure available here.

**Alerting cannot detect its own absence.** The only fix is an external service
that expects to hear from us and complains when it does not — a dead man's
switch. ``heartbeat()`` pings such a URL after a clean run; the external service
(healthchecks.io, Better Stack, a Lambda watching a CloudWatch metric, anything
that can time out) alerts when the ping stops.

Without this, the monitoring has a blind spot exactly where it hurts most. With
it, the blind spot moves to the external service, which is a much better place
for it.
"""

from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod

import httpx

from .health import Health, Severity

log = logging.getLogger("amzreport.alerts")


class Notifier(ABC):
    @abstractmethod
    def send(self, subject: str, body: str, severity: Severity) -> None: ...


class ConsoleNotifier(Notifier):
    """Default. Writes to the log — adequate when something else watches logs."""

    def send(self, subject: str, body: str, severity: Severity) -> None:
        level = logging.ERROR if severity == Severity.CRITICAL else logging.WARNING
        log.log(level, "ALERT [%s] %s\n%s", severity, subject, body)


class SlackNotifier(Notifier):
    """Post to a Slack incoming webhook."""

    def __init__(self, webhook_url: str) -> None:
        self.webhook_url = webhook_url

    def send(self, subject: str, body: str, severity: Severity) -> None:
        icon = {Severity.CRITICAL: ":rotating_light:", Severity.WARNING: ":warning:"}.get(
            severity, ":white_check_mark:"
        )
        try:
            response = httpx.post(
                self.webhook_url,
                json={"text": f"{icon} *{subject}*\n```{body}```"},
                timeout=15.0,
            )
            response.raise_for_status()
        except Exception as exc:
            # A failed alert must never mask the failure it was describing.
            log.error("could not deliver Slack alert: %s", exc)
            ConsoleNotifier().send(subject, body, severity)


class SmtpNotifier(Notifier):
    """Send email over SMTP."""

    def __init__(self, host: str, port: int, user: str, password: str, sender: str, recipients: list[str]) -> None:
        self.host, self.port = host, port
        self.user, self.password = user, password
        self.sender, self.recipients = sender, recipients

    def send(self, subject: str, body: str, severity: Severity) -> None:
        import smtplib
        from email.message import EmailMessage

        message = EmailMessage()
        message["Subject"] = f"[{severity}] {subject}"
        message["From"] = self.sender
        message["To"] = ", ".join(self.recipients)
        message.set_content(body)
        try:
            with smtplib.SMTP(self.host, self.port, timeout=30) as smtp:
                smtp.starttls()
                if self.user:
                    smtp.login(self.user, self.password)
                smtp.send_message(message)
        except Exception as exc:
            log.error("could not deliver email alert: %s", exc)
            ConsoleNotifier().send(subject, body, severity)


class MultiNotifier(Notifier):
    def __init__(self, notifiers: list[Notifier]) -> None:
        self.notifiers = notifiers

    def send(self, subject: str, body: str, severity: Severity) -> None:
        for notifier in self.notifiers:
            notifier.send(subject, body, severity)


def from_env() -> Notifier:
    """Assemble notifiers from whatever the environment configures."""
    notifiers: list[Notifier] = []

    webhook = os.environ.get("AMZREPORT_SLACK_WEBHOOK", "").strip()
    if webhook:
        notifiers.append(SlackNotifier(webhook))

    smtp_host = os.environ.get("AMZREPORT_SMTP_HOST", "").strip()
    recipients = [r.strip() for r in os.environ.get("AMZREPORT_ALERT_EMAILS", "").split(",") if r.strip()]
    if smtp_host and recipients:
        notifiers.append(
            SmtpNotifier(
                host=smtp_host,
                port=int(os.environ.get("AMZREPORT_SMTP_PORT", "587")),
                user=os.environ.get("AMZREPORT_SMTP_USER", ""),
                password=os.environ.get("AMZREPORT_SMTP_PASSWORD", ""),
                sender=os.environ.get("AMZREPORT_SMTP_FROM", recipients[0]),
                recipients=recipients,
            )
        )

    if not notifiers:
        return ConsoleNotifier()
    return notifiers[0] if len(notifiers) == 1 else MultiNotifier(notifiers)


def heartbeat(ok: bool = True) -> None:
    """Ping the dead-man's-switch URL, if one is configured.

    Call only after a clean run. The external service alerts when these pings
    stop, which is the one way to detect that the schedule itself has died — see
    this module's docstring.
    """
    url = os.environ.get("AMZREPORT_HEARTBEAT_URL", "").strip()
    if not url:
        return
    target = url if ok else f"{url.rstrip('/')}/fail"
    try:
        httpx.get(target, timeout=10.0).raise_for_status()
        log.debug("heartbeat sent (ok=%s)", ok)
    except Exception as exc:
        # Never fail a run because the heartbeat could not be delivered.
        log.warning("could not send heartbeat: %s", exc)


def notify(health: Health, notifier: Notifier | None = None, *, always: bool = False) -> bool:
    """Alert if anything is wrong. Returns whether an alert was sent.

    Quiet when healthy, so that an alert arriving always means something. Pass
    ``always=True`` for a scheduled digest.
    """
    if health.ok and not always:
        return False
    notifier = notifier or from_env()
    worst = health.severity
    subject = (
        "Amazon reporting: action needed"
        if worst == Severity.CRITICAL
        else "Amazon reporting: warning"
        if worst == Severity.WARNING
        else "Amazon reporting: healthy"
    )
    notifier.send(subject, health.summary(), worst)
    return True
