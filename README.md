# DBA Agent

An LLM-powered, command-line assistant that develops relational database designs from natural-language requirements through a **six-stage, persisted and versioned workflow**. This is an educational implementation aligned to the DBA Agent Database Laboratory specification; it is not a production database migration service.

## What is implemented

1. **Intake:** Ask an OpenAI-compatible model to structure the user's description (actors, entities, processes, requirements, ambiguities).
2. **Interview:** Ask questions spanning seven required categories, record answers, ask at least one follow-up round, and let the model assess readiness with deterministic validation guards.
3. **DBMS selection:** Choose from PostgreSQL, MySQL/MariaDB, SQLite and SQL Server, including a comparison table and rejection reasons.
4. **Documentation:** Validate one structured design model, then deterministically render requirements, DBMS decision, Mermaid ER diagrams, logical schema, normalization analysis and assumptions.
5. **Revision:** Convert natural-language changes to an updated full model, regenerate the affected documents, preserve prior version folders, record a change log and invalidate previous approval.
6. **SQL.** Require explicit approval, generate DBMS-specific `schema.sql` and `seed.sql`, and test the scripts together in an isolated database before saving them. A separate user command applies the saved files to a running server container or a selected SQLite file.

**Limitations:** Kilo Gateway connectivity and the opening structured workflow have been tested against the live `kilo-auto/free` endpoint, but the complete included test scenario has not been run end to end against a hosted model. Server execution requires an existing running container and a locally available image. Structural checks cannot prove 3NF, completeness, performance, or that generated SQL faithfully implements every rule. The final scenario run, architecture report and critique report remain separate submission tasks.

## Requirements

- Python 3.10+.
- Network access to the configured OpenAI-compatible gateway and credentials for its selected model.
- The transport remains compatible with other **OpenAI-compatible `/chat/completions` endpoints**; no LangChain dependency.
- SQLite is included with Python. Generating SQL for a server DBMS requires Docker and a local image for that DBMS. The offline tests run without Docker.

