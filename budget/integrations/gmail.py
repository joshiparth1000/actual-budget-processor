import base64
import hashlib
import re
import time
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from threading import Lock

import httpx

from ..rules import ZONE
from .http import GMAIL, Transport, segment


def decode(data):
    msg = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(data["raw"] + "===")
    )
    try:
        stamp = parsedate_to_datetime(str(msg["date"]))
    except (ValueError, TypeError):
        stamp = None
    if not stamp or not stamp.tzinfo:
        stamp = datetime.fromtimestamp(int(data["internalDate"]) / 1000, ZONE)

    def body(kind):
        part = msg.get_body(preferencelist=(kind,))
        return part.get_content() if part else ""

    return dict(
        id=data["id"],
        threadId=data["threadId"],
        date=stamp.astimezone(ZONE).isoformat(),
        headers={k.lower(): str(v) for k, v in msg.items()},
        subject=str(msg["subject"] or ""),
        sender=str(msg["from"] or ""),
        html=body("html"),
        text=body("plain"),
        snippet=data.get("snippet", ""),
    )


class Gmail(Transport):
    def __init__(self, env, http):
        super().__init__(env, http)
        self.expires = 0
        self.labels = {}
        self.refresh_lock = Lock()

    def gmail(self, path, method="GET", **kw):
        if (
            method != "GET"
            and not self.live
            and not (
                path == "messages/send" and self.env.get("MODE", "dry-run") == "dry-run"
            )
        ):
            raise PermissionError("dry run")
        return self._gmail_request(path, method, **kw)

    def _refresh(self):
        if time.monotonic() >= self.expires:
            result = self.request(
                "POST",
                "https://oauth2.googleapis.com/token",
                data={
                    k: self.env[k.upper()]
                    for k in ("client_id", "client_secret", "refresh_token")
                }
                | {"grant_type": "refresh_token"},
            )
            self.token = result["access_token"]
            self.expires = time.monotonic() + result["expires_in"] - 90

    def _gmail_request(self, path, method, **kw):
        with self.refresh_lock:
            self._refresh()
            token = self.token
        try:
            return self.request(
                method,
                GMAIL + path,
                headers={"Authorization": "Bearer " + token},
                **kw,
            )
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                with self.refresh_lock:
                    if token == self.token:
                        self.expires = 0
            raise

    def search(self, query):
        params = {"q": query, "maxResults": 500}
        while True:
            result = self.gmail("messages", params=params)
            yield from (m["id"] for m in result.get("messages", []))
            if not result.get("nextPageToken"):
                break
            params["pageToken"] = result["nextPageToken"]

    def read(self, mid):
        return decode(self.gmail("messages/" + segment(mid), params={"format": "raw"}))

    def modify(self, mid, add=(), remove=(), cleanup=False):
        if not self.labels:
            self.labels = {
                v["name"].lower(): v["id"] for v in self.gmail("labels")["labels"]
            }

        def ids(keys):
            return [self.labels["activebudget/" + k] for k in keys]

        try:
            if add or remove:
                self.gmail(
                    "messages/" + segment(mid) + "/modify",
                    "POST",
                    json={"addLabelIds": ids(add), "removeLabelIds": ids(remove)},
                )

        except httpx.HTTPStatusError as e:
            if not cleanup or e.response.status_code != 404:
                raise

    def trash_dry_review(self, mid, source, approve, deny):
        """Verify both signed transaction actions before cleanup."""
        if self.live or self.env.get("MODE", "dry-run") != "dry-run" or mid == source:
            raise PermissionError("Invalid dry-run notice")

        def verified(message):
            return (
                message["subject"].startswith("[DRY RUN] ")
                and approve
                and deny
                and approve != deny
                and all(
                    "token=" + token + "&" in message["html"]
                    for token in (approve, deny)
                )
            )

        return self._trash_verified(mid, verified)

    def trash_receipt_link(self, mid, link_hash):
        if self.live or self.env.get("MODE", "dry-run") != "dry-run":
            raise PermissionError("Invalid receipt mode")
        prefix = self.env["PUBLIC_URL"].rstrip("/") + "/receipts#"

        def verified(message):
            if message["subject"] != "[DRY RUN] Review a receipt":
                return False
            links = re.findall(
                r'href="' + re.escape(prefix) + r'([A-Za-z0-9_-]{43})"', message["html"]
            )
            return (
                len(links) == 1
                and hashlib.sha256(links[0].encode()).hexdigest() == link_hash
            )

        return self._trash_verified(mid, verified)

    def trash_expired_form(self, mid, subject, token):
        if not token.startswith("review_") or (
            not self.live
            and (
                self.env.get("MODE", "dry-run") != "dry-run"
                or not subject.startswith("[DRY RUN] ")
            )
        ):
            raise PermissionError("Invalid grouped notice")
        origin = self.env["PUBLIC_URL"].rstrip("/")
        return self._trash_verified(
            mid,
            lambda message: (
                message["subject"] == subject
                and any(
                    f'href="{origin}/{path}#{token}"' in message["html"]
                    for path in ("review", "access")
                )
            ),
        )

    def _trash_verified(self, mid, verified):
        path = "messages/" + segment(mid)
        try:
            raw = self.gmail(path, params={"format": "raw"})
            labels = set(raw["labelIds"])
            if raw["id"] != mid or "SENT" not in labels:
                raise PermissionError("Unverified review sender")
            if "TRASH" in labels or "INBOX" not in labels:
                return "already_out_of_inbox"
            message = decode(raw)
            if not verified(message):
                raise PermissionError("Unverified review content")
            self._gmail_request(path + "/trash", "POST")
            return "trashed"
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            return "already_missing"

    def trash_message(self, mid):
        try:
            self.gmail("messages/" + segment(mid) + "/trash", "POST")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

    def send_review(self, msg):
        return self.gmail(
            "messages/send",
            "POST",
            json={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()},
        )
