"""Browser-only receipt editing with single-use email access and no file storage."""

import json
import secrets
import time
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from starlette.concurrency import run_in_threadpool

from . import access, receipt, receipt_vision
from .log import log
from .receipt import require

UI = Path(__file__).with_name("receipt_ui")
ASSETS = {
    "pages.js": "pages.js",
    "receipt.js": "receipt.js",
    "receipt.css": "receipt.css",
    "pdf.mjs": "node_modules/pdfjs-dist/legacy/build/pdf.min.mjs",
    "worker.mjs": "node_modules/pdfjs-dist/legacy/build/pdf.worker.min.mjs",
    "heic.mjs": "node_modules/heic-to/dist/csp/heic-to.js",
}
EXPIRED = "Link or session expired. Request a new link."


def exchange(s, token):
    now = time.time()
    secret = secrets.token_urlsafe(32)
    with closing(s.store.connect()) as db, db:
        db.execute("begin immediate")
        require(
            db.execute(
                "update access set expires=0 where purpose='receipt' and hash=? and expires>? and session is null",
                (access.digest(token), now),
            ).rowcount,
            EXPIRED,
            410,
        )
        db.execute("delete from receipt_session where expires<=?", (now,))
        db.execute(
            "insert into receipt_session(id,started,expires) values(?,?,?)",
            (access.digest(secret), now, now + 900),
        )
    return {"session": secret, "expires": now + 900}


def handle(s, op, data, auth):
    if op == "request":
        token = access.issue(s.store, "receipt")
        if token:
            origin = s.api.env["PUBLIC_URL"].rstrip("/")
            try:
                s.reviews.message(
                    access.digest(token),
                    "Review a receipt",
                    f'<p><a href="{origin}/receipts#{token}">Open receipt review</a></p><p>Open once within 15 minutes. If you did not request this, ignore this message.</p>',
                )
            except Exception:
                s.store.run(
                    "delete from access where purpose='receipt' and hash=? and expires>0",
                    (access.digest(token),),
                )
                raise
            log("receipt_access_sent")
        return {"requested": bool(token)}
    if op == "open":
        require(isinstance(data.get("token"), str), EXPIRED, 410)
        return exchange(s, data["token"])
    sid = access.digest(auth)
    now = time.time()
    rows = s.store.run(
        "update receipt_session set expires=min(started+3600,?) where id=? and expires>? returning *",
        (now + 900, sid, now),
    )
    require(rows, EXPIRED, 410)
    session = rows[0]
    if op == "cancel":
        s.store.run("delete from receipt_session where id=?", (sid,))
        log("receipt_cancelled")
        return {"cancelled": True}
    result = {"expires": session["expires"]}
    if op == "touch":
        return result
    if op == "totals":
        # Display only. Preview and approval independently reload Actual categories.
        draft = receipt.Draft.model_validate(data)
        cats = {i.category for i in [*draft.items, *draft.adjustments] if i.category}
        result["lines"], _ = receipt.calculate(draft, cats, "minimal")
        result["overlap"] = receipt.overlaps(draft.items)
        return result
    if op not in {"search", "extract", "suggest", "preview", "approve"}:
        raise HTTPException(404)
    refs = receipt.references(s, op)
    if op == "search":
        result.update(
            accounts=refs["accounts"],
            categories=refs["categories"],
            matches=receipt.search(s, receipt.Search.model_validate(data), refs),
        )
    elif op == "extract":
        result.update(receipt_vision.extract(s, session, data, refs["categories"]))
    elif op == "suggest":
        draft = receipt.Draft.model_validate(data)
        receipt.suggest(s, draft, refs["categories"])
        result["items"] = [i.model_dump() for i in draft.items]
    else:
        p = receipt.Proposal.model_validate(data)
        require(
            bool(p.proof) == (op == "approve"),
            "Preview the current proposal first.",
            409,
        )
        result.update(receipt.plan(s, p, refs, session))
    return result


def mount(app, s):
    @app.get("/receipts")
    def page():
        return HTMLResponse((UI / "index.html").read_text())

    @app.get("/receipts/{asset}")
    def asset_file(asset: str):
        if asset not in ASSETS:
            raise HTTPException(404)
        return FileResponse(
            UI / ASSETS[asset],
            media_type="text/css" if asset.endswith(".css") else "text/javascript",
        )

    @app.post("/receipts/{op}")
    async def command(op: str, request: Request):
        require(
            request.headers.get("origin") == s.api.env["PUBLIC_URL"].rstrip("/"),
            "Invalid origin.",
            403,
        )
        require(
            request.headers.get("content-type") == "application/json",
            "Expected JSON.",
            415,
        )
        auth = request.headers.get("x-receipt-session", "")
        limit = 256000
        if op == "extract":
            require(
                await run_in_threadpool(
                    s.store.run,
                    "select 1 from receipt_session where id=? and expires>?",
                    (access.digest(auth), time.time()),
                ),
                EXPIRED,
                410,
            )
            limit = 10000000
        body = bytearray()
        async for block in request.stream():
            require(len(body) + len(block) <= limit, "Use smaller images.", 413)
            body.extend(block)
        try:
            data = json.loads(body)
            require(isinstance(data, dict), "Check the submitted fields.")
            result = await run_in_threadpool(handle, s, op, data, auth)
            if "expires" in result:
                result["remaining"] = max(0, result["expires"] - time.time())
            return result
        except HTTPException:
            raise
        except (ValueError, RecursionError) as exc:
            raise HTTPException(
                422, "Check receipt fields and amounts or use manual entry."
            ) from exc
        except Exception as exc:
            log("receipt_request_failed", error=type(exc).__name__)
            raise HTTPException(
                503, "Service unavailable. Retry or use manual entry."
            ) from exc
