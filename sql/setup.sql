-- Test fixture for the MCP RSS proxy. Everything is prefixed MCP_RSS_TEST.
-- Run as ACCOUNTADMIN:  snow sql -c <connection> -f sql/setup.sql
-- Tear down with sql/teardown.sql.

USE ROLE ACCOUNTADMIN;

CREATE WAREHOUSE IF NOT EXISTS MCP_RSS_TEST_WH WAREHOUSE_SIZE = XSMALL AUTO_SUSPEND = 60 INITIALLY_SUSPENDED = TRUE;
CREATE DATABASE IF NOT EXISTS MCP_RSS_TEST;
CREATE SCHEMA IF NOT EXISTS MCP_RSS_TEST.S;

CREATE OR REPLACE TABLE MCP_RSS_TEST.S.EVENTS (v STRING, written_by STRING, ts TIMESTAMP_LTZ);

-- Caller's rights: writes need the caller's INSERT, so an RSS without "data write" blocks them.
CREATE OR REPLACE PROCEDURE MCP_RSS_TEST.S.WRITE_EVENT_CALLER(V STRING)
  RETURNS STRING LANGUAGE SQL EXECUTE AS CALLER
AS 'BEGIN INSERT INTO MCP_RSS_TEST.S.EVENTS SELECT :V, ''caller'', CURRENT_TIMESTAMP(); RETURN ''inserted (caller rights)''; END;';

-- Owner's rights: writes use the owner's privileges, so only "program usage" in the RSS gates it.
CREATE OR REPLACE PROCEDURE MCP_RSS_TEST.S.WRITE_EVENT_OWNER(V STRING)
  RETURNS STRING LANGUAGE SQL EXECUTE AS OWNER
AS 'BEGIN INSERT INTO MCP_RSS_TEST.S.EVENTS SELECT :V, ''owner'', CURRENT_TIMESTAMP(); RETURN ''inserted (owner rights)''; END;';

-- Agent with the caller's-rights write procedure as a tool (agent-via-MCP path).
CREATE OR REPLACE AGENT MCP_RSS_TEST.S.WRITER_AGENT
  COMMENT = 'Test agent that writes events through a stored procedure'
  FROM SPECIFICATION $$
models:
  orchestration: auto
instructions:
  orchestration: "When asked to record an event, call the write_event tool exactly once with the given text. Report the tool result or error verbatim."
tools:
  - tool_spec:
      type: generic
      name: write_event
      description: "Records an event row. Input v is the event text."
      input_schema:
        type: object
        properties:
          v:
            type: string
            description: "Event text"
        required: [v]
tool_resources:
  write_event:
    identifier: MCP_RSS_TEST.S.WRITE_EVENT_CALLER
    type: procedure
    execution_environment:
      type: warehouse
      warehouse: MCP_RSS_TEST_WH
$$;

CREATE OR REPLACE MCP SERVER MCP_RSS_TEST.S.TEST_MCP
  FROM SPECIFICATION $$
tools:
  - name: "write_event_caller"
    title: "Write event (caller rights)"
    type: "GENERIC"
    identifier: "MCP_RSS_TEST.S.WRITE_EVENT_CALLER"
    description: "Insert an event row using caller's rights"
    config:
      type: "procedure"
      warehouse: "MCP_RSS_TEST_WH"
      input_schema:
        type: "object"
        properties:
          v:
            type: "string"
            description: "Event text"
  - name: "write_event_owner"
    title: "Write event (owner rights)"
    type: "GENERIC"
    identifier: "MCP_RSS_TEST.S.WRITE_EVENT_OWNER"
    description: "Insert an event row using owner's rights"
    config:
      type: "procedure"
      warehouse: "MCP_RSS_TEST_WH"
      input_schema:
        type: "object"
        properties:
          v:
            type: "string"
            description: "Event text"
  - name: "writer_agent"
    title: "Writer agent"
    type: "CORTEX_AGENT_RUN"
    identifier: "MCP_RSS_TEST.S.WRITER_AGENT"
    description: "Agent that records events through a stored procedure"
  - name: "sql"
    title: "SQL"
    type: "SYSTEM_EXECUTE_SQL"
    description: "Run read-only SQL"
    config:
      read_only: true
      warehouse: "MCP_RSS_TEST_WH"
$$;

-- Role the MCP user works under. Without the proxy it CAN write (INSERT + proc USAGE),
-- so any blocked write in the test is the RSS from the exchanged token doing it.
CREATE ROLE IF NOT EXISTS MCP_RSS_TEST_ROLE;
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_AGENT_USER TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON WAREHOUSE MCP_RSS_TEST_WH TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON DATABASE MCP_RSS_TEST TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON SCHEMA MCP_RSS_TEST.S TO ROLE MCP_RSS_TEST_ROLE;
GRANT SELECT, INSERT ON TABLE MCP_RSS_TEST.S.EVENTS TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON PROCEDURE MCP_RSS_TEST.S.WRITE_EVENT_CALLER(STRING) TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON PROCEDURE MCP_RSS_TEST.S.WRITE_EVENT_OWNER(STRING) TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON AGENT MCP_RSS_TEST.S.WRITER_AGENT TO ROLE MCP_RSS_TEST_ROLE;
GRANT USAGE ON MCP SERVER MCP_RSS_TEST.S.TEST_MCP TO ROLE MCP_RSS_TEST_ROLE;

-- Ceiling for MCP traffic: read + discovery + agent/MCP usage + program usage, no data write.
-- Program usage stays so the proc tools are callable; the caller's-rights INSERT should then
-- fail on the missing "data write", while the owner's-rights proc is expected to succeed.
CREATE OR ALTER RESTRICTED SESSION SCOPE MCP_RSS_TEST.S.MCP_NO_WRITE AS $$
privilege_scopes:
  allowed_privileges:
    - privileges: [data read, object discovery, program usage]
      account: [all]
    - privileges: [usage]
      object_types: [agent, mcp server]
      account: [all]
role_scopes:
  allowed_roles: [MCP_RSS_TEST_ROLE]
  allow_role_switching: false
$$;

-- Service user standing in for an MCP client identity.
CREATE USER IF NOT EXISTS MCP_RSS_TEST_USER TYPE = SERVICE
  DEFAULT_ROLE = MCP_RSS_TEST_ROLE DEFAULT_WAREHOUSE = MCP_RSS_TEST_WH
  DEFAULT_SECONDARY_ROLES = ();
GRANT ROLE MCP_RSS_TEST_ROLE TO USER MCP_RSS_TEST_USER;
