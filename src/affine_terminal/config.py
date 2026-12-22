import os
from dataclasses import dataclass
from urllib.parse import urlsplit
from .models import AffineError

@dataclass(frozen=True)
class Profile:
    endpoint: str
    transport: str = "http"
    timeout: float = 30.0

    def validate(self):
        url = urlsplit(self.endpoint)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment or "\\" in self.endpoint or any(ord(c) <= 32 for c in self.endpoint):
            raise AffineError("Expected an HTTPS MCP endpoint without credentials or query")
        return self


def resolve_token(profile):
    return os.environ.get("AFFINE_MCP_TOKEN", "")
