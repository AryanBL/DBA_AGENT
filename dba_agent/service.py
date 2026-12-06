"""Six-stage orchestration with saved checkpoints, versioning and artifact propagation."""
from __future__ import annotations

import os
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from .cancellation import ModelAborted, check_model_cancellation
from .config import Config
from .context import interview_summary, sql_design
from .docker_sql import execute_docker_sql, provision_docker_sql
from .docker_validation import docker_seed_validator
from .interview import REQUIRED_CATEGORIES, validate_requirements
from .llm import LLMClient, append_jsonl
from .model import validate_dbms_choice, validate_design
from .render import render_session, version_directory, write_file, write_versions_index
from .session import Session, SessionStore, Stage, StateError, now
from .sql import execute_sqlite
from .sql_validation import SQLArtifacts, SQLConflict, validate_sqlite_seed
from .trace import STAGE_FOLDERS, SessionTrace, TraceCall, trace_path


class AgentService:
    def __init__(self, config: Config, llm: LLMClient | None = None):
        self.config = config
        self.llm = llm or LLMClient(config)
        self.store = SessionStore(config.state_dir)

    def _save(self, session: Session) -> Session:
        self.store.save(session)
        return session

    @contextmanager
    def _ask(self, session: Session, stage: str, prompt: str, payload: dict[str, Any], validator=None, *,
             validation_name: str | None = None, round_number: int | None = None,
             trace: SessionTrace | None = None, folder: str | None = None,
             workflow_attempt: int | None = None, repair_attempt: int | None = None,
             sql_retry: dict[str, Any] | None = None):
        if trace is None:
            trace = self.llm.trace(session.session_id)
            folder = STAGE_FOLDERS[stage]
        call = TraceCall(trace, folder,
                         {"design_version": session.active_version, "interview_round": round_number,
                          "workflow_attempt": workflow_attempt, "repair_attempt": repair_attempt})
        state_before = session.state.value
        pending = session.pending_model
        replay = pending.get("stage") == stage and pending.get("prompt") == prompt
        if replay and stage == "revision":
            replay = pending["payload"]["request"] == payload["request"]
        if replay:
            payload = pending["payload"]
        session.pending_model = {"stage": stage, "prompt": prompt, "payload": payload}
        if sql_retry is not None:
            session.pending_model["sql_retry"] = sql_retry
        if "interview_summary" in payload:
            session.metadata["interview_summary"] = payload["interview_summary"]
        self._save(session)
        before = dict(self.llm.session_totals.get(session.session_id, {}))
        outcome = {"state_before": state_before, "status": "llm_failed"}
        try:
            try:
                check_model_cancellation()
                response = self.llm.ask(stage, prompt, payload, session_id=session.session_id, validator=validator,
                    trace_call=call, validation_name=validation_name, bypass_cache=replay,
                    cache_context={"requirements": session.requirements, "dbms_choice": session.dbms_choice,
                                   "design": session.design.model, "version": session.active_version})
                outcome["status"] = "checkpoint_failed"
            finally:
                totals = session.metadata.setdefault("usage", {})
                for key, count in self.llm.session_totals.get(session.session_id, {}).items():
                    totals[key] = totals.get(key, 0) + count - before.get(key, 0)
                self._save(session)
            check_model_cancellation()
            session.pending_model = {}
            outcome["status"] = "processing_failed"
            yield response, call.path
            outcome["status"] = "processed"
        except BaseException as exc:
            if isinstance(exc, (ModelAborted, KeyboardInterrupt)):
                outcome["status"] = "interrupted"
            outcome["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        finally:
            if stage == "interview":
                outcome["pending_questions"] = session.pending_questions
            call.write("result.json", {**outcome, "timestamp": now(), "state_after": session.state.value,
                                      "design_version_after": session.active_version,
                                      "artifacts": session.design.artifacts})

    def get(self, session_id: str) -> Session:
        return self.store.load(session_id)

    def delete(self, session_id: str) -> None:
        self.store.delete(session_id)

    def start(self, description: str) -> Session:
        """Save the user's opening input before starting any model calls."""
        session = self._save(Session(intake_text=description))
        self._initialize_outputs(session)
        return session

    def _initialize_outputs(self, session: Session) -> None:
        session_dir = self.config.output_dir / session.session_id
        self.llm.trace(session.session_id)
        if not (session_dir / "versions" / "index.json").exists():
            write_versions_index(session, session_dir)

    def create(self, description: str) -> Session:
        return self.advance(self.start(description).session_id)

    def _complete_intake(self, session: Session) -> None:
        description = session.intake_text
        with self._ask(session, "intake", "intake", {"description": description},
                       lambda value: Session().complete_intake(description, value),
                       validation_name="Session.complete_intake") as (summary, _):
            session.complete_intake(description, summary)
            self._save(session)

    def _record_interview_assessment(self, session: Session, response: dict[str, Any]) -> None:
        """Validate assessment and its next action together before checkpointing."""
        session.assess_interview(response)
        if response["ready"] and len(session.interview_rounds) >= 2:
            validate_requirements(response.get("requirements"))
        elif len(session.interview_rounds) < self.config.max_interview_rounds:
            session.set_questions(response.get("questions"))

    def _record_interview_round(self, trace: SessionTrace, session: Session, call: str | None = None) -> None:
        number = len(session.interview_rounds)
        folder = f"02_interview/round_{number:03d}"
        trace.write(f"{folder}/answers.json", {"round": number, **session.interview_rounds[-1]}, once=True)
        if not session.interview_assessment:
            return
        saved = session.metadata.get("interview_assessment_trace", {})
        if call is None and saved.get("round") == number:
            call = saved.get("call")
        complete = session.state == Stage.REQUIREMENTS_COMPLETE
        stopped = not complete and number >= self.config.max_interview_rounds
        trace.write(f"{folder}/result.json", {
            "round": number, "assessment_call": call, "interview_summary": interview_summary(session),
            "pending_questions": session.pending_questions, "interview_complete": complete,
            "model_ready": session.interview_assessment.get("ready"),
            "status": "complete" if complete else "maximum_rounds" if stopped else "follow_up",
        }, once=True)
        if session.pending_questions and call is not None:
            trace.write(f"02_interview/round_{number + 1:03d}/questions/source.json", {
                "questions": session.pending_questions, "assessment_call": call,
                "assessment_round": number,
            }, once=True)

    def advance(self, session_id: str) -> Session:
        """Resume an incomplete model workflow from its saved input."""
        session = self.get(session_id)
        self._initialize_outputs(session)
        pending = session.pending_model
        if pending.get("stage") == "revision":
            return self.revise(session_id, pending["payload"]["request"])
        if pending.get("stage") in ("sql", "sql_repair"):
            self.generate_sql(session_id)
            return self.get(session_id)
        if session.state == Stage.NEW:
            self._complete_intake(session)
        if session.state == Stage.INTAKE_COMPLETE:
            session.start_interview()
            self._save(session)
        if session.state == Stage.INTERVIEWING:
            trace = self.llm.trace(session.session_id)
            number = len(session.interview_rounds)
            if session.pending_questions:
                if number and session.interview_assessment:
                    self._record_interview_round(trace, session)
                return session
            assessment_call = None
            if number and not session.interview_assessment:
                self._record_interview_round(trace, session)
                with self._ask(session, "interview", "assess", {
                    "interview_summary": interview_summary(session),
                    "mandatory_categories": [k for k, _ in REQUIRED_CATEGORIES],
                    "follow_up_allowed": number < self.config.max_interview_rounds,
                }, lambda value: self._record_interview_assessment(Session.from_dict(session.to_dict()), value),
                    validation_name="interview assessment and next action", round_number=number,
                    trace=trace, folder=f"02_interview/round_{number:03d}/assessment") as (response, assessment_call):
                    self._record_interview_assessment(session, response)
                    session.metadata["interview_assessment_trace"] = {"round": number, "call": assessment_call}
                    self._save(session)
                if session.pending_questions:
                    self._record_interview_round(trace, session, assessment_call)
                    return session
            if session.interview_assessment and session.interview_assessment["ready"] and number >= 2:
                if not all(session.interview_assessment["coverage"].values()) or session.interview_assessment["critical_contradictions"]:
                    raise StateError("model assessment is internally contradictory")
                requirements = session.interview_assessment.get("requirements")
                session.complete_requirements(requirements)
                self._save(session)
            else:
                if number >= self.config.max_interview_rounds:
                    self._record_interview_round(trace, session, assessment_call)
                    raise StateError("interview is incomplete after the configured maximum rounds; review the recorded answers")
                with self._ask(session, "interview", "questions", {
                    "interview_summary": interview_summary(session),
                    "follow_up_required": bool(session.interview_rounds),
                    "mandatory_categories": [k for k, _ in REQUIRED_CATEGORIES],
                }, lambda value: Session.from_dict(session.to_dict()).set_questions(value.get("questions")),
                    validation_name="Session.set_questions", round_number=number + 1,
                    trace=trace, folder=f"02_interview/round_{number + 1:03d}/questions") as (questions, _):
                    session.set_questions(questions.get("questions"))
                    self._save(session)
                if number:
                    self._record_interview_round(trace, session, assessment_call)
                return session
        if session.state == Stage.REQUIREMENTS_COMPLETE:
            if session.interview_rounds and session.interview_assessment:
                self._record_interview_round(self.llm.trace(session_id), session)
            with self._ask(session, "dbms_selection", "dbms", {"requirements": session.requirements},
                           validate_dbms_choice) as (choice, _):
                session.select_dbms(choice)
                self._save(session)
        if session.state == Stage.DBMS_SELECTED:
            with self._ask(session, "design", "design", {
                "requirements": session.requirements,
                "dbms_choice": {"selected": session.dbms_choice["selected"]},
            }, lambda value: validate_design(value.get("design")), validation_name="validate_design") as (response, _):
                session.set_design(response.get("design"))
                self._save(session)
                render_session(session, self.config.output_dir)
                self._save(session)
        if session.state == Stage.DESIGN_READY and not session.design.artifacts:
            render_session(session, self.config.output_dir)
            self._save(session)
        return session

    def answer(self, session_id: str, answers: dict[str, str]) -> Session:
        session = self.get(session_id)
        if session.state != Stage.INTERVIEWING or not session.pending_questions:
            raise StateError("no unanswered interview questions")
        session.add_interview_round(session.pending_questions, answers)
        self._save(session)
        return self.advance(session.session_id)

    def revise(self, session_id: str, request: str) -> Session:
        session = self.get(session_id)
        if session.pending_model and session.pending_model["stage"] != "revision":
            raise StateError("Continue the saved model work before requesting a revision.")
        if not request.strip():
            raise StateError("revision request cannot be empty")
        def validate_revision(value):
            validate_requirements(value.get("requirements"))
            validate_dbms_choice(value.get("dbms_choice", session.dbms_choice))
            validate_design(value.get("design"))
            if not isinstance(value.get("reason"), str) or not value["reason"].strip():
                raise StateError("revision requires a reason")

        with self._ask(session, "revision", "revision", {
            "request": request,
            "requirements": session.requirements,
            "dbms_choice": {"selected": session.dbms_choice["selected"]},
            "current_design": session.design.model,
        }, validate_revision) as (output, _):
            new_requirements = output.get("requirements")
            validate_requirements(new_requirements)
            new_choice = output.get("dbms_choice", session.dbms_choice)
            validate_dbms_choice(new_choice)
            new_model = output.get("design")
            validate_design(new_model)
            session.revise(new_model, reason=output.get("reason", ""), request=request, dbms_choice=new_choice)
            session.requirements = new_requirements
            self._save(session)
            render_session(session, self.config.output_dir)
            return self._save(session)

    def approve(self, session_id: str) -> Session:
        session = self.get(session_id)
        if session.pending_model:
            raise StateError("Continue the saved model work before approving the design.")
        session.approve()
        return self._save(session)

    def generate_sql(self, session_id: str) -> dict[str, Any]:
        session = self.get(session_id)
        session.require_sql_approval()
        if session.pending_model.get("stage") == "revision":
            raise StateError("Continue the saved revision before generating SQL.")
        trace = self.llm.trace(session_id)
        run, number = trace.allocate(f"06_sql/v{session.active_version}", "run_")
        with self._trace_operation(trace, run, {"run": number, "dbms": session.dbms_choice["selected"],
                                               "design_version": session.active_version}) as result:
            try:
                output = self._generate_sql(session, trace, run)
            except ModelAborted:
                raise
            except Exception:
                session.pending_model = {}
                self._save(session)
                raise
            result.update(output)
            return output

    @contextmanager
    def _trace_operation(self, trace: SessionTrace, folder: str | None, fields: dict[str, Any]):
        path = trace_path(folder, "result.json")
        started = monotonic()
        result = {**fields, "started_at": now(), "status": "in_progress"}
        trace.write(path, result)
        try:
            yield result
            result["status"] = "passed"
        except BaseException as exc:
            status = "interrupted" if isinstance(exc, (ModelAborted, KeyboardInterrupt)) else "failed"
            result.update(status=status, error={"type": type(exc).__name__, "message": str(exc),
                                               **getattr(exc, "sql_details", {})})
            raise
        finally:
            trace.write(path, {**result, "completed_at": now(), "duration_seconds": monotonic() - started})

    def _generate_sql(self, session: Session, trace: SessionTrace, run: str | None) -> dict[str, Any]:
        tables = [t["name"] for t in session.design.model["tables"]]
        dbms = session.dbms_choice["selected"]
        payload = {"dbms": dbms, "design": sql_design(session.design.model),
                   "requirements": {key: session.requirements[key] for key in ("business_rules", "transactions")}}

        def require_scripts(value: dict[str, Any]) -> None:
            if any(not isinstance(value.get(key), str) for key in ("schema_sql", "seed_sql")):
                raise StateError("Return schema_sql and seed_sql as SQL strings.")

        with ExitStack() as resources:
            validate_seed = validate_sqlite_seed
            if dbms != "SQLite":
                validator = resources.enter_context(docker_seed_validator(dbms, self.config.sql_validation_image))
                validate_seed = validator.validate
            pending = session.pending_model
            if pending.get("stage") == "sql_repair":
                retry = pending["sql_retry"]
                payload = pending["payload"]
                artifacts = SQLArtifacts(retry["schema"], retry["seed"], dbms)
                scripts = trace.sql_snapshots(trace_path(run, "resumed"), artifacts.sources)
                first_attempt = retry["attempt"]
                previous_validation = retry["previous_validation"]
            else:
                generation = trace_path(run, "generation")
                with self._ask(session, "sql", "sql", payload, require_scripts, trace=trace, folder=generation,
                               workflow_attempt=1) as (response, call):
                    artifacts = SQLArtifacts(response["schema_sql"], response["seed_sql"], dbms)
                    scripts = trace.sql_snapshots(generation, artifacts.sources)
                    trace.write(trace_path(generation, "scripts.json"), {"call": call, "scripts": scripts})
                first_attempt = 1
                previous_validation = None
            max_attempts = max(first_attempt, self.config.max_sql_attempts)
            for attempt in range(first_attempt, max_attempts + 1):
                repair = None
                patch_error = None
                if attempt > 1:
                    repair, number = trace.allocate(trace_path(run, "repairs"), "attempt_")
                    patch_error, scripts = self._repair_sql(session, trace, repair, number, attempt,
                                                           artifacts, payload, scripts, previous_validation)
                if patch_error is not None:
                    last_error = payload["patch_error"] = patch_error
                else:
                    validation, number = trace.allocate(trace_path(run, "validation"), "attempt_")
                    outcome = self._validate_sql(session, trace, validation, number, attempt,
                                                 artifacts, scripts, tables, validate_seed, repair)
                    previous_validation = trace_path(validation, "result.json")
                    if outcome is None:
                        break
                    payload = outcome
                    last_error = payload["validation_error"]
                self.llm.cache.clear()
                append_jsonl(self.config.output_dir / "sql-validation.jsonl", trace.redact({
                    "session_id": session.session_id, "version": session.active_version, "attempt": attempt,
                    "dbms": dbms, "error": last_error, "error_kind": "validation",
                }))
            else:
                raise StateError(f"SQL failed validation after {max_attempts} attempt(s): {last_error}")

        check_model_cancellation()
        path = version_directory(self.config.output_dir / session.session_id, session.design)
        for file, source in artifacts.sources.items():
            label = f"{file}.sql"
            session.design.artifacts[label] = str(write_file(path / label, source))
        session.mark_sql_generated()
        self._save(session)
        published = {"schema": str(path / "schema.sql"), "seed": str(path / "seed.sql")}
        trace.write(trace_path(run, "final", "scripts.json"), {
            "scripts": scripts, "validation": previous_validation, "published_artifacts": published,
        })
        return {**published, "attempts": attempt}

    def _repair_sql(self, session, trace, folder, number, attempt, artifacts, payload, scripts, previous_validation):
        before = artifacts.sources.copy()
        details = {"attempt": number, "workflow_attempt": attempt, "scripts_before": scripts, "modified_ids": [],
                   "based_on_validation": previous_validation}
        trace.write(trace_path(folder, "patches.json"), {**details, "status": "in_progress"})
        prompt = "sql_repair" if attempt == 2 else "sql_repair_followup"
        patch_error = None
        try:
            with self._ask(session, "sql_repair", prompt, payload, trace=trace, folder=folder,
                           workflow_attempt=attempt, repair_attempt=number,
                           sql_retry={**before, "attempt": attempt, "previous_validation": previous_validation}) as (response, call):
                patches = response.get("patches")
                details.update(call=call, patches=patches, returned_ids=list(patches) if isinstance(patches, dict) else [])
                try:
                    details["modified_ids"] = artifacts.apply(response, payload["editable"])
                except StateError as exc:
                    patch_error = self.llm.redact(str(exc))
        except BaseException as exc:
            interrupted = isinstance(exc, (ModelAborted, KeyboardInterrupt))
            trace.write(trace_path(folder, "patches.json"), {**details, "status": "interrupted" if interrupted else "failed",
                        "application_error": {"type": type(exc).__name__, "message": str(exc)},
                        "scripts_after": scripts})
            trace.write(trace_path(folder, "validation_result.json"), {"status": "not_run", "reason": "repair_failed"})
            raise
        after = trace.sql_snapshots(folder, artifacts.sources, suffix="_after", previous=before, references=scripts)
        trace.write(trace_path(folder, "patches.json"), {**details, "status": "rejected" if patch_error else "applied",
                    "application_error": patch_error, "scripts_after": after})
        if patch_error:
            trace.write(trace_path(folder, "validation_result.json"), {"status": "not_run", "reason": "patch_rejected"})
        return patch_error, after

    def _validate_sql(self, session, trace, folder, number, attempt, artifacts, scripts, tables, validate_seed, repair):
        checks = {"preflight": "running", "database": "not_run"}
        result = {"attempt": number, "workflow_attempt": attempt, "dbms": artifacts.dbms,
                  "scripts": scripts, "checks": checks, "repair": repair, "started_at": now(),
                  "expected_tables": tables, "status": "in_progress"}
        result_path = trace_path(folder, "result.json")
        trace.write(result_path, result)
        check = "preflight"
        try:
            artifacts.preflight(tables)
            checks[check] = "passed"
            check = "database"
            checks[check] = "running"
            validate_seed(artifacts, tables)
            checks[check] = "passed"
            result["status"] = "passed"
            return None
        except SQLConflict as exc:
            context = artifacts.repair_context(exc, session.design.model)
            classification = exc.error_code or ("preflight" if check == "preflight" else "database_validation")
            result.update(status="failed", error=trace.write(trace_path(folder, "error.json"), {
                **artifacts.conflict_details(exc, context), "classification": classification,
            }))
            checks[check] = "failed"
            context["validation_error"] = self.llm.redact(str(exc))
            return context
        except BaseException as exc:
            checks[check] = "failed"
            result.update(status="error", error=trace.write(trace_path(folder, "error.json"), {
                "classification": "execution_error", "type": type(exc).__name__, "message": str(exc),
                **getattr(exc, "sql_details", {}),
            }))
            raise
        finally:
            trace.write(result_path, {**result, "completed_at": now()})
            if repair is not None:
                trace.write(trace_path(repair, "validation_result.json"), {
                    "status": result["status"], "validation": result_path,
                })

    def _generated_files(self, session: Session) -> tuple[Path, Path]:
        if session.state != Stage.SQL_GENERATED:
            raise StateError("Generate both schema.sql and seed.sql with the sql command before execution.")
        folder = version_directory(self.config.output_dir / session.session_id, session.design)
        paths = (folder / "schema.sql", folder / "seed.sql")
        for path in paths:
            if session.design.artifacts.get(path.name) != str(path) or not path.is_file() or not path.read_bytes().strip():
                raise StateError(f"The active version is missing {path.name}; generate both SQL files before execution.")
        return paths

    def execute_sql(self, session_id: str, *, container: str = "", database: str = "",
                    username: str = "", password: str = "") -> dict[str, Any]:
        """Execute existing generated files only after the user calls this method."""
        session = self.get(session_id)
        trace = self.llm.trace(session_id, password)
        folder, number = trace.allocate(f"06_sql/v{session.active_version}/execution", "attempt_")
        with self._trace_operation(trace, folder, {
            "attempt": number, "mode": "execute_sql", "dbms": session.dbms_choice.get("selected"),
            "design_version": session.active_version, "requested_database": database,
            "requested_container": container,
        }) as execution:
            result = self._execute_generated_sql(session, container, database, username, password,
                                                 trace, folder, execution)
            execution["result"] = result
            return result

    def _execute_generated_sql(self, session, container, database, username, password, trace, folder, execution):
        schema, seed = self._generated_files(session)
        execution["published_artifacts"] = {"schema": str(schema), "seed": str(seed)}
        dbms = session.dbms_choice["selected"]
        if not database.strip() and not container.strip():
            table = session.design.model["tables"][0]["name"].lower()
            slug = re.sub(r"[^a-z0-9_]+", "_", table).strip("_")[:25] or "database"
            database = f"dba_{slug}_v{session.active_version}_{uuid4().hex[:8]}"
            if dbms == "SQLite":
                database = str(schema.parent / f"{database}.sqlite")
        execution["database"] = database
        trace.write(trace_path(folder, "result.json"), execution)
        if dbms == "SQLite":
            if not database.strip():
                raise StateError("A SQLite database file path is required; SQL was not executed.")
            database_path = Path(database).expanduser()
            if database_path.resolve() in (schema.resolve(), seed.resolve()):
                raise StateError("The SQLite database path cannot be a generated SQL file; SQL was not executed.")
            sources = {"schema": schema.read_text(encoding="utf-8"), "seed": seed.read_text(encoding="utf-8")}
            execution["scripts"] = trace.sql_snapshots(folder, sources)
            trace.write(trace_path(folder, "result.json"), execution)
            counts = execute_sqlite(sources["schema"], sources["seed"],
                                    [table["name"] for table in session.design.model["tables"]],
                                    session.design.model, database=database_path)
            return {"executed": True, "dbms": dbms, "database": str(database_path),
                    "schema": str(schema), "seed": str(seed), "counts": counts}
        if not container.strip():
            result = provision_docker_sql(schema, seed, dbms=dbms, database=database,
                                          username=os.getenv("DBA_AGENT_SQL_USER", "").strip(),
                                          password=os.getenv("DBA_AGENT_SQL_PASSWORD", ""),
                                          image_override=self.config.sql_validation_image)
        else:
            result = execute_docker_sql(schema, seed, dbms=dbms,
                                        container=container, database=database,
                                        username=username or os.getenv("DBA_AGENT_SQL_USER", "").strip(),
                                        password=password or os.getenv("DBA_AGENT_SQL_PASSWORD", ""))
        if result.get("executed") and result.get("inspection_commands"):
            session.metadata["sql_inspection"] = {
                "version": session.active_version,
                "commands": result["inspection_commands"],
            }
            self._save(session)
        return result

    def sql_inspection_commands(self, session_id: str) -> dict[str, str]:
        session = self.get(session_id)
        saved = session.metadata.get("sql_inspection", {})
        if (session.state != Stage.SQL_GENERATED or saved.get("version") != session.active_version
                or not saved.get("commands")):
            raise StateError("No inspection commands for this SQL version. Run `/execute-sql` successfully first.")
        return saved["commands"]

    def verify_sqlite(self, session_id: str) -> dict[str, Any]:
        """Run a separate in-memory verification after both files are generated."""
        session = self.get(session_id)
        trace = self.llm.trace(session_id)
        folder, number = trace.allocate(f"06_sql/v{session.active_version}/execution", "attempt_")
        with self._trace_operation(trace, folder, {
            "attempt": number, "mode": "verify_sqlite", "dbms": session.dbms_choice.get("selected"),
            "design_version": session.active_version, "database": ":memory:",
        }) as execution:
            if session.dbms_choice["selected"] != "SQLite":
                raise StateError("SQLite verification requires a SQLite design.")
            schema, seed = self._generated_files(session)
            sources = {"schema": schema.read_text(encoding="utf-8"), "seed": seed.read_text(encoding="utf-8")}
            execution["published_artifacts"] = {"schema": str(schema), "seed": str(seed)}
            execution["scripts"] = trace.sql_snapshots(folder, sources)
            trace.write(trace_path(folder, "result.json"), execution)
            tables = [table["name"] for table in session.design.model["tables"]]
            counts = execute_sqlite(sources["schema"], sources["seed"], tables, session.design.model)
            result = {"schema": str(schema), "seed": str(seed), "counts": counts, "verified_sqlite": True}
            execution["result"] = result
            return result
