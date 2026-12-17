import time
from urllib.parse import quote

import httpx

from ..log import elapsed, log

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me/"


def segment(value):
    if not value or value in (".", "..") or "/" in value:
        raise ValueError("Invalid resource ID")
    return quote(value, safe="")


def operation_name(url, method):
    if url.startswith(GMAIL):
        endpoint = url.removeprefix(GMAIL)
        if endpoint == "messages":
            return "gmail.search"
        if endpoint == "labels":
            return "gmail.labels"
        if method == "GET":
            return "gmail.read"
        return "gmail." + endpoint.rsplit("/", 1)[-1]
    if url.startswith("https://oauth2.googleapis.com/"):
        return "oauth.refresh"
    if url.endswith("/chat/completions"):
        return "model.extract"
    if method == "PATCH":
        return "actual.clear"
    return "actual." + url.rsplit("/", 1)[-1]


class Transport:
    def __init__(self, env, http):
        self.env = env
        self.live = env.get("MODE", "dry-run") == "live"
        self.http = http

    def request(self, method, url, **kw):
        operation = operation_name(url, method)
        for attempt in range(3):
            start = time.monotonic()
            fields = dict(operation=operation, attempt=attempt + 1)
            try:
                r = self.http.request(method, url, **kw)
                r.raise_for_status()
                result = r.json() if r.content else {}
                log(
                    "request_finished",
                    **fields,
                    duration_ms=elapsed(start),
                    status=r.status_code,
                )
                return result
            except httpx.HTTPStatusError as e:
                log(
                    "request_failed",
                    **fields,
                    duration_ms=elapsed(start),
                    status=e.response.status_code,
                    error=type(e).__name__,
                )
                if (
                    method != "GET"
                    or e.response.status_code not in (429, 500, 502, 503, 504)
                    or attempt == 2
                ):
                    raise
            except httpx.TransportError as e:
                log(
                    "request_failed",
                    **fields,
                    duration_ms=elapsed(start),
                    error=type(e).__name__,
                )
                if method != "GET" or attempt == 2:
                    raise
            log("request_retry", **fields, delay_seconds=2**attempt)
            time.sleep(2**attempt)
