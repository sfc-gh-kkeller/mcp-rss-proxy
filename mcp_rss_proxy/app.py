"""MCP reverse proxy that swaps the caller's token for an RSS-bound delegated token.

MCP clients point at this proxy using the same path as the Snowflake-managed MCP
endpoint:

    POST /api/v2/databases/{db}/schemas/{schema}/mcp-servers/{name}

The client sends its own Snowflake credential (OAuth access token or PAT) as the
bearer token. The proxy exchanges it for a short-lived token that is pinned to one
role, carries a Restricted Session Scope, and is attributed to an agent, then
forwards the request. Every session Snowflake creates from that token -- including
Cortex Agents invoked through MCP and the tools they call -- is bound by the RSS.
"""

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import load_config
from .exchange import ExchangeError, TokenExchanger

log = logging.getLogger("mcp_rss_proxy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# Request headers passed through to Snowflake. Authorization is always replaced.
FORWARD_REQ_HEADERS = {"accept", "content-type", "mcp-session-id", "mcp-protocol-version"}
FORWARD_RESP_HEADERS = {"content-type", "mcp-session-id", "cache-control"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_config()
    client = httpx.AsyncClient(timeout=httpx.Timeout(cfg.upstream_timeout_s, connect=15))
    app.state.cfg = cfg
    app.state.client = client
    app.state.exchanger = TokenExchanger(cfg, client)
    app.state.allowed = {s.upper() for s in cfg.allowed_servers}
    log.info("proxy ready: account=%s role=%s servers=%s",
             cfg.account_url, cfg.role, sorted(app.state.allowed) or "ANY")
    yield
    await client.aclose()


app = FastAPI(lifespan=lifespan)


def _jsonrpc_error(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": message}},
    )


def _subject(request: Request) -> tuple[str, str] | None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    token = auth[7:].strip()
    token_type = request.headers.get("x-snowflake-authorization-token-type", "").upper()
    kind = "pat" if token_type == "PROGRAMMATIC_ACCESS_TOKEN" else "oauth"
    return token, kind


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/api/v2/databases/{db}/schemas/{schema}/mcp-servers/{name}")
async def mcp(db: str, schema: str, name: str, request: Request):
    st = request.app.state
    fqn = f"{db}.{schema}.{name}".upper()
    if st.allowed and fqn not in st.allowed:
        return _jsonrpc_error(403, f"MCP server {fqn} is not allowed by this proxy")

    subject = _subject(request)
    if subject is None:
        return _jsonrpc_error(401, "missing bearer token")
    subject_token, kind = subject

    body = await request.body()
    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQ_HEADERS}
    headers.setdefault("accept", "application/json, text/event-stream")
    headers.setdefault("content-type", "application/json")
    headers["X-Snowflake-Authorization-Token-Type"] = "OAUTH"
    url = f"{st.cfg.account_url}/api/v2/databases/{db}/schemas/{schema}/mcp-servers/{name}"

    # One retry with a fresh token if Snowflake rejects a cached one.
    for attempt in (1, 2):
        try:
            token = await st.exchanger.get(subject_token, kind)
        except ExchangeError as e:
            log.warning("exchange failed for %s: status=%s", fqn, e.status)
            return _jsonrpc_error(401 if e.status in (400, 401) else 502, str(e))

        headers["Authorization"] = f"Bearer {token}"
        upstream_req = st.client.build_request("POST", url, content=body, headers=headers)
        upstream = await st.client.send(upstream_req, stream=True)
        if upstream.status_code == 401 and attempt == 1:
            await upstream.aclose()
            st.exchanger.evict(subject_token)
            continue
        break

    log.info("forward %s -> %s", fqn, upstream.status_code)
    resp_headers = {k: v for k, v in upstream.headers.items()
                    if k.lower() in FORWARD_RESP_HEADERS}

    async def relay():
        try:
            # aiter_bytes decodes any gzip from Snowflake; content-encoding isn't forwarded.
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(relay(), status_code=upstream.status_code, headers=resp_headers)
