"""Proxy configuration, loaded from a TOML file (path in MCP_PROXY_CONFIG)."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Config:
    # e.g. https://myorg-myaccount.snowflakecomputing.com
    account_url: str
    # Role pinned into every exchanged token (scope=session:role:<role>).
    role: str
    # RSS attached to every exchanged token: a predefined scope name,
    # a fully qualified RSS object name, or multi-line inline YAML.
    rss: str
    # Audit label recorded on the session (act.sub). Not an access control.
    act_sub: str = "mcp-rss-proxy"
    # MCP servers the proxy will forward to, as "DB.SCHEMA.NAME" (case-insensitive).
    # Empty list = forward to any server the pinned role can use.
    allowed_servers: list[str] = field(default_factory=list)
    # Refresh exchanged tokens this many seconds before they expire.
    refresh_margin_s: int = 300
    upstream_timeout_s: float = 900.0  # tools/call can run up to 15 minutes


def load_config() -> Config:
    path = Path(os.environ.get("MCP_PROXY_CONFIG", "config.toml"))
    with path.open("rb") as f:
        raw = tomllib.load(f)
    cfg = Config(**raw)
    if not cfg.account_url.startswith("https://"):
        raise ValueError("account_url must start with https://")
    return cfg
