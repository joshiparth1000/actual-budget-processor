"""Single per-process connection and credential context for the three adapters."""

from .integrations.actual import Actual
from .integrations.gmail import Gmail
from .integrations.litellm import LiteLLM


class Clients(Gmail, Actual, LiteLLM):
    """Cooperative initializers share one HTTP connection pool."""
