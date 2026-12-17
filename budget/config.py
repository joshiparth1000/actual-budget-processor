from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Config:
    mode: str
    enabled: bool
    directory: Path
    key: bytes


def validate(env):
    mode = env.get("MODE", "dry-run")
    if mode not in ("live", "dry-run"):
        raise ValueError("Invalid MODE")
    if env.get("SCHEDULER_ENABLED", "true") not in ("true", "false"):
        raise ValueError("Invalid SCHEDULER_ENABLED")
    enabled = env.get("SCHEDULER_ENABLED", "true") == "true"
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
