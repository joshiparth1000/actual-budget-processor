"""Persistent processing state is independent of the decision and external effects."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, PositiveInt


class State(StrEnum):
    READY = "ready"
    REVIEW = "pending"
    VERIFIED = "verified"
    DONE = "completed"
    FAILED = "failed"


class Decision(StrEnum):
    APPROVE = "approved"
    DENY = "ignored"


class Outcome(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"
    FAILED = "failed"
    SIMULATED = "simulated"


class Cleanup(StrEnum):
    PENDING = "pending"
    DONE = "completed"
    FAILED = "failed"
    NONE = "not_applicable"


class Transaction(BaseModel):
    """Parsed candidate, including incomplete fields that require human review."""

    model_config = ConfigDict(strict=True, extra="allow")
    index: PositiveInt
    account: str | None
    date: str | None
    amount_cents: int | None
    merchant: str
    category: str | None
    imported_id: str
    user_notes: str = ""
    imported_payee: str | None = None
    import_cleared: bool = True
    auto_clear_on: str | None = None
    requires_review: bool
    review_classification: str
    review_reason: str | None = None

    def to_actual(self, mid: str, thread: str):
        notes = f"Gmail message ID: {mid}; Gmail thread ID: {thread}; transaction index: {self.index}"
        if self.auto_clear_on:
            notes += "; Auto clear on: " + self.auto_clear_on
        if self.user_notes:
            notes += "; " + self.user_notes
        result = dict(
            account=self.account,
            date=self.date,
            amount=self.amount_cents,
            payee_name=self.merchant,
            imported_id=self.imported_id,
            notes=notes,
            cleared=self.import_cleared,
        )
        if self.imported_payee:
            result["imported_payee"] = self.imported_payee
        if self.category:
            result["category"] = self.category
        return result
