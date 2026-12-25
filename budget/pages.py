"""Shared receipt styling for private review pages, including legacy webhook hosts."""

from pathlib import Path

from fastapi.responses import HTMLResponse

UI = Path(__file__).with_name("receipt_ui")
CSS = (UI / "receipt.css").read_text()
SCRIPT = (UI / "review.js").read_text()


FORM_PATHS = (
    "/review",
    "/review/submit",
    "/reconcile",
    "/access",
    "/access/submit",
    "/upload",
)


def page(request, live, content, status=200):
    nonce = request.state.nonce
    path = request.url.path
    interactive = path in FORM_PATHS
    title = "Statements" if path == "/reconcile" else "Review"
    if status >= 400:
        heading = {
            410: "Link expired or already used",
            409: "Review unavailable",
            422: "Check your details",
        }.get(status, "Unable to continue")
        content = f"<section><h2>{heading}</h2><p>{content}</p></section>"
    elif not content.startswith(("<form", "<section", "<h1", "<div")):
        content = f"<section>{content}</section>"
    script = f'<script nonce="{nonce}">{SCRIPT}</script>' if interactive else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Actual Budget</title><style nonce="{nonce}">{CSS}</style></head>
<body><main><header><span><svg width="24" height="28" viewBox="0 0 24 28" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
<path d="M3 25V3h18v22l-4-3-5 3-5-3zM7 8h10M7 13h10M7 18h5"/></svg>Actual Budget</span>
{"" if live else "<small>Dry run</small>"}</header>
<div id="feedback" role="alert" tabindex="-1" hidden></div>
<div id="content" tabindex="-1">{content}</div></main>{script}</body></html>""",
        status,
    )


async def styled(request, live, response):
    if response.headers.get("content-type", "").startswith("text/html"):
        content = (b"".join([part async for part in response.body_iterator])).decode()
        return page(request, live, content, response.status_code)
    return response
