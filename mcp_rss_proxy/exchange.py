"""Snowflake OAuth token exchange (RFC 8693) with an RSS bound to the issued token.

The subject token never leaves this module except in the exchange request to
Snowflake, and neither token is ever logged.
"""

import asyncio
import base64
import hashlib
import json
import time
from dataclasses import dataclass

import httpx

from .config import Config

SUBJECT_TOKEN_TYPES = {
    "oauth": "urn:ietf:params:oauth:token-type:access_token",
    "pat": "programmatic_access_token",
    "wif": "urn:snowflake:token-type:wif",
}

# Fallback lifetime when the issued token's exp claim can't be read (docs: 1 hour).
DEFAULT_LIFETIME_S = 3600


class ExchangeError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class _Cached:
    token: str
    expires_at: float


def _jwt_exp(token: str) -> float | None:
    """Read exp from a JWT payload without verifying it (only used for cache timing)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None


class TokenExchanger:
    def __init__(self, cfg: Config, client: httpx.AsyncClient):
        self._cfg = cfg
        self._client = client
        self._cache: dict[str, _Cached] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _key(self, subject_token: str) -> str:
        # Keyed on a hash so the cache never holds subject tokens in the clear.
        h = hashlib.sha256()
        for part in (subject_token, self._cfg.role, self._cfg.rss):
            h.update(part.encode())
            h.update(b"\0")
        return h.hexdigest()

    def evict(self, subject_token: str) -> None:
        self._cache.pop(self._key(subject_token), None)

    async def get(self, subject_token: str, subject_kind: str) -> str:
        key = self._key(subject_token)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached and cached.expires_at - self._cfg.refresh_margin_s > time.time():
                return cached.token
            token = await self._exchange(subject_token, subject_kind)
            exp = _jwt_exp(token) or (time.time() + DEFAULT_LIFETIME_S)
            self._cache[key] = _Cached(token, exp)
            return token

    async def _exchange(self, subject_token: str, subject_kind: str) -> str:
        cfg = self._cfg
        data = {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": subject_token,
            "subject_token_type": SUBJECT_TOKEN_TYPES[subject_kind],
            "scope": f"session:role:{cfg.role}",
            "authorization_details": json.dumps(
                [{"type": "snowflake-rss.v1", "rss": cfg.rss}]
            ),
            "act": json.dumps({"sub": cfg.act_sub, "type": "agent"}),
        }
        resp = await self._client.post(
            f"{cfg.account_url}/oauth/token",
            data=data,
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if resp.status_code != 200:
            raise ExchangeError(resp.status_code, f"token exchange failed: {resp.text[:300]}")
        # The body is the raw token as plain text, despite Content-Type: application/json.
        token = resp.text.strip().strip('"')
        if not token:
            raise ExchangeError(502, "token exchange returned an empty body")
        return token
