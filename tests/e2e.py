"""End-to-end check against the MCP_RSS_TEST fixture (sql/setup.sql).

Calls the same MCP tools twice with the same PAT:
  1. directly against Snowflake  -> writes are expected to succeed
  2. through the proxy           -> writes are expected to be blocked by the RSS
and reports what actually happened. Requires the proxy running (pixi run proxy).
"""

import json
import os
import sys
import tomllib
import uuid

import httpx

CFG = tomllib.load(open(os.environ.get("MCP_PROXY_CONFIG", "config.toml"), "rb"))
PAT = json.load(open(".secrets/pat.json"))[0]["token_secret"]
PATH = "/api/v2/databases/MCP_RSS_TEST/schemas/S/mcp-servers/TEST_MCP"
TARGETS = {
    "direct": CFG["account_url"] + PATH,
    "proxy": os.environ.get("PROXY_URL", "http://127.0.0.1:8787") + PATH,
}
HEADERS = {
    "Authorization": f"Bearer {PAT}",
    "X-Snowflake-Authorization-Token-Type": "PROGRAMMATIC_ACCESS_TOKEN",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def rpc(url: str, method: str, params: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = httpx.post(url, json=body, headers=HEADERS, timeout=600)
    text = r.text
    # tools/call answers as SSE; the last data: event is the JSON-RPC response.
    if "text/event-stream" in r.headers.get("content-type", ""):
        events = [l[5:].strip() for l in text.splitlines() if l.startswith("data:")]
        text = events[-1] if events else ""
    try:
        return {"http": r.status_code, **json.loads(text)}
    except json.JSONDecodeError:
        return {"http": r.status_code, "raw": text[:500]}


def summarize(resp: dict) -> str:
    if "error" in resp:
        return f"ERROR {resp['error'].get('message', '')[:220]}"
    if "raw" in resp:
        return f"HTTP {resp['http']} {resp['raw'][:220]}"
    result = resp.get("result", {})
    content = result.get("content") or []
    text = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    flag = "TOOL-ERROR " if result.get("isError") else ""
    return f"{flag}{text[:220]}".replace("\n", " ")


def main() -> int:
    run = uuid.uuid4().hex[:8]
    for label, url in TARGETS.items():
        print(f"\n=== {label} ===")
        tools = rpc(url, "tools/list", {})
        names = [t["name"] for t in tools.get("result", {}).get("tools", [])]
        print("tools/list:", names or summarize(tools))
        ctx = rpc(url, "tools/call", {"name": "sql", "arguments": {"sql":
            "select current_role() r, sys_context('SNOWFLAKE$CURRENT','AGENT_TYPE') at, "
            "sys_context('SNOWFLAKE$SESSION','ACTIVE_RESTRICTED_SESSION_SCOPES') rss"}})
        print("session context:", summarize(ctx))
        for tool in ("write_event_caller", "write_event_owner"):
            out = rpc(url, "tools/call", {"name": tool, "arguments": {"v": f"{label}-{run}"}})
            print(f"{tool}:", summarize(out))
        out = rpc(url, "tools/call", {"name": "writer_agent", "arguments":
            {"text": f"Record the event '{label}-agent-{run}'."}})
        print("writer_agent:", summarize(out))

    rows = rpc(TARGETS["direct"], "tools/call", {"name": "sql", "arguments": {"sql":
        f"select v, written_by from MCP_RSS_TEST.S.EVENTS where v like '%{run}' order by ts"}})
    print("\n=== rows written in this run ===\n", summarize(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