## Installation

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
python -m pip install -e .
python -m unittest discover -v
```

## Provider configuration

The defaults use the configured gateway's DeepSeek V4.1 Flash model ID. Override the endpoint and exact model ID with environment variables. `.env.example` is a reference and is **not auto-loaded**.

```bash
export DBA_AGENT_BASE_URL="https://api.gapgpt.app/v1"
export DBA_AGENT_MODEL="gapgpt-deepseek-v4.1-flash"
# Set DBA_AGENT_API_KEY privately in your shell or secret manager.
# optional:
export DBA_AGENT_OUTPUT_DIR="output"
export DBA_AGENT_STATE_DIR=".dba_agent/sessions"
```

On PowerShell:

```powershell
$env:DBA_AGENT_BASE_URL="https://api.gapgpt.app/v1"
$env:DBA_AGENT_MODEL="gapgpt-deepseek-v4.1-flash"
# Set DBA_AGENT_API_KEY privately in your environment.
```

`DBA_AGENT_BASE_URL`, `DBA_AGENT_MODEL`, and `DBA_AGENT_API_KEY` configure the provider without source changes. The gateway must support `/chat/completions`. `KILO_API_KEY` remains a legacy fallback when `DBA_AGENT_API_KEY` is unset. Keys are sent in the Authorization header, excluded from configuration representations, and redacted from new call and validation logs and errors. Inputs and outputs still contain workflow data. Existing historical logs are left intact.

Provider model names are gateway-specific. The DeepSeek ID above comes from the project's existing configuration and has not been verified with a live paid request. Set both URL and model to switch back to another gateway.

Set `DBA_AGENT_REASONING_EFFORT` in your local `.env` and restart the app to change thinking effort. Use a value supported by your gateway and model, such as `low` or `high` for DeepSeek Flash. Leave the setting blank to use the provider default.

`DBA_AGENT_CONNECT_TIMEOUT` sets the socket timeout for connection setup, including the TLS handshake. It defaults to 15 seconds and is capped by `DBA_AGENT_TIMEOUT`, which applies after the connection is established. If TLS stalls on a direct connection, the client tries another DNS address when available. Connection failures pause briefly before retrying. Use `/continue` to resend saved input after connectivity returns.

Run the gateway diagnostic from the same terminal or environment as the agent:

```bash
python check_gateway.py
python check_gateway.py --chat
```

The first command reports DNS, TCP, and TLS results for each resolved address and makes an unauthenticated GET to the gateway. Any HTTP status confirms HTTPS reachability. The second command sends a small completion with the configured model and credentials, if set, and requires a valid chat response. Use `--timeout 30` to test a longer connection setup timeout.

On HTTP 429, the client honors the gateway's `Retry-After` header within the configured attempt limit. Without a usable header, it waits 30 seconds before a retry and doubles the wait for subsequent rate limits up to two minutes. If the gateway asks for a longer wait, the client reports it so you can resume the saved stage after that wait.

## Token efficiency and usage

Each `output/llm-calls.jsonl` entry includes its session ID, provider `usage`, normalized `accounting`, `usage_source`, and error category. Provider prompt/completion counts take precedence individually. Missing counts use a UTF-8 byte length divided by four approximation, rounded up. Estimates include request serialization and cannot reproduce model-specific tokenization, hidden reasoning, billing, or charges for failed network attempts. Cache hits count as calls with zero new provider tokens. Client totals are available as `LLMClient.totals` and `session_totals`; cumulative session totals survive restarts in session `metadata.usage`. Old sessions begin accounting from their next call.

Interview history remains complete in session state. A deterministic summary interns identical answer lines once and represents recent answers using fact and question indexes. It includes established facts, prior coverage judgments, unresolved topics, contradictions, original intake, and previously asked questions. Coverage is reassessed by the model. No answers are truncated. The latest summary is saved in `metadata.interview_summary`.

After an answered round, one model call assesses coverage and returns the next 1–3 targeted follow-up questions. Full requirements are requested only when the model judges the interview ready and at least two rounds have been answered. This avoids sending the full interview context twice between rounds and repeatedly generating requirements that cannot yet be accepted. Assessment and questions are validated together before saving; `/continue` can retry failures using the saved answers. Older saved assessments still support generating questions separately. Restart a running app after updating code or `.env` settings.

Completed requirements replace intake in later stages. Design and revision calls send only the selected DBMS instead of repeating its comparison report. Revisions retain the full model because arbitrary changes must propagate consistently across the entire design. An omitted DBMS choice in a revision response preserves the local complete choice. SQL generation sends table definitions, business rules, assumptions, ambiguities, and transaction/business requirements, omitting normalization and functional-dependency prose.

During SQL generation, the selected engine runs the schema and seed in a fresh database with constraints enabled. SQLite also checks stored values against common declared types. On failure the model receives the database error, the affected statements, and any related definitions. The first repair call gives the full patch instructions. Later calls use a shorter prompt. The program applies only patches to the listed statement IDs and tests the complete pair again. `DBA_AGENT_MAX_SQL_ATTEMPTS` bounds generation and repair attempts. `DBA_AGENT_LLM_ATTEMPTS` bounds retries for network, JSON, and response validation errors.

Server validation uses a disposable Docker container with temporary credentials. Validation and automatic execution both run `docker image ls` to find a compatible local image. They accept versioned tags and prefer MySQL to MariaDB when both are installed. Set `DBA_AGENT_SQL_VALIDATION_IMAGE` to select a specific already-local image for both steps. SQL Server validation passes `ACCEPT_EULA=Y` to its disposable container. SQL Server execution passes `ACCEPT_EULA=Y` to its container. SQLite validation runs in memory.

The cache lives only in the current `LLMClient` process. Keys hash actual serialized inputs, prompt contents, stage, model, base URL and credential identity. Service calls additionally hash full requirements, DBMS choice, authoritative design and version without transmitting that context. Changed inputs cannot hit the old entry. Cached JSON is revalidated and copied before returning. Invalid stage responses are excluded, and failed SQL validation clears the cache. Set `DBA_AGENT_CACHE_ENABLED=0` to disable it. The request temperature is 0.5, so repeated requests can produce different responses.

On the existing library call data, compact payload bytes fell 34.7% for an assessment, 12.0% for a revision, and 31.0% for SQL generation inputs reconstructed from the saved model. Approximate input counts fell from 7,404 to 4,838, 9,495 to 8,354, and 7,971 to 5,504 respectively. These measurements compare payloads only, excluding system prompts and responses, and are not provider billing measurements.

## Running the CLI

Open the interactive workspace from the project directory:

```bash
source venv/bin/activate
dba-agent
```

Use the activation path for your environment (`venv` or `.venv`). The full-screen workspace has a session sidebar, conversation history, generated-file previews, and a multiline composer. Type a system description to start, or select a saved session in the sidebar. Paste the opening description from [scenario.md](scenario.md) for the library scenario. Enter sends a message, Shift+Enter inserts a newline, Ctrl+N starts a session, Ctrl+B toggles the sidebar, and Ctrl+Q exits. Completed interview rounds and workflow checkpoints are saved automatically.

Answer interview questions in the composer. Each conversation message has a Copy button, and generated SQL commands have separate copy buttons. When a design is ready, select a file to preview it, type a revision request, or use `/approve`. After approval, use `/sql` to generate both files. Set `DBA_AGENT_SQL_USER` and `DBA_AGENT_SQL_PASSWORD` in `.env` for server databases, then restart the app. Run `/execute-sql` to start a fresh container, create a database and login, and apply both files. The app displays the database and container names. Use `/sql-commands` after a successful container run to show the commands for listing tables and previewing rows again. For SQLite, `/execute-sql` creates a database file beside the SQL files. Use `/execute-sql CONTAINER DATABASE USER` or `/execute-sql DATABASE_FILE` to select an existing server target or a specific SQLite path. `/verify-sqlite` runs an in-memory check. `/continue` resumes an interrupted model stage. `/help` lists all commands.

While the model is working, press Esc or select **Stop**. The session keeps the last completed stage and the submitted input. Select the session and enter `/continue` to send that input to the model again, including after an app restart. For individual CLI commands, press Ctrl+C and use `dba-agent continue SESSION_UUID`. Stopping disconnects the local request. The provider may still finish processing it.

Use `dba-agent interactive` to open the workspace explicitly. The individual commands below also work for scripts and direct session access.

To delete one saved session, use its UUID from the resume list:

```bash
dba-agent delete SESSION_UUID
```

In the workspace, select a session and type `/delete`, then confirm the dialog. This removes the persisted session record. Generated files under `output/SESSION_UUID/` are retained so design artifacts remain available.

```bash
# 1. Start a new session (the tool prints its UUID and first questions)
python -m dba_agent.cli new "A library tracks members, books, copies, and loans"

