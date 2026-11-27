-- Stricter ceiling: no "program usage", only USAGE on agents and MCP servers.
-- Blocks owner's-rights procedures too, since calling any procedure needs program usage.
USE ROLE ACCOUNTADMIN;
CREATE OR ALTER RESTRICTED SESSION SCOPE MCP_RSS_TEST.S.MCP_NO_PROCS AS $$
privilege_scopes:
  allowed_privileges:
    - privileges: [data read, object discovery]
      account: [all]
    - privileges: [usage]
      object_types: [agent, mcp server]
      account: [all]
role_scopes:
  allowed_roles: [MCP_RSS_TEST_ROLE]
  allow_role_switching: false
$$;
