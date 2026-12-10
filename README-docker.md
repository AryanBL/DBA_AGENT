# Deploying DBA Agent with Docker Compose

This guide explains how to build the image, deploy the project with
[docker-compose.yml](docker-compose.yml), and run the `dba-agent` CLI inside the
container. General product documentation (workflow stages, prompts, provider
tuning) stays in [README.md](README.md).

## What the Compose file provides

| Piece | Purpose |
| --- | --- |
| [Dockerfile](Dockerfile) | `python:3.12-slim` + the Docker **client** + the installed `dba-agent` package, `check_gateway.py`, and the offline test suite. |
| [.dockerignore](.dockerignore) | Keeps `.env`, `venv/`, `output/`, `.dba_agent/`, `.git`, and archives out of the build context. |
| [docker-compose.yml](docker-compose.yml) | One service (`dba-agent`) with a TTY, `env_file: .env`, two data bind mounts, and the host Docker socket. |
| `./output` → `/app/output` | Generated documents, traces, `llm-calls.jsonl`, SQL files. |
| `./.dba_agent` → `/app/.dba_agent` | Durable session state (resume after restart). |
| `/var/run/docker.sock` | Lets the CLI start/inspect database containers on the **host** daemon for SQL validation and `/execute-sql`. |

`.env` is injected as environment variables at run time and is **never baked
into the image**.

## Prerequisites

1. Docker Engine 24+ (or Docker Desktop) with Compose v2 (`docker compose version`).
2. Network access from your machine to the configured OpenAI-compatible gateway.
3. A configured `.env` in the project directory:

   ```bash
   cp .env.example .env
   # then edit .env: DBA_AGENT_BASE_URL, DBA_AGENT_MODEL, DBA_AGENT_API_KEY,
   # and DBA_AGENT_SQL_USER / DBA_AGENT_SQL_PASSWORD if you will run server SQL
   ```

   Compose treats a missing `.env` as optional (`required: false`), so the build
   and the offline commands still work — but every model call will fail without
   credentials.

## 1. Build

```bash
docker compose build          # or: docker compose build --no-cache
```

Rebuild whenever you change `dba_agent/`, `pyproject.toml`, or `Dockerfile`.

## 2. Run the interactive workspace (TUI)

```bash
docker compose run --rm dba-agent
```

This opens the full-screen workspace exactly as `dba-agent` does on the host:
session sidebar, conversation history, file previews, and the multiline
composer. Paste the opening description from [scenario.md](scenario.md) to start,
then use the same keys as documented in `README.md` (Enter sends, Shift+Enter
newline, Ctrl+N new session, Ctrl+B sidebar, Ctrl+Q exits).

`--rm` discards the one-off container when you exit; sessions and generated
files stay on the host in `.dba_agent/` and `output/`.

## 3. Run individual CLI commands

Append the subcommand after the service name:

```bash
docker compose run --rm dba-agent dba-agent --help

# Start a session (prints its UUID and the first questions)
docker compose run --rm dba-agent dba-agent new "A library tracks members, books, copies, and loans"

# Answer questions (reads from stdin) or from a JSON file
docker compose run --rm dba-agent dba-agent answer SESSION_UUID
docker compose run --rm dba-agent dba-agent answer SESSION_UUID --json answers.json

# Inspect / resume / revise / approve / generate
docker compose run --rm dba-agent dba-agent status  SESSION_UUID
docker compose run --rm dba-agent dba-agent continue SESSION_UUID
docker compose run --rm dba-agent dba-agent revise  SESSION_UUID "Each loan can have multiple renewals"
docker compose run --rm dba-agent dba-agent approve SESSION_UUID
docker compose run --rm dba-agent dba-agent sql     SESSION_UUID

# Execute the generated SQL (see section 5 for images and credentials)
docker compose run --rm dba-agent dba-agent execute-sql SESSION_UUID
docker compose run --rm dba-agent dba-agent execute-sql SESSION_UUID --database path/to/database.sqlite
docker compose run --rm dba-agent dba-agent verify-sqlite SESSION_UUID

# Housekeeping and token analysis
docker compose run --rm dba-agent dba-agent delete SESSION_UUID
docker compose run --rm dba-agent dba-agent usage
```

Notes:

- Add `-T` (`docker compose run --rm -T …`) when there is no terminal, e.g. in a
  script or CI job, so Compose does not try to allocate a TTY.
- `stdin` is attached by default, so interactive commands such as
  `answer` work; pipe a file into them for automation.
- `python -m dba_agent.cli …` works as an equivalent entry point, e.g.
  `docker compose run --rm dba-agent python -m dba_agent.cli new "…"`.

## 4. Long-running deployment

For a persistent container you can attach to later instead of a fresh one-off
container per command:

```bash
docker compose up -d                 # start in the background (TTY stays attached inside)
docker compose ps                    # status
docker compose exec -it dba-agent dba-agent          # open the workspace in the running container
docker compose exec -it dba-agent dba-agent status SESSION_UUID
docker compose logs -f dba-agent     # stdout/stderr of the background workspace
docker compose down                  # stop and remove the container (data volumes are kept)
```

