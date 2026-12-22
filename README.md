# bus-api

Israel public transport API — stops, routes and real-time (SIRI) arrivals.

## Authentication

### Public quota (no key)

The hosted instance at `https://api.ginzburg.io/il_transport` can be used without a key: up to
**30 requests per minute per client IP**, REST and MCP together. Start with it:

```sh
curl https://api.ginzburg.io/il_transport/siri/get_routes_for_stop/5200
```

- Above the limit requests get `429` with `Retry-After`; those refusals do not use up the quota.
- Clients behind one shared IP (an office, a cloud provider's outgoing address) share the quota.
  An IPv6 client is counted by its /64.
- Every request counts, 404s and MCP protocol messages included: a fresh MCP session spends
  about 4 requests (initialize, initialized, tools/list, the call) on its first tool call. The
  Swagger page at `/` and `/openapi.json` are free.
- The vehicle-tracking WebSocket always needs a key.

### API key

If the public quota is not enough, email
[contact@benyamin.ginzburg.io](mailto:contact@benyamin.ginzburg.io) for a key. Requests with a
valid key are not rate limited. Send it as `Authorization: Bearer <KEY>` (or `X-API-Key: <KEY>`);
clients that cannot set headers (browser WebSockets, the ChatGPT connector) may use
`?api_key=<KEY>` instead.

```sh
curl -H "Authorization: Bearer <KEY>" https://api.ginzburg.io/il_transport/stop/by_code/5200
```

A REST/MCP request with an invalid or revoked key gets `401`; it does not fall back to the public
quota. A WebSocket with a missing or invalid key is refused before the handshake completes (clients
see an HTTP 403 handshake failure, not a close code); a key revoked while a WebSocket is open closes
it with code `1008`.

### Keyless access on your own instance

A self-hosted instance requires a key by default (`ANONYMOUS_RATE_LIMIT=0`). Set
`ANONYMOUS_RATE_LIMIT=N` to also serve REST and MCP requests that send no credential at all, up to
N per rolling minute per client IP, by the rules above. Once 10,000 keyless clients are within the
window, a new one gets `429` on its first request until idle ones age out. Keys are stored hashed.

Rate-limited (`429`) requests are not in `keys stats`; a WARNING line once a minute
summarizes them (by channel and number of clients). If the usage DB stalls, a separate
WARNING line counts the usage writes dropped. Admitted anonymous calls stay in `keys stats anonymous`.

The limit keys on the client IP. Behind nginx set `FORWARDED_ALLOW_IPS` (comma-separated
IPs/CIDRs, default `127.0.0.1`) to nginx's own address (give the nginx container a static IP),
and make nginx send `proxy_set_header X-Forwarded-For $remote_addr;`; otherwise every anonymous
client shares nginx's IP and one budget. Every trusted address may set the client IP through
that header, so trust a CIDR only for a network where nothing but trusted proxies can reach the
API's port: a whole shared docker network would let any container there spend (or exhaust)
another client's budget.

Upgrading: remove any `ALLOW_ANONYMOUS` line from the `.env` file first, since
pydantic-settings refuses unknown keys there.

### Managing keys

```sh
python -m israel_transport_api.keys create NAME     # prints the key once
python -m israel_transport_api.keys list
python -m israel_transport_api.keys revoke NAME
python -m israel_transport_api.keys stats [--days 30]            # one row per key
python -m israel_transport_api.keys stats NAME [--days 30]       # per channel/endpoint/client
python -m israel_transport_api.keys stats NAME --daily [--days 14]
```

In the Docker image the dependencies live in the project's uv environment, so run the CLI
through `uv` (the container's working directory is already inside the project):

```sh
docker exec -it <container> uv run python -m israel_transport_api.keys list
```

Usage is counted daily (Israel time) per key, channel (`rest`, `mcp`, `ws`, `ws-poll`),
endpoint or tool, client (User-Agent family) and auth method. `stats anonymous` shows
unauthenticated traffic.

## MCP interface

The same operations are exposed over the [Model Context Protocol](https://modelcontextprotocol.io)
via a streamable-HTTP server mounted on the FastAPI app at **`/mcp`** (so the full
URL is `<root_path>/mcp`). It shares the app's database connection and lifespan, so
nothing extra needs to be started — running the API serves the MCP endpoint too.

### Tools

| Tool | Description |
| --- | --- |
| `find_stop_by_code` | Find a stop by its public stop code (e.g. 5200). |
| `find_stop_by_id` | Find a stop by its internal GTFS stop id (e.g. 10846). |
| `search_stops_by_name` | Search stops by (partial) name — natural-language entry point. |
| `find_stops_by_parent_id` | List child stops / platforms of a parent station id. |
| `find_nearest_stops` | Find stops within a radius (meters) of a lat/lng point. |
| `find_route_by_id` | Get a route by its GTFS route id. |
| `search_routes` | Search lines by number (short name) or origin/destination city. |
| `get_available_routes_for_stop` | List routes that serve a stop code. |
| `get_arrivals_for_stop` | Real-time incoming routes/ETAs for a stop code. |
| `get_arrivals_for_stop_by_id` | Real-time incoming routes/ETAs for a GTFS stop id. |
| `get_vehicle_location` | Current GPS location of a specific inbound vehicle. |

### Connecting a client

This is a **streamable-HTTP** server, so point clients at the `/mcp` URL —
`https://api.ginzburg.io/il_transport/mcp` for the hosted instance (or `http://localhost:8000/mcp`
when running locally). Below are configs for the most popular MCP clients.

The configs send an API key. To use the hosted instance's [public quota](#public-quota-no-key)
instead, leave the key out entirely (the header, the `?api_key=` parameter or
`bearer_token_env_var`): a placeholder or empty key gets `401`.

#### Claude Code

```sh
claude mcp add --transport http israel-transport https://api.ginzburg.io/il_transport/mcp \
  --header "Authorization: Bearer <KEY>"
```

#### Claude Desktop

Easiest via the UI: **Settings → Connectors → Add custom connector**, then enter a name
and the `/mcp` URL; under advanced settings choose the sign-in method **API key** and
send it as `Authorization: Bearer`, using your key. (The same applies to claude.ai custom connectors.)

For older versions whose `claude_desktop_config.json` only speaks stdio, bridge with
[`mcp-remote`](https://www.npmjs.com/package/mcp-remote) (requires Node.js):

```json
{
  "mcpServers": {
    "israel-transport": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "https://api.ginzburg.io/il_transport/mcp",
        "--header", "Authorization:${AUTH_HEADER}"
      ],
      "env": {
        "AUTH_HEADER": "Bearer <KEY>"
      }
    }
  }
}
```

#### ChatGPT Desktop

ChatGPT connects to remote MCP servers as **custom connectors** (available on paid
plans). Enable **Settings → Connectors → Advanced → Developer mode**, then **Add custom
connector** and paste the server URL `https://api.ginzburg.io/il_transport/mcp?api_key=<KEY>` with
authentication set to **No authentication** (ChatGPT cannot send custom headers). ChatGPT cannot
run local stdio servers and requires a public **HTTPS** endpoint (note the `https://` — a
plain-`http` URL or `localhost` will not be accepted).

#### Codex

In `~/.codex/config.toml` (HTTP transport requires the rmcp client feature):

```toml
[features]
experimental_use_rmcp_client = true

[mcp_servers.israel-transport]
url = "https://api.ginzburg.io/il_transport/mcp"
bearer_token_env_var = "ISRAEL_TRANSPORT_API_KEY"   # export it with your key
```

#### VS Code (GitHub Copilot agent mode)

In `.vscode/mcp.json`:

```json
{
  "servers": {
    "israel-transport": {
      "type": "http",
      "url": "https://api.ginzburg.io/il_transport/mcp",
      "headers": { "Authorization": "Bearer <KEY>" }
    }
  }
}
```

#### Any other streamable-HTTP client

```json
{
  "mcpServers": {
    "israel-transport": {
      "type": "http",
      "url": "https://api.ginzburg.io/il_transport/mcp",
      "headers": { "Authorization": "Bearer <KEY>" }
    }
  }
}
```

### Security

DNS-rebinding protection (Host-header validation) is **off by default**, which suits
running behind a reverse proxy. To enable it, set `MCP_ALLOWED_HOSTS` (and optionally
`MCP_ALLOWED_ORIGINS`) as JSON arrays — `"host:*"` port wildcards are supported:

```
MCP_ALLOWED_HOSTS='["api.ginzburg.io", "localhost:*"]'
```