# 2. Reply to the questions using the session UUID returned above
python -m dba_agent.cli answer SESSION_UUID

# 3. Answer at least one follow-up round; repeat until DESIGN_READY
python -m dba_agent.cli answer SESSION_UUID

# 4. Read the six generated Markdown documents under output/SESSION_UUID/versions/v1/
python -m dba_agent.cli status SESSION_UUID

# 5. Optional: change the design in natural language
python -m dba_agent.cli revise SESSION_UUID "Each loan can have multiple renewals"

# 6. Approve the CURRENT version explicitly
python -m dba_agent.cli approve SESSION_UUID

# 7. Generate schema.sql and seed.sql
python -m dba_agent.cli sql SESSION_UUID

# 8. Create a database from the generated files using the shared credentials in .env
python -m dba_agent.cli execute-sql SESSION_UUID

# Or load an existing server database using its login
python -m dba_agent.cli execute-sql SESSION_UUID --container CONTAINER --database DATABASE --user USER

# Or, for SQLite, write to a database file selected by the user
python -m dba_agent.cli execute-sql SESSION_UUID --database path/to/database.sqlite

# Optional SQLite in-memory check
python -m dba_agent.cli verify-sqlite SESSION_UUID
```

Execution runs `schema.sql` first and `seed.sql` after the schema succeeds. Automatic server execution uses an already-local image and creates a container with no published ports. A successful run leaves the container running for access through `docker exec`. SQLite uses Python's built-in driver. If you supply an existing target, use an empty database you intend to modify.

`python -m dba_agent.cli continue SESSION_UUID` resumes an interrupted LLM stage. `answer --json answers.json` accepts an object whose keys **exactly** match the displayed question texts.

## Session output and execution traces

```text
.dba_agent/sessions/<uuid>.json         # durable session state
output/
  llm-calls.jsonl                       # every LLM attempt and response/error
  token-usage-per-second.jsonl
  sql-validation.jsonl                  # SQL validation errors, if any
  <uuid>/
    changelog.md
    versions/
      index.json                        # active version, snapshot paths and revision requests
      v1/
        requirements.md
        dbms-choice.md
        conceptual-model.md
        logical-schema.md
        normalization.md
        assumptions.md
        schema.sql                      # only after approval and SQL command
        seed.sql
      v2/                               # appears following a revision
        ... six revised Markdown files
        schema.sql / seed.sql           # regenerated only after v2 approval
    trace/
      manifest.json
      01_intake/call_001/
      02_interview/
        round_001/
          questions/call_001/
          answers.json
          assessment/call_001/
          result.json
        round_002/
          questions/source.json
          answers.json
          assessment/call_001/
          result.json
      03_dbms_selection/call_001/
      04_design/call_001/
      05_revision/call_001/
      06_sql/v1/
        run_001/
          result.json
          generation/
            call_001/
            schema.sql
            seed.sql
            scripts.json
          validation/
            attempt_001/{result.json,error.json}
            attempt_002/result.json
          repairs/
            attempt_001/
              call_001/
              patches.json
              seed_after.sql
              validation_result.json
          final/scripts.json
        execution/attempt_001/result.json
