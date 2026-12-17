"""Presentation only. Review actions remain signed and single-use."""

import html

from .store import sign


def summary(t):
    amount = t["amount_cents"]
    return f"{t['date']} · {t['merchant']} · " + (
        f"${amount / 100:,.2f}" if amount is not None else "unknown amount"
    )


def render_review(row, t, reason, evidence, nonce, key, origin, live):
    item = row["id"]
    reminder = row["reminder"]
    title = (
        ("Reminder: " if reminder else "")
        + f"Review Active Budget transaction: {row['merchant']} {t['amount_cents']} [{item:012d}]"
    )
    content = (
        ""
        if live
        else "<b>Dry run. Your decision is recorded only in the simulation.</b>"
    )
    if not reminder:
        content += (
            f"<p>Assistant recommendation (history-based): {html.escape(evidence)}</p>"
        )
    else:
        content += "<p>This is a reminder for a bank alert transaction still waiting for your review.</p>"
    content += f"<p>Reason: {html.escape(str(reason))}</p><pre>{html.escape(summary(t))} {html.escape(t['imported_id'])}</pre>"
    for action, label, color in [
        ("approved", "Approve", "#166534"),
        ("ignored", "Deny", "#991b1b"),
    ]:
        token = sign(key, nonce, action)
        url = (
            origin.rstrip("/")
            + "/webhook/activebudget-review-confirm?token="
            + token
            + "&amp;decision="
            + action
        )
        content += f'<a href="{url}" style="display:inline-block;background:{color};padding:12px;color:white">{label}</a> '
    return title, content + "<p>One click records this decision.</p>"
