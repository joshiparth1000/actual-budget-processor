import hmac
import html
import re
import secrets
import time
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from . import actions, pages, receipt_web
from .access import mount
from .metrics import metrics
from .store import DEFER


def normalize(value):
    value = value.lower()
    if any(value in choices for choices in actions.CHOICES.values()):
        return value
    if value in (*DEFER, "duplicate", "remember"):
        return value
    if value in {"deny", "denied", "ignored", "discard", "discarded"}:
        return "ignored"
    return "approved" if value == "approved" else ""


def create(service, lifespan=None, wake=None, cleanup=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/metrics", response_class=PlainTextResponse)
    def scrape():
        return metrics.render(service.store)

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/readyz")
    def ready():
        if (
            service.api.env.get("SCHEDULER_REQUIRED") == "true"
            and service.api.env.get("SCHEDULER_ENABLED") == "false"
        ):
            return HTMLResponse("Scheduler disabled", 503)
        workers = getattr(app.state, "workers", None)
        if workers and (
            not workers.integrity_ok
            or not all(thread.is_alive() for thread in workers.threads)
        ):
            return HTMLResponse("Unavailable", 503)
        service.store.run("select 1 from work limit 1")
        return {"ok": True}

    @app.exception_handler(HTTPException)
    async def review_error(request, exc):
        if request.url.path in ("/access", "/access/submit", "/upload"):
            message = {
                "Gone": "Open a fresh link from the latest review email.",
                "Forbidden": "Use the original email link in your browser.",
                "Conflict": "This review has already changed.",
                "Request Entity Too Large": "Choose smaller files and try again.",
            }.get(str(exc.detail), exc.detail)
            return HTMLResponse(html.escape(str(message)), exc.status_code)
        return await http_exception_handler(request, exc)

    @app.middleware("http")
    async def security(request, call_next):
        if (
            request.headers.get("purpose", "").lower() == "prefetch"
            or "prefetch" in request.headers.get("sec-purpose", "").lower()
        ):
            return HTMLResponse("", 403)
        if re.search(
            r"bot\b|crawler|spider|preview|safelinks",
            request.headers.get("user-agent", ""),
            re.IGNORECASE,
        ):
            return HTMLResponse("", 403)
        nonce = secrets.token_urlsafe(22)
        request.state.nonce = nonce
        if request.method == "POST" and request.headers.get("origin") not in (
            None,
            service.api.env["PUBLIC_URL"].rstrip("/"),
            "https://budget.pajos.us",
        ):
            response = pages.page(request, service.live, "Invalid origin", 403)
        else:
            response = await call_next(request)
            if request.url.path in (
                "/upload",
                "/access",
                "/access/submit",
                "/webhook/activebudget-review-confirm",
                decision_path,
            ):
                response = await pages.styled(request, service.live, response)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "strict-origin",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
            }
        )
        if request.url.path == "/receipts" or request.url.path.startswith("/receipts/"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self'; worker-src 'self'; img-src 'self' blob: data:; connect-src 'self'; font-src 'self' blob:; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    decision_path = "/webhook/activebudget-review-decision"

    def signature(value):
        return hmac.digest(
            service.key, f"result/{service.store.mode}/{value}".encode(), "sha256"
        ).hex()

    def redirect_result(result):
        # This receipt only authenticates display text. It cannot authorize a decision.
        value = f"{result}.{int(time.time())}"
        return RedirectResponse(
            f"{decision_path}?result={value}.{signature(value)}", status_code=303
        )

    @app.get(decision_path, response_class=HTMLResponse)
    def result_page(result: str = ""):
        value, _, proof = result.rpartition(".")
        status, _, stamp = value.partition(".")
        if not (
            re.fullmatch(r"[0-9]{1,11}", stamp)
            and 0 <= time.time() - int(stamp) < 86400
            and proof.isascii()
            and hmac.compare_digest(proof, signature(value))
        ):
            return HTMLResponse(
                "This page cannot confirm a decision. Return to the review email if you still need to act.",
                410,
            )
        if status == "used":
            return HTMLResponse("Invalid, expired or already recorded decision", 409)
        if status == "invalid":
            return HTMLResponse("Invalid review link", 400)
        if status == "proposal":
            return "<h2>Decision recorded</h2>" + (
                "" if service.live else "<p>Dry run. Actual remains unchanged.</p>"
            )
        if status == "deferred":
            return "<h2>Review deferred</h2>"
        if status not in ("approved", "denied"):
            return HTMLResponse("Invalid result", 400)
        message = (
            "Your decision is queued for processing. The bank alert stays until all decisions are complete."
            if service.live
            else "Dry run only. Review emails will move to Trash. Your bank alert and budget stay unchanged."
        )
        return f"<h2>Review decision recorded</h2><p>Decision: {status}</p><p>{message}</p>"

    @app.get("/webhook/activebudget-review-confirm", response_class=HTMLResponse)
    def confirm(request: Request, token: str = "", decision: str = ""):
        action = normalize(decision)
        if not action or not token or len(token) > 256:
            return HTMLResponse("Invalid review link", 400)
        label = {"approved": "Approve", "ignored": "Deny"}.get(
            action, action.replace("_", " ").title()
        )
        return f"""<h2>Recording review decision...</h2>
  <form method="post" action="/webhook/activebudget-review-decision">
  <input type="hidden" name="token" value="{html.escape(token)}">
  <input type="hidden" name="decision" value="{action}">
  <button class="primary" type="submit">{label} this transaction</button></form>
  <script nonce="{request.state.nonce}">history.replaceState(null, '', '{decision_path}');
  document.forms[0].submit()</script>
  <noscript>Press the button above to finish.</noscript>"""

    @app.post(decision_path, response_class=HTMLResponse)
    async def review(request: Request):
        raw = bytearray()
        async for block in request.stream():
            raw.extend(block)
            if len(raw) > 2048:
                return redirect_result("invalid")
        try:
            body = parse_qs(raw.decode(), max_num_fields=4)
            token = request.query_params.get("token", body.get("token", [""])[0])
            action = normalize(
                request.query_params.get("decision", body.get("decision", [""])[0])
            )
        except ValueError:
            return redirect_result("invalid")
        if action and any(action in choices for choices in actions.CHOICES.values()):
            if not await run_in_threadpool(actions.decide, service, token, action):
                return redirect_result("used")
            if wake:
                wake()
            return redirect_result("proposal")
        if (
            not action
            or len(token) > 256
            or token.split(".")[1:2] != [action]
            or not await run_in_threadpool(
                service.store.decide,
                service.key,
                token,
                service.api.env.get("REVIEW_TO"),
            )
        ):
            return redirect_result("used")

        if wake:
            wake()
        if action in DEFER:
            return redirect_result("deferred")
        return redirect_result(
            "approved" if action in ("approved", "remember") else "denied"
        )

    if service.api.env.get("SCHEDULER_ENABLED", "true") == "true":
        mount(app, service, wake)
        if service.api.env.get("RECEIPT_MODE") == "dry-run":
            receipt_web.mount(app, service, cleanup)
    return app