Because `output/` and `.dba_agent/` are bind mounts, sessions survive
`down`/`up`, image rebuilds, and host reboots of the project files.

## 5. SQL validation and execution (Docker-in-Docker via socket)

The CLI only ever uses **already-local** images (`--pull=never`), so pull the
images you intend to use on the host before generating SQL:

```bash
docker pull postgres:16                     # PostgreSQL
docker pull mysql:8                         # MySQL
docker pull mariadb:lts                     # MariaDB
docker pull mcr.microsoft.com/mssql/server:2022-latest   # SQL Server
```

Requirements:

- `DBA_AGENT_SQL_USER` and `DBA_AGENT_SQL_PASSWORD` set in `.env` (server DBMS
  only) — restart any running container after editing `.env`.
- Optionally set `DBA_AGENT_SQL_VALIDATION_IMAGE` to pin the exact local image
  used for validation and automatic execution.
- SQLite needs no image: `/execute-sql … --database file.sqlite` writes a file
  next to the SQL, and `/verify-sqlite` runs an in-memory check.

Containers created by the agent are started **on the host daemon** through the
mounted socket, with no published ports. After a successful `execute-sql`, use
the returned `inspection_commands` (or `docker exec -it <container> …`) to list
tables and preview rows, and `docker ps` to see the container.

## 6. Tests and gateway diagnostics

```bash
# Offline test suite (no gateway, no Docker needed inside the container)
docker compose run --rm -T dba-agent python -m unittest discover -v

# Gateway connectivity: DNS/TCP/TLS + unauthenticated GET, then a real completion
docker compose run --rm dba-agent python check_gateway.py
docker compose run --rm dba-agent python check_gateway.py --chat
```

The suite currently reports the same two pre-existing failures as a native host
run (one `test_pipeline` repair-prompt assertion and one `test_trace`
StopIteration error); the remaining tests pass in both environments.

## 7. Data, logs, and traces

| Host path | Contents |
| --- | --- |
| `output/<uuid>/versions/vN/` | `requirements.md`, `dbms-choice.md`, Mermaid diagrams, `schema.sql`, `seed.sql`, … |
| `output/<uuid>/trace/` | Per-stage call inputs/outputs, validation and repair attempts |
| `output/llm-calls.jsonl` | Every model attempt, usage, cache status, error category |
| `.dba_agent/sessions/<uuid>.json` | Session state used for resume |

Keep these private: traces contain prompts, answers, and SQL, and credentials
are redacted but workflow data is not.

## Security notes

- **The mounted Docker socket is root-equivalent on the host.** Only run this
  stack with trusted code and trusted users; do not expose the service to
  untrusted input or multi-tenant use.
- The container runs as `root`, so files it creates under `output/` and
  `.dba_agent/` may be root-owned on Linux hosts. Fix ownership with
  `sudo chown -R "$USER:$USER" output .dba_agent` if needed.
- `.env` holds credentials and is already gitignored; it is passed at run time
  only. Never copy it into the image or commit it.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `input device is not a TTY` | Drop `-t` by adding `-T`: `docker compose run --rm -T dba-agent …`. |
| `Docker is not installed or is not on PATH` | Rebuild the image (`docker compose build`) so the Docker client is present. |
| `permission denied … /var/run/docker.sock` | Ensure the Docker daemon is running and your user can access the socket (`sudo usermod -aG docker $USER`, or Docker Desktop). |
| `No compatible local image found for <DBMS>` | Pull a compatible image on the **host** first (section 5), or set `DBA_AGENT_SQL_VALIDATION_IMAGE`. |
| Model calls fail with 401/404 or timeout | Set `DBA_AGENT_API_KEY`, `DBA_AGENT_BASE_URL`, `DBA_AGENT_MODEL` in `.env` and rerun; check with `python check_gateway.py --chat`. |
| `Set DBA_AGENT_SQL_USER and DBA_AGENT_SQL_PASSWORD in .env` | Fill both values in `.env`; `docker compose run` picks them up automatically on the next run. |
| Changed `.env` values seem ignored | The file is read when a container starts; start a new `run`/`up` (there is no live reload). |
| TUI looks garbled or has the wrong size | Use a modern terminal (256-color) and resize it; Compose forwards `TERM` via `${TERM:-xterm-256color}`. |
| Want to start clean | `docker compose down`, then remove `output/` and `.dba_agent/` on the host if you also want to discard sessions. |

## Command cheat sheet

```bash
docker compose build                       # rebuild the image
docker compose run --rm dba-agent          # interactive workspace
docker compose run --rm dba-agent dba-agent <subcommand>   # one-off CLI
docker compose run --rm -T dba-agent python -m unittest discover -v   # tests
docker compose up -d && docker compose exec -it dba-agent dba-agent   # persistent deploy
docker compose logs -f dba-agent           # background logs
docker compose down                        # stop and remove (keeps ./output and ./.dba_agent)
docker compose down --volumes              # also removes named volumes (bind mounts are untouched)
```
