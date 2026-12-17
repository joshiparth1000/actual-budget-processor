import html
import re
import secrets
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from .log import log


def normalize(value):
    value = value.lower()
    if value in {"deny", "denied", "ignored", "discard", "discarded"}:
        return "ignored"
    return "approved" if value == "approved" else ""


def create(service, lifespan=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def security(request, call_next):
        if re.search(
            r"bot\b|crawler|spider|preview|safelinks",
            request.headers.get("user-agent", ""),
            re.IGNORECASE,
        ):
            return HTMLResponse("", 403)
        nonce = secrets.token_urlsafe(22)
        request.state.nonce = nonce
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; form-action 'self'; frame-ancestors 'none'",
            }
        )
        return response

    @app.get("/webhook/activebudget-review-confirm", response_class=HTMLResponse)
    def confirm(request: Request, token: str = "", decision: str = ""):
        action = normalize(decision)
        if not action or not token or len(token) > 256:
            return HTMLResponse("Invalid review link", 400)
        label = "Approve" if action == "approved" else "Deny"
        return f"""<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
  <h2>Recording review decision...</h2>
  <form method="post" action="/webhook/activebudget-review-decision">
  <input type="hidden" name="token" value="{html.escape(token)}">
  <input type="hidden" name="decision" value="{action}">
  <button type="submit">{label} this transaction</button></form>
  <script nonce="{request.state.nonce}">document.forms[0].submit()</script>
  <noscript>Press the button above to finish.</noscript>"""

    @app.post("/webhook/activebudget-review-decision", response_class=HTMLResponse)
    async def review(request: Request):
        raw = bytearray()
        async for block in request.stream():
            raw.extend(block)
            if len(raw) > 2048:
                return HTMLResponse("Invalid review link", 400)
        try:
            body = parse_qs(raw.decode(), max_num_fields=4)
            token = request.query_params.get("token", body.get("token", [""])[0])
            action = normalize(
                request.query_params.get("decision", body.get("decision", [""])[0])
            )
        except ValueError:
            return HTMLResponse("Invalid review link", 400)
        if (
            not action
            or len(token) > 256
            or token.split(".")[1:2] != [action]
            or not await run_in_threadpool(service.store.decide, service.key, token)
        ):
            return HTMLResponse("Invalid or already recorded decision", 409)
        log("decision_recorded", decision=action, live=service.live)
        result = "approved" if action == "approved" else "denied"
        message = (
            "The scheduled processor will apply the decision and clean up the bank alert and review email."
            if service.live
            else "Dry run only. No budget or inbox changes will be made."
        )
        return f"<h2>Review decision recorded</h2><p>Decision: {result}</p><p>{message}</p>"

    return app
