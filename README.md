# mcp-rss-proxy

> **⚠️ PROTOTYPE — not production-ready.** This is an experimental proof of concept, not a
> supported Snowflake product. It has been validated against a single test account only,
> has no TLS, auth hardening or rate limiting of its own, and may break as the underlying
> Snowflake features evolve. Review, harden and test before any real use.

A small reverse proxy that puts a **Restricted Session Scope (RSS)** on traffic to a
[Snowflake-managed MCP server](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-mcp),
using [OAuth token exchange](https://docs.snowflake.com/en/user-guide/oauth-token-exchange).

**Use case:** let Cortex Agents run stored procedures when users work in Snowflake
(Snowsight, CoWork, REST API), but block procedure execution — or just procedure writes —
when the call comes through MCP, including Cortex Agents invoked *through* MCP.

An admin-managed RSS on a session policy can't do this: it applies to every agent-active
session for a user and can't tell MCP apart from native agents (MCP sessions report
`AGENT_TYPE = CORTEX_LITE_AGENT`, same as other lite agents). A **token-bound RSS** can,
because the ceiling travels with the token only the MCP path uses.

## How it works

```
MCP client ──(own Snowflake token)──▶ proxy ──(/oauth/token exchange)──▶ Snowflake
                                        │      scope=session:role:<role>
                                        │      authorization_details=[RSS]
                                        │      act={"type":"agent"}
                                        ▼
                         managed MCP endpoint, called with the exchanged token
```

1. The MCP client calls the proxy at the same path as the Snowflake endpoint:
   `POST /api/v2/databases/{db}/schemas/{schema}/mcp-servers/{name}`, with its own
   Snowflake OAuth access token or PAT as the bearer token.
2. The proxy exchanges that token for a delegated token that is pinned to one role (no
   secondary roles), bound to the configured RSS, and attributed to an agent.
3. The proxy forwards the request with the delegated token and streams the response
   (JSON or SSE) back.

Every session Snowflake creates from the delegated token is bound by the RSS — the direct
MCP tool calls *and* the tool calls a Cortex Agent makes when invoked through MCP. The RSS
can't be changed or escalated from inside the session.

Exchanged tokens last one hour and have no refresh token. The proxy caches them per client
token (keyed by a hash, never stored in the clear), refreshes them 5 minutes before expiry,
and retries once with a fresh token on a `401`. Neither token is logged.

## Tested behavior

Validated end to end against a real account with the fixture in `sql/setup.sql`, same PAT
for every call:

| Call | Direct to Snowflake | Proxy, RSS without `data write` | Proxy, RSS without `program usage` |
|---|---|---|---|
| Caller's-rights write proc (MCP `GENERIC` tool) | writes | **blocked** | **blocked** |
| Owner's-rights write proc (MCP `GENERIC` tool) | writes | writes | **blocked** |
| Cortex Agent via MCP → caller's-rights write proc | writes | **blocked** | **blocked** |

Takeaways:

- Owner's-rights procedures write with the owner's privileges, so an RSS without
  `data write` doesn't stop them. Either convert them to `EXECUTE AS CALLER` /
  `EXECUTE AS RESTRICTED CALLER`, or leave `program usage` out of the RSS.
- `SYS_CONTEXT('SNOWFLAKE$SESSION','ACTIVE_RESTRICTED_SESSION_SCOPES')` in an MCP
  session shows the scope with `"source": "CREDENTIAL"`.

## Requirements

