from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


def bounded(env, key, default, low, high):
    value = int(env.get(key, default))
    if not low <= value <= high:
        raise ValueError("Out of range " + key)
    return value


@dataclass(frozen=True)
class Limits:
    attempts: int = 8
    review_days: int = 7
    approvals: int = 5
    ceiling: int = 25000
    confidence: int = 95

    @classmethod
    def load(cls, env):
        return cls(
            bounded(env, "MAX_ATTEMPTS", 8, 1, 20),
            bounded(env, "REVIEW_DAYS", 7, 1, 30),
            bounded(env, "REMEMBER_APPROVALS", 5, 5, 100),
            bounded(env, "REMEMBER_MAX_CENTS", 25000, 1, 25000),
            bounded(env, "CATEGORY_CONFIDENCE_PERCENT", 95, 95, 100),
        )


@dataclass(frozen=True)
class Config:
    mode: str
    enabled: bool
    directory: Path
    key: bytes


def validate(env):
    if env.get("RECEIPT_MODE", "disabled") not in ("disabled", "dry-run"):
        raise ValueError("Receipt writes are disabled")
    mode = env.get("MODE", "dry-run")
    if mode not in ("live", "dry-run"):
        raise ValueError("Invalid MODE")
    if env.get("SCHEDULER_ENABLED", "true") not in ("true", "false"):
        raise ValueError("Invalid SCHEDULER_ENABLED")
    enabled = env.get("SCHEDULER_ENABLED", "true") == "true"
    for key, default, maximum in (
        ("SCHEDULE_GRACE_DAYS", 3, 31),
        ("SCHEDULE_TOLERANCE_DAYS", 3, 31),
        ("FIXED_INCREASE_PERCENT", 5, 1000),
        ("VARIABLE_CHANGE_PERCENT", 50, 1000),
    ):
        bounded(env, key, default, 0, maximum)
    required = (
        "CLIENT_ID",
        "CLIENT_SECRET",
        "REFRESH_TOKEN",
        "BUDGET_ID",
        "ACTUAL_KEY",
        "LITELLM_URL",
        "LITELLM_KEY",
        "REVIEW_TO",
        "PUBLIC_URL",
        "SIGNING_KEY",
    )
    for k in required if enabled else ("BUDGET_ID", "PUBLIC_URL", "SIGNING_KEY"):
        if not env.get(k):
            raise ValueError("Missing " + k)
    origin = urlsplit(env["PUBLIC_URL"])
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
        or origin.username
    ):
        raise ValueError("Invalid PUBLIC_URL")
    if len(env["SIGNING_KEY"]) < 32:
        raise ValueError("Signing key must have at least 32 characters")
    directory = Path(env.get("DATA_DIR", "/data"))
    directory.mkdir(exist_ok=True, parents=True)
    return Config(mode, enabled, directory, env["SIGNING_KEY"].encode())
