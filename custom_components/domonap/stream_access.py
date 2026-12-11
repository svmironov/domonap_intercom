"""Private authorization data returned alongside a Domonap video stream."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit


_STREAM_ACCESS_FIELDS = {
    "accessToken",
    "accessTokenExpiresAtUtc",
    "AccessToken",
    "AccessTokenExpiresAtUtc",
}


def without_stream_access(data: dict) -> dict:
    """Copy media metadata for publication without the stream credentials."""
    return {key: value for key, value in data.items() if key not in _STREAM_ACCESS_FIELDS}


@dataclass(frozen=True, slots=True)
class StreamAccess:
    token: str = field(repr=False)
    expires_at: datetime | None = None

    @classmethod
    def from_payload(cls, data: dict) -> "StreamAccess | None":
        token = data.get("accessToken") or data.get("AccessToken")
        if not isinstance(token, str) or not token.strip():
            return None

        raw_expiration = data.get("accessTokenExpiresAtUtc") or data.get("AccessTokenExpiresAtUtc")
        expires_at = None
        if raw_expiration is not None and raw_expiration != "":
            try:
                expires_at = datetime.fromisoformat(raw_expiration)
            except (TypeError, ValueError):
                # Refresh malformed expiry data before sending the credential.
                expires_at = datetime.min
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
        return cls(token.strip(), expires_at)

    def usable_token(self) -> str | None:
        if self.expires_at is None or datetime.now(timezone.utc) < self.expires_at:
            return self.token
        return None


def whep_url_from_webrtc_url(webrtc_url: str) -> str:
    parsed = urlsplit(webrtc_url)
    path = parsed.path.rstrip("/")
    if not path.endswith("/whep"):
        path = f"{path}/whep"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))
