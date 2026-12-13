"""SQL for API keys and per-key usage. All statements are idempotent / parameterised."""

ISRAEL_DAY = "(now() AT TIME ZONE 'Asia/Jerusalem')::date"

DDL = """
CREATE TABLE IF NOT EXISTS api_keys (
  id serial PRIMARY KEY,
  name text NOT NULL,
  key_hash text NOT NULL UNIQUE,
  prefix text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz,
  last_used_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS api_keys_active_name ON api_keys (name) WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS api_key_usage (
  key_id integer NOT NULL,      -- 0 = anonymous (no FK on purpose)
  day date NOT NULL,            -- Israel-local
  channel text NOT NULL,        -- 'rest' | 'mcp' | 'ws' | 'ws-poll'
  endpoint text NOT NULL,       -- REST: 'GET /stop/by_code/{stop_code}'; MCP: tool name; WS: route template
  client text NOT NULL,         -- normalized User-Agent family
  auth_via text NOT NULL,       -- 'bearer' | 'x-api-key' | 'query' | 'anonymous'
  calls bigint NOT NULL DEFAULT 0,
  errors bigint NOT NULL DEFAULT 0,
  last_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (key_id, day, channel, endpoint, client, auth_via)
);
"""

AUTHENTICATE = """
SELECT id FROM api_keys WHERE key_hash = %s AND revoked_at IS NULL
"""

# Run by the background usage write, never on the request path.
TOUCH_KEY = """
UPDATE api_keys SET last_used_at = GREATEST(last_used_at, now()) WHERE id = %s
"""

IS_ACTIVE = "SELECT 1 FROM api_keys WHERE id = %s AND revoked_at IS NULL"

RECORD_USAGE = f"""
INSERT INTO api_key_usage (key_id, day, channel, endpoint, client, auth_via, calls, errors, last_at)
VALUES (%s, {ISRAEL_DAY}, %s, %s, %s, %s, 1, %s, now())
ON CONFLICT (key_id, day, channel, endpoint, client, auth_via) DO UPDATE SET
  calls = api_key_usage.calls + 1,
  errors = api_key_usage.errors + EXCLUDED.errors,
  last_at = now()
"""

INSERT_KEY = """
INSERT INTO api_keys (name, key_hash, prefix) VALUES (%s, %s, %s)
"""

LIST_KEYS = """
SELECT name, prefix, created_at, last_used_at, revoked_at FROM api_keys ORDER BY id
"""

REVOKE_KEY = """
UPDATE api_keys SET revoked_at = now() WHERE name = %s AND revoked_at IS NULL RETURNING id
"""

KEYS_FOR_STATS = """
SELECT id, name, prefix, revoked_at, last_used_at FROM api_keys ORDER BY id
"""

# Params: n (window length N, today inclusive). Days are Israel-local. Rows are read over
# max(N, 7) days so the 7d column is right for any N; each column then applies its own window.
# One row per key_id with usage in that range (id 0 = anonymous, no api_keys row).
STATS = f"""
SELECT u.key_id,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day = {ISRAEL_DAY}), 0) AS today,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - 7), 0) AS d7,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), 0) AS dn,
       COALESCE(SUM(u.errors) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), 0) AS errors,
       MAX(u.last_at) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int) AS last_at,
       COALESCE(array_agg(DISTINCT u.client) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), '{{}}') AS clients
FROM api_key_usage u
WHERE u.day > {ISRAEL_DAY} - GREATEST(%(n)s::int, 7)
GROUP BY u.key_id
ORDER BY u.key_id
"""

# Params: ids, n. Breakdown across all keys (active + revoked) with that name.
STATS_BY_NAME = f"""
SELECT u.channel, u.endpoint, u.client, u.auth_via,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day = {ISRAEL_DAY}), 0) AS today,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - 7), 0) AS d7,
       COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), 0) AS dn,
       COALESCE(SUM(u.errors) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), 0) AS errors,
       MAX(u.last_at) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int) AS last_at
FROM api_key_usage u
WHERE u.key_id = ANY(%(ids)s) AND u.day > {ISRAEL_DAY} - GREATEST(%(n)s::int, 7)
GROUP BY u.channel, u.endpoint, u.client, u.auth_via
HAVING COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - %(n)s::int), 0) > 0
    OR COALESCE(SUM(u.calls) FILTER (WHERE u.day > {ISRAEL_DAY} - 7), 0) > 0
ORDER BY dn DESC, u.channel, u.endpoint, u.client, u.auth_via
"""

# Params: key ids, days. One row per day, with the day's top endpoint.
STATS_DAILY = f"""
WITH per_endpoint AS (
  SELECT u.day, u.channel, u.endpoint, SUM(u.calls) AS calls, SUM(u.errors) AS errors
  FROM api_key_usage u
  WHERE u.key_id = ANY(%s) AND u.day > {ISRAEL_DAY} - %s::int
  GROUP BY u.day, u.channel, u.endpoint
)
SELECT day, SUM(calls) AS calls, SUM(errors) AS errors,
       (array_agg(channel || ' ' || endpoint ORDER BY calls DESC, endpoint))[1] AS top_endpoint
FROM per_endpoint
GROUP BY day
ORDER BY day DESC
"""