```

The versions index starts empty. The first completed design publishes `versions/v1/`, and each successful revision adds the next numbered folder. Index paths are relative to the session output directory. Running `continue` on an older session indexes its existing `v1/`, `v2/`, and later folders in place. In the terminal, `/review` lists files from every version, newest first.

Trace folders appear as the workflow reaches each step. The manifest identifies the session, trace format version, and stage folders. References between trace files are relative to the session's `trace/` directory. Paths under `published_artifacts` are the application paths of the generated files.

**LLM calls.** Open any `call_NNN/input.json` for the prompt text, the structured user payload, and the actual request body, including all messages in order and any retry correction. `output.json` contains raw content, parsed response fields, provider token usage when available, and separate parsing and validation errors. `metadata.json` has the timestamps, duration, prompt hash, cache status, validation outcome, and retry link. A cache hit retains the original raw content and records zero new provider tokens. `result.json` shows what the service did with the response, including the state, version, and artifact paths when applicable. Call numbers are local to the directory that contains them. An attempt interrupted by process exit can have input and in-progress metadata with no output. Resuming the session allocates a new call directory.

**Gateway diagnostics.** For a failed model call in any stage, open `call_NNN/output.json` and check `gateway.phase`, `http_status`, and `error`. A `dns` phase records the resolver error and the actual connection host, which may be a proxy. Other phases include connection setup, a direct TLS handshake, sending the request, waiting for response headers, reading the response body, and decoding provider JSON. Check `metadata.json` for elapsed time and retry details, or search `output/llm-calls.jsonl` by session ID and stage to compare attempts. Gateway details come from the request itself. Cache hits have no gateway entry beyond a null value.

**Interview rounds.** In `02_interview/round_NNN/`, follow `questions/call_NNN/` or the `assessment_call` reference in `questions/source.json`. The latter points to the assessment of the preceding round when that response supplied the follow-up questions. `answers.json` shows the answers as persisted. Open `assessment/` to see the summary actually sent for assessment. The round's `result.json` shows the updated summary, pending questions, and completion outcome, including a stop at the configured maximum.

**SQL generation, validation, and repair.** Open `06_sql/vN/run_NNN/generation/` for the initial scripts and model call. In `validation/attempt_NNN/`, `result.json` records the DBMS, checks performed, and scripts used. On failure, `error.json` contains the exact engine diagnostic when available, its classification, the failed statement, and the related SQL selected for repair. Statement indexes are zero-based. Editable IDs such as `seed:2` use one-based statement numbers. Open `repairs/attempt_NNN/call_NNN/` for the full or follow-up repair prompt and response. The repair's `patches.json` links the triggering validation and both script snapshots, and lists the returned IDs, modified IDs, and patch application error if any. Unchanged scripts reuse the previous snapshot. `validation_result.json` links to the revalidation or records why it was skipped. Validation and repair directories count independently. `workflow_attempt` ties them to the same loop iteration. `final/scripts.json` links the validated snapshots and published SQL paths. Explicit execution and SQLite verification are recorded in `execution/attempt_NNN/` with the target, file paths, and counts or error when available.

**Configuration and retention.** Tracing uses `DBA_AGENT_OUTPUT_DIR` and is enabled automatically. There are no new settings. Older sessions start producing traces when they resume relevant work. Trace files redact configured credentials and common credential formats, and contain the remaining workflow data, including prompts, answers, and SQL. Keep the output directory private. Session deletion retains traces with the generated files. If a trace file cannot be written, the application emits a warning and continues the underlying operation.

## Design and extension points

- `dba_agent/session.py`: state transitions, version snapshots, approval and atomic persistence.
- `dba_agent/interview.py`: seven mandatory categories and Markdown requirements renderer.
- `dba_agent/model.py`: structured DBMS/design validation.
- `dba_agent/config.py`: environment-based settings.
- `dba_agent/llm.py`: provider adapter, prompt file loading, JSON response parsing, per-attempt logs.
- `dba_agent/trace.py`: per-session trace paths, artifact writing, snapshots, and credential redaction.
- `dba_agent/service.py`: orchestration, checkpoint/retry, revision and SQL pipeline.
- `dba_agent/render.py`: deterministic file output and Mermaid diagrams.
- `dba_agent/sql.py`, `dba_agent/sql_validation.py`, and `dba_agent/sql_statements.py` handle SQLite execution, conflict detection, and statement-level repairs.
- `dba_agent/docker_sql.py`: local-image checks and container execution with `psql`, `mysql`/`mariadb`, or `sqlcmd`.
- `dba_agent/docker_validation.py` runs native validation in disposable database containers.
- `dba_agent/cli.py`: command-line interface.
- `dba_agent/prompts/`: human-readable prompts for each model task.
- `tests/`: deterministic offline tests, including executable SQLite SQL.
- `docs/implementation-guide.md`: detailed architecture and explanation.

To support another API protocol, create a new transport adapter implementing the interface of `LLMClient` rather than altering the stage logic. For production deployment, add database-backed concurrency controls, credential isolation, stronger model/schema validation, and real-DBMS execution for each dialect.

## Tests and sample run

[`scenario.md`](scenario.md) contains a copy-ready community-library scenario, canonical answers for every mandatory interview category, common follow-up answers, run commands, and an acceptance checklist for a manual live test.

```bash
python -m unittest discover -v
```

The test suite uses an injected scripted model and validates actual SQLite DDL/DML execution inside an in-memory database. It also checks reloading state, guard conditions, follow-up requirement, revision invalidation, failed-model rollback, and repair-loop behavior. See `tests/test_pipeline.py` for the complete runnable offline example and `tests/test_trace.py` for exact request comparisons, failure and cache traces, session isolation, hard-exit recovery, and a real SQLite validation failure followed by repairs.

## Assignment tracking

The implementation covers the six required workflow stages at a functional prototype level, including persistence, external prompts, provider configuration and local logs. **Still needed before final submission** are an official end-to-end scenario run, the max-three-page architecture report, a genuine critique of at least three design flaws and remediations (or an account of checks performed), and live executable verification against the actual chosen DBMS.