- [pixi](https://pixi.sh)
- A Snowflake account with Snowflake-managed MCP servers and Restricted Session Scopes
- For the test fixture: [Snowflake CLI](https://docs.snowflake.com/en/developer-guide/snowflake-cli/index)
  and a role that can create users, roles, databases, agents and MCP servers (ACCOUNTADMIN)

## Quick start

```bash
pixi install
cp config.example.toml config.toml   # set account_url, role, rss
pixi run proxy                       # listens on http://127.0.0.1:8787
```

Point MCP clients at the proxy instead of Snowflake:

```
http://127.0.0.1:8787/api/v2/databases/<DB>/schemas/<SCHEMA>/mcp-servers/<NAME>
```

Clients send their usual `Authorization: Bearer <token>`. For a PAT, also send
`X-Snowflake-Authorization-Token-Type: PROGRAMMATIC_ACCESS_TOKEN`; anything else is
treated as an OAuth access token.

## Configuration

`config.toml` (path overridable with `MCP_PROXY_CONFIG`):

| Key | Required | Description |
|---|---|---|
| `account_url` | yes | `https://<org>-<account>.snowflakecomputing.com` (hyphens, not underscores) |
| `role` | yes | Role pinned into every exchanged token. Must be granted to the user. |
| `rss` | yes | Predefined scope (e.g. `SNOWFLAKE$DATA_READ_WITH_AI`), FQN of an RSS object, or multi-line inline YAML |
| `act_sub` | no | Agent label recorded on the session for auditing. Self-asserted, not a control. |
| `allowed_servers` | no | `["DB.SCHEMA.NAME", ...]`; requests to other MCP servers get `403`. Empty = any. |
| `refresh_margin_s` | no | Seconds before expiry to re-exchange (default 300) |
| `upstream_timeout_s` | no | Upstream timeout (default 900, matching the 15-minute `tools/call` limit) |

### Example scopes

No procedures at all through MCP (also blocks owner's-rights procedures):

```sql
CREATE OR ALTER RESTRICTED SESSION SCOPE gov.scopes.mcp_no_procs AS $$
privilege_scopes:
  allowed_privileges:
    - privileges: [data read, object discovery]
      account: [all]
    - privileges: [usage]
      object_types: [agent, mcp server]
      account: [all]
role_scopes:
  allowed_roles: [MCP_ROLE]
  allow_role_switching: false
$$;
```

Procedures allowed, but no direct writes (only effective for caller's-rights procedures):

```sql
CREATE OR ALTER RESTRICTED SESSION SCOPE gov.scopes.mcp_no_write AS $$
privilege_scopes:
  allowed_privileges:
    - privileges: [data read, object discovery, program usage]
      account: [all]
    - privileges: [usage]
      object_types: [agent, mcp server]
      account: [all]
$$;
```

Note: `CREATE OR REPLACE RESTRICTED SESSION SCOPE` isn't allowed; use `CREATE OR ALTER`.
Changes to a named RSS apply immediately to every token already bound to it.

## Running the end-to-end test

```bash
snow sql -c <connection> -f sql/setup.sql        # fixture: MCP_RSS_TEST* objects
snow sql -c <connection> -f sql/strict_rss.sql   # optional: MCP_NO_PROCS scope

# PAT for the fixture's service user, stored locally (gitignored)
mkdir -p .secrets && chmod 700 .secrets
snow sql -c <connection> --format json -q \
  "ALTER USER MCP_RSS_TEST_USER ADD PROGRAMMATIC ACCESS TOKEN MCP_RSS_TEST_PAT
   ROLE_RESTRICTION = 'MCP_RSS_TEST_ROLE' DAYS_TO_EXPIRY = 2" > .secrets/pat.json
chmod 600 .secrets/pat.json

pixi run proxy        # terminal 1
pixi run test-e2e     # terminal 2
```

The test calls the same tools directly and through the proxy, then lists the rows that
were actually written. The service user needs a network policy that allows your IP to use
a PAT (an account-level policy works).

Clean up with `snow sql -c <connection> -f sql/teardown.sql`.

## Security considerations

- **The proxy only helps if MCP users can't bypass it.** Anyone holding a valid client token
  can call the MCP endpoint directly or exchange it themselves for a token without an RSS.
  Pair the proxy with controls that force MCP traffic through it, for example:
  - a network policy on MCP users that only allows the proxy's egress IP, and/or
  - an authentication policy (`SECURITY_INTEGRATIONS`, `AUTHENTICATION_METHODS`) that limits
    MCP users to the integration the proxy uses.
- **Run it behind TLS.** The proxy itself listens on plain HTTP on localhost. Put it behind a
  TLS-terminating load balancer or ingress, and add rate limiting there.
- **Keep the subject token in the trusted tier.** Don't hand client tokens to agents, prompts
  or logs.
- **`act` is an audit label only.** Snowflake records it as supplied and doesn't verify it.
  Access control comes from the role in `scope` and the RSS.
- **SaaS MCP clients** (Claude, ChatGPT, ...) don't perform token exchange themselves; they
  have to be pointed at the proxy URL.

## Not yet tested

- External OAuth access tokens as the client token (only PATs were tested end to end).
- MCP schemas bound to an External OAuth integration with `OAUTH_AUTHORIZATION_SERVER`; that
  binding only accepts tokens from the bound issuer and may reject exchanged tokens.
- Token types `urn:snowflake:token-type:wif` (workload identity), which `exchange.py` supports.

## Project layout

```
mcp_rss_proxy/
  app.py        FastAPI app: routing, header handling, streaming relay
  exchange.py   token exchange + cache
  config.py     config loading
tests/e2e.py    direct vs. proxy comparison against the fixture
sql/            fixture setup, strict scope, teardown
```

## License

MIT — see [LICENSE](LICENSE).
