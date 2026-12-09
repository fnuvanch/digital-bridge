# The Digital Bridge

The Digital Bridge connects the systems where incidents are raised (ServiceNow first) to specialist modules that can investigate them, starting with [ops-bridge-mcp](https://github.com/fnuvanch/ops-bridge-mcp). It pulls an incident, sends it to the right module, and writes what the module found back onto the ticket.

**Status: phase 1 of 4.** This phase is the first half of that: pulling incidents from ServiceNow into a local SQLite store, and showing them in a small console. Routing to modules, write-back and the gateway are later phases and do not exist yet.

## What works today

- A sync worker that pulls new and changed incidents through the ServiceNow Table API. Re-syncs are incremental, and a second sync of unchanged data inserts nothing.
- A circuit breaker and jittered retries around every ServiceNow call. During an outage the console keeps serving what is already stored.
- A local console (plain HTML and JS, no external assets) with an incident feed, sync status and breaker state.
- An offline mock ServiceNow with failure injection (429, 503, latency, hard down), so the whole demo and the tests run without a ServiceNow instance.

## Run the demo

```
python -m pip install -e ".[dev]"
python -m digital_bridge serve --with-mock
```

Open http://127.0.0.1:8400. `--with-mock` is the demo path: it starts a mock ServiceNow on 127.0.0.1:8410, seeded with 7 incidents, using random credentials generated on each run. The command prints a `curl` example on stderr for breaking the mock on purpose (for example `{"hard_down": true}` against `/admin/chaos`). The demo store is `data/bridge-demo.db`, which is deleted and recreated on every run (the mock mints new incident ids each time, so keeping it would duplicate rows) unless you set `BRIDGE_DB_PATH`, in which case your file is never touched. Demo audit lines go to `data/audit-demo.jsonl` (kept across runs) unless `BRIDGE_AUDIT_PATH` is set.

`--port` and `--mock-port` change the ports. Any `SNOW_*` variables in your environment are ignored in demo mode.

## Point it at a real ServiceNow instance

Leave out `--with-mock` and set these environment variables (names only; supply your own values):

- `SNOW_INSTANCE_URL`
- `SNOW_USERNAME`
- `SNOW_PASSWORD`

Without all three, `python -m digital_bridge serve` exits with an error rather than guessing. There are no default credentials anywhere in the code. This path has not been run against a real instance yet; a personal developer instance is planned for phase 4.

Optional settings: `BRIDGE_DB_PATH`, `BRIDGE_AUDIT_PATH`, `BRIDGE_POLL_INTERVAL_SECONDS` (finite, at least 1), `BRIDGE_SYNC_LOOKBACK_DAYS` (0 to 365), `BRIDGE_PAGE_SIZE` (1 to 1000). Out-of-range values are rejected at startup. Whitespace around the `SNOW_*` values is stripped, and an `http://` instance URL on a non-loopback host prints a cleartext-credentials warning.

## Security notes

- The console has **no authentication**. It binds to 127.0.0.1 by default and prints a warning if you choose another host. Do not expose it to a network. Requests whose `Host` is not 127.0.0.1, localhost or the bound host get a 400, and a `POST` carrying a cross-site `Origin` header gets a 403.
- Credentials come only from the environment. Audit lines (JSON, one per sync) go to stderr and `data/audit.jsonl`, and contain no credentials.

## Tests and the live drill

```
python -m pytest
python scripts/verify_live_stack.py
```

The drill starts real processes on free ports and prints one PASS or FAIL line per step: check the mock's 7 seeded incidents, first sync (7 inserted), second sync (0 inserted), a PATCHed incident (1 updated), an outage (breaker opens, stored cursor unchanged), recovery (breaker closes), and the console showing the 7 incidents. It needs no ServiceNow instance. CI runs both commands on Python 3.11 and 3.12.

## Phases

1. **Source and sync** (this phase): the mock ServiceNow, the adapter, the sync worker, the store, and a console incident feed.
2. **Modules and write-back:** the registry and MCP client, the router, [ops-bridge-mcp](https://github.com/fnuvanch/ops-bridge-mcp) triage, work-note write-back with de-duplication, and the outbox.
3. **Gateway and approvals:** the gateway MCP server, roles, pass-through module tools, and the approval queue.
4. **Real ServiceNow and the pitch:** a seed script for a real developer instance, the full README, a screenshot or GIF, and CI badges.

The design spec and implementation plans are in `docs/superpowers/`.
