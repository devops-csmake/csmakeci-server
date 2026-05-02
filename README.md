# csmakeci-server

Headless CI server for [csmake](https://github.com/your-org/csmake) workflows. Exposes a JSON/SSE REST API — no built-in UI. Pair with [csmakeci-ui](../csmakeci-ui) for a browser interface, or drive it entirely from the command line with `csmakeci-serverctl`.

## Requirements

- Python 3.9+
- `csmake` in `PATH` to execute real workflow runs (falls back to simulation if not found)

## Install

```sh
git clone https://github.com/your-org/csmakeci-server
cd csmakeci-server
pip install -e .
# or: uv sync
```

Dependencies: `flask`, `pyyaml` — installed automatically.

## Without installing

Both `python -m` and `uv run` work directly from the repo:

```sh
cd csmakeci-server

# Start the server
python -m csmakeci_server.cli serve

# Use the management CLI
python -m csmakeci_server.ctl list

# With uv, no prior sync needed
uv run python -m csmakeci_server.cli serve
uv run python -m csmakeci_server.ctl monitor
```

## Quick start

```sh
# Start the server (binds to http://127.0.0.1:8080 by default)
csmakeci-server serve

# Different host/port and a custom data directory
csmakeci-server serve --host 0.0.0.0 --port 9000 --data-dir /var/lib/csmakeci
```

The server creates a `data/` directory on first run containing the SQLite database (`csmakeci.db`).

## Registering pipelines

Drop `.csmakeci` files in a `workflows/` directory next to where you run the server and they are discovered on startup. You can also register pipelines at any time with `csmakeci-serverctl autoscan`:

```sh
csmakeci-serverctl autoscan ~/projects/myapp
```

This walks the given path recursively for `.csmakeci` files and registers them with the running server.

## csmakeci-serverctl

`csmakeci-serverctl` is the management CLI. It ships in the same install as the server and talks to it over HTTP.

```sh
# Point at a non-default server with --url (default: http://127.0.0.1:8080)
csmakeci-serverctl --url http://ci.internal:8080 list
```

### Commands

| Command | Description |
|---|---|
| `autoscan <path>` | Walk a directory, register all `.csmakeci` pipelines found |
| `list` | Print all registered pipelines with status and sparkline history |
| `status` | Print server stats: active runs, pass rate, average duration |
| `run <workflow>` | Trigger a pipeline run |
| `run <workflow> -f` | Trigger and stream the live log |
| `logs <run-id>` | Print logs for a finished run, or stream if still running |
| `monitor` | Live top-like view of all pipelines and active runs |

```sh
# Register all pipelines under your project tree
csmakeci-serverctl autoscan ~/projects/myapp

# See what's registered
csmakeci-serverctl list

# Trigger a run and follow the log
csmakeci-serverctl run build-and-test -f

# Watch everything live (refresh every 3s, q to quit)
csmakeci-serverctl monitor

# Faster refresh
csmakeci-serverctl monitor -n 1
```

## csmakeci-server CLI

| Command | Description |
|---|---|
| `csmakeci-server serve` | Start the API server |
| `csmakeci-server validate <file>` | Parse and validate a `.csmakeci` file |
| `csmakeci-server visualize <file>` | Start a local server and open the visualizer for a file |

## API overview

All endpoints return JSON. Base URL is `http://127.0.0.1:8080` by default.

| Method | Path | Description |
|---|---|---|
| GET | `/api/status` | Server version and stats |
| GET | `/api/workflows` | List workflows with stats and sparklines |
| POST | `/api/workflow/<name>/run` | Trigger a run |
| POST | `/api/autoscan` | Register pipelines found under a path |
| GET | `/api/runs` | List recent runs |
| GET | `/api/runs/<id>` | Run detail with steps and artifacts |
| GET | `/api/runs/<id>/log` | Full log lines |
| GET | `/run/<id>/stream` | Live log stream (SSE) |
| POST | `/api/runs/<id>/cancel` | Cancel a running run |
| GET | `/api/visualize` | Flow data for a workflow or file |
| GET | `/api/env` | List environment variables |
| POST | `/api/env` | Add an environment variable |
| DELETE | `/api/env/<id>` | Delete an environment variable |
| GET | `/api/search?q=` | Search workflows and runs |

## Data directory layout

```
data/
  csmakeci.db    # SQLite database (WAL mode)
```

## Security notes

- The server has no secrets knowledge — it never stores, encrypts, or proxies secret values. Secrets are managed in csmakeci-ui via its pluggable provider system.
- Runtime access to secrets during workflow execution is handled by `csmake` (the build tool), not this server.
- The server has no authentication. Run it on localhost or behind a reverse proxy with auth if exposing it to a network.
