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
    content += (
        f"<p>Assistant recommendation (history-based): {html.escape(evidence)}</p>"
    )
    if reminder:
        content += "<p>This is a reminder for a bank alert transaction still waiting for your review.</p>"
    content += f"<p>Reason: {html.escape(str(reason))}</p><pre>{html.escape(summary(t))} {html.escape(t['imported_id'])}</pre>"
    if t.get("category_label"):
        content += (
            "<p>"
            + html.escape(t["category_source"] + ": " + t["category_label"])
            + "</p>"
        )
    actions = [
        ("approved", "Approve", "#166534"),
        ("ignored", "Deny", "#991b1b"),
    ]
    if t.get("remember") and not row.get("reason"):
        actions.append(("remember", "Approve &amp; Remember", "#166534"))
    if "duplicate" in str(reason).lower():
        actions.append(("duplicate", "Mark duplicate", "#991b1b"))
    actions.extend(
        (k, label, "#334155")
        for k, label in [
            ("day", "24 hours"),
            ("two_days", "48 hours"),
            ("week", "7 days"),
        ]
    )
    if t.get("statement_enabled"):
        actions.append(("statement", "Until reconciliation", "#334155"))
    for action, label, color in actions:
        token = sign(key, nonce, action)
        url = (
            origin.rstrip("/")
            + "/webhook/activebudget-review-confirm?token="
            + token
            + "&amp;decision="
            + action
        )
        content += f'<a href="{url}" style="display:inline-block;background:{color};padding:12px;color:white">{label}</a> '
    return (
        title,
        content
        + "<p>One click records this decision. Review links expire in "
        + str(t.get("link_days", 7))
        + " days.</p>",
    )
