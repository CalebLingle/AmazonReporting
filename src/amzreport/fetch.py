"""Fetch a report over HTTP.

Deliberately thin. The one piece of real judgement is the guard below: the
report URL is unauthenticated from our side, and if the session behind it has
expired Sellerboard is far more likely to answer 200 with a sign-in page than to
answer 401. Storing that HTML as a snapshot and parsing zero rows out of it
would look exactly like a quiet week of no sales, so it is rejected here.

Whether the URL works without a login at all is P0 item 1 in docs/V0-PLAN.md
and is still unverified.
"""

from __future__ import annotations

import httpx

TIMEOUT = httpx.Timeout(60.0, connect=15.0)
MAX_ATTEMPTS = 4


class FetchError(Exception):
    """The report could not be fetched, or what came back was not a report."""


def _looks_like_html(data: bytes) -> bool:
    head = data[:512].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html")) or b"<title" in head


def fetch(url: str, *, client: httpx.Client | None = None) -> bytes:
    """GET the report, retrying transient failures. Returns raw bytes.

    Retries 429 and 5xx with exponential backoff. A 4xx other than 429 is not
    retried: it means the URL is wrong or revoked, and hammering it will not
    help.
    """
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT, follow_redirects=True)
    try:
        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = client.get(url)
            except httpx.RequestError as exc:
                last_error = FetchError(f"request failed: {exc}")
            else:
                if response.status_code == 200:
                    return _validate(response.content)
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = FetchError(f"HTTP {response.status_code} from report URL")
                else:
                    raise FetchError(
                        f"HTTP {response.status_code} from report URL. "
                        f"The link is probably wrong, expired, or revoked — "
                        f"regenerate it in Sellerboard and update the secret."
                    )
            if attempt < MAX_ATTEMPTS - 1:
                import time

                time.sleep(2**attempt)
        raise last_error or FetchError("fetch failed for an unknown reason")
    finally:
        if owns_client:
            client.close()


def _validate(data: bytes) -> bytes:
    if not data.strip():
        raise FetchError("report URL returned an empty body")
    if _looks_like_html(data):
        raise FetchError(
            "report URL returned HTML, not CSV. This usually means the link now "
            "requires a login. Regenerate it in Sellerboard; if it cannot be made "
            "to work unauthenticated, the email delivery path is the fallback "
            "(see docs/V0-PLAN.md, P0 item 1)."
        )
    return data
