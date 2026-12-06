"""Verify traces against captured provider requests and an actual SQLite run."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from dba_agent import AgentService, Config, Stage, StateError
from dba_agent.context import sql_design
from dba_agent.llm import LLMClient, LLMError, NetworkError
from tests.test_pipeline import COVERAGE, REQUIREMENTS, dbms_choice, model


DESCRIPTION = "Customers place orders"
INTAKE = {"actors": ["Customer"], "entities": ["Customer", "Order"], "processes": ["Place order"],
          "requirements": ["Keep order records"], "ambiguities": []}
FIRST = "How many customers?"
FOLLOW_UP = "Does an order need a customer?"
READY = {"ready": True, "coverage": COVERAGE, "critical_contradictions": [], "missing_topics": [],
         "requirements": REQUIREMENTS}
FOLLOW = {"ready": False, "coverage": {**COVERAGE, "relationships": False},
          "critical_contradictions": [], "missing_topics": ["relationships"], "questions": [FOLLOW_UP]}
SCHEMA = ("CREATE TABLE customers(customer_id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
          "CREATE TABLE orders(order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL "
          "REFERENCES customers(customer_id) ON DELETE RESTRICT ON UPDATE CASCADE, "
          "amount REAL NOT NULL CHECK (amount > 0));\n"
          "CREATE INDEX idx_order_customer ON orders(customer_id);")
CUSTOMERS = "INSERT INTO customers VALUES (1,'Jules');"
ORDER = "INSERT INTO orders VALUES (10,1,25.40);"
GOOD = {"schema_sql": SCHEMA, "seed_sql": f"{CUSTOMERS}\n{ORDER}"}
BAD_ORDER = ORDER.replace(",1,", ",99,")
BAD = {**GOOD, "seed_sql": f"{CUSTOMERS}\n{BAD_ORDER}"}
SQL_PATCH = {"patches": {"seed:2": ORDER}}


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class Capture:
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.bodies = []
        self.raw = []
        self.usage = {"prompt_tokens": 23, "completion_tokens": 7, "total_tokens": 30}

    def __call__(self, url, key, body, timeout):
        self.bodies.append(deepcopy(body))
        value = next(self.outputs)
        if isinstance(value, BaseException):
            raise value
        raw = value if not isinstance(value, dict) else " ```json\n" + json.dumps(value, ensure_ascii=False) + "\n``` "
        self.raw.append(raw)
        return {"choices": [{"message": {"content": raw}}], "usage": self.usage}


def through_design(config):
    transport = Capture([INTAKE, {"questions": [FIRST]}, FOLLOW, READY, dbms_choice(), {"design": model()}])
    agent = AgentService(config, LLMClient(config, transport))
    session = agent.create(DESCRIPTION)
    session = agent.answer(session.session_id, {FIRST: "1000\nGrowing 20% each year."})
    session = agent.answer(session.session_id, {FOLLOW_UP: "Yes. A customer can place many orders."})
    return agent, session, transport


class TraceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.config = Config(output_dir=root / "output", state_dir=root / "state", api_key="fixture-api-key")

    def trace(self, session_id):
        return self.config.output_dir / session_id / "trace"

    def assert_call(self, path, transport, index, stage, prompt, round_number=None):
        input_ = load(path / "input.json")
        output = load(path / "output.json")
        metadata = load(path / "metadata.json")
        body = transport.bodies[index]
        self.assertEqual(input_["request_body"], body)
        self.assertEqual(input_["system_prompt"], body["messages"][0]["content"])
        self.assertEqual(input_["system_prompt"], (self.config.prompt_dir / prompt).read_text(encoding="utf-8"))
        self.assertEqual(input_["user_payload"], json.loads(body["messages"][1]["content"]))
        self.assertEqual(input_["stage"], stage)
        self.assertEqual(input_["prompt_filename"], prompt)
        self.assertEqual(input_["interview_round"], round_number)
        self.assertEqual(input_["call_sequence"], int(path.name.split("_")[1]))
        self.assertEqual(output["raw_content"], transport.raw[index])
        self.assertEqual(output["provider_usage"], transport.usage)
        self.assertEqual(output["status"], "success")
        self.assertTrue(metadata["completed_at"] >= metadata["started_at"])
        self.assertGreaterEqual(metadata["duration_seconds"], 0)
        return input_, output, metadata

    def test_complete_session_and_two_interview_rounds_then_revision(self):
        agent, session, transport = through_design(self.config)
        self.assertEqual(session.state, Stage.DESIGN_READY)
        root = self.trace(session.session_id)
        self.assertEqual(load(root / "manifest.json")["session_id"], session.session_id)
        stages = [
            ("01_intake", "intake", "intake.txt", None),
            ("02_interview/round_001/questions", "interview", "questions.txt", 1),
            ("02_interview/round_001/assessment", "interview", "assess.txt", 1),
            ("02_interview/round_002/assessment", "interview", "assess.txt", 2),
            ("03_dbms_selection", "dbms_selection", "dbms.txt", None),
            ("04_design", "design", "design.txt", None),
        ]
        self.assertEqual(len(list(root.rglob("input.json"))), 6)
        for index, (folder, stage, prompt, round_number) in enumerate(stages):
            path = root / folder / "call_001"
            _, _, metadata = self.assert_call(path, transport, index, stage, prompt, round_number)
            self.assertEqual(metadata["validation"]["status"], "passed")
            self.assertEqual(load(path / "result.json")["status"], "processed")
        first_round = root / "02_interview/round_001"
        recorded = load(first_round / "answers.json")
        self.assertEqual(recorded, {"round": 1, **session.interview_rounds[0]})
        first_result = load(first_round / "result.json")
        self.assertEqual(first_result["pending_questions"], [FOLLOW_UP])
        self.assertFalse(first_result["interview_complete"])
        self.assertEqual(first_result["interview_summary"]["established_facts"], ["1000", "Growing 20% each year."])
        self.assertIn("relationships", first_result["interview_summary"]["unresolved_topics"])
        second_round = root / "02_interview/round_002"
        source = load(second_round / "questions/source.json")
        self.assertEqual(source["assessment_round"], 1)
        self.assertEqual(load(root / source["assessment_call"] / "output.json")["parsed_response"]["questions"], [FOLLOW_UP])
        self.assertEqual(load(second_round / "answers.json"), {"round": 2, **session.interview_rounds[1]})
        self.assertTrue(load(second_round / "result.json")["interview_complete"])
        self.assertEqual(load(root / "04_design/call_001/result.json")["state_after"], "DESIGN_READY")
        revision = Capture([{"requirements": REQUIREMENTS, "design": model(), "reason": "Clarified assumptions"}])
        agent.llm.transport = revision
        agent.revise(session.session_id, "Clarify assumptions")
        path = root / "05_revision/call_001"
        self.assert_call(path, revision, 0, "revision", "revision.txt")
        self.assertEqual(load(path / "input.json")["design_version"], 1)
        self.assertEqual(load(path / "result.json")["design_version_after"], 2)

    def test_maximum_rounds_records_terminal_result_without_calling_dbms(self):
        config = replace(self.config, max_interview_rounds=2)
        transport = Capture([INTAKE, {"questions": [FIRST]}, FOLLOW, FOLLOW])
        agent = AgentService(config, LLMClient(config, transport))
        session = agent.create(DESCRIPTION)
        agent.answer(session.session_id, {FIRST: "1000"})
        with self.assertRaisesRegex(StateError, "maximum rounds"):
            agent.answer(session.session_id, {FOLLOW_UP: "Unknown"})
        root = self.trace(session.session_id)
        final_round = root / "02_interview/round_002"
        outcome = load(final_round / "result.json")
        self.assertEqual(outcome["status"], "maximum_rounds")
        self.assertEqual(outcome["pending_questions"], [])
        self.assertFalse(outcome["interview_complete"])
        self.assertFalse(load(final_round / "assessment/call_001/input.json")["user_payload"]["follow_up_allowed"])
        self.assertEqual(agent.get(session.session_id).state, Stage.INTERVIEWING)
        self.assertEqual(len(transport.bodies), 4)
        self.assertFalse((root / "03_dbms_selection").exists())

    def test_failed_calls_cache_and_exact_retry_context(self):
        config = replace(self.config, llm_attempts=4)
        transport = Capture([NetworkError("transport offline"), "not JSON", {"valid": False}, {"valid": True}])
        client = LLMClient(config, transport)

        def require_valid(value):
            if not value["valid"]:
                raise StateError("valid must be true")

        for _ in range(2):
            self.assertEqual(client.ask("intake", "intake", {"description": "Original message"},
                                        session_id="test-session", validator=require_valid), {"valid": True})
        root = self.trace("test-session") / "01_intake"
        self.assertEqual(len(transport.bodies), 4)
        for number, body in enumerate(transport.bodies, 1):
            path = root / f"call_{number:03d}"
            self.assertEqual(load(path / "input.json")["request_body"], body)
        no_response = load(root / "call_001/output.json")
        self.assertEqual(no_response["status"], "network_error")
        self.assertIsNone(no_response["raw_content"])
        self.assertEqual(transport.bodies[0], transport.bodies[1])
        self.assertIn("valid JSON", load(root / "call_002/output.json")["parsing_error"])
        self.assertIn("did not return valid JSON", transport.bodies[2]["messages"][-1]["content"])
        invalid = load(root / "call_003/output.json")
        self.assertEqual(invalid["parsed_response"], {"valid": False})
        self.assertEqual(invalid["validation_error"], "valid must be true")
        self.assertIn("valid must be true", transport.bodies[3]["messages"][-1]["content"])
        meta = load(root / "call_004/metadata.json")
        self.assertEqual(meta["retry"]["previous_call"], "01_intake/call_003")
        self.assertFalse(meta["retry"]["will_retry"])
        cache_input = load(root / "call_005/input.json")
        self.assertEqual(cache_input["cache_status"], "hit")
        self.assertFalse(cache_input["provider_request"])
        self.assertEqual(cache_input["request_body"], transport.bodies[0])
        cache_output = load(root / "call_005/output.json")
        self.assertEqual(cache_output["raw_content"], transport.raw[-1])
        self.assertEqual(cache_output["parsed_response"], {"valid": True})
        self.assertEqual(cache_output["provider_usage"], {})
        self.assertEqual(cache_output["accounting"]["total_tokens"], 0)
        self.assertEqual(load(root / "call_005/metadata.json")["validation"]["status"], "passed")

    def test_design_with_extra_closing_brace_is_validated_and_saved_without_retry(self):
        design = model()
        raw = json.dumps({"design": design}) + "}"
        transport = Capture([INTAKE, {"questions": [FIRST]}, FOLLOW, READY, dbms_choice(), raw])
        agent = AgentService(self.config, LLMClient(self.config, transport))
        session = agent.create(DESCRIPTION)
        agent.answer(session.session_id, {FIRST: "1000"})
        session = agent.answer(session.session_id, {FOLLOW_UP: "Yes"})

        self.assertEqual(session.state, Stage.DESIGN_READY)
        self.assertEqual(agent.get(session.session_id).design.model, design)
        self.assertTrue(Path(session.design.artifacts["logical-schema.md"]).is_file())
        self.assertEqual(len(transport.bodies), 6)
        call = self.trace(session.session_id) / "04_design" / "call_001"
        self.assertEqual(load(call / "output.json")["raw_content"], raw)
        self.assertEqual(load(call / "metadata.json")["validation"]["status"], "passed")

    def test_abrupt_exit_keeps_input_and_resumes_with_a_new_call(self):
        script = """
import os
import sys
from pathlib import Path
from dba_agent import Config, AgentService
from dba_agent.llm import LLMClient
config = Config(output_dir=Path(sys.argv[1]), state_dir=Path(sys.argv[2]))
def crash(*args):
    os._exit(23)
AgentService(config, LLMClient(config, crash)).create('Customers place orders')
"""
        child = subprocess.run([sys.executable, "-c", script, str(self.config.output_dir), str(self.config.state_dir)],
                               check=False, capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 23, child.stderr)
        session_id = next(self.config.state_dir.glob("*.json")).stem
        root = self.trace(session_id)
        first = root / "01_intake/call_001"
        self.assertEqual(load(first / "input.json")["user_payload"], {"description": DESCRIPTION})
        self.assertEqual(load(first / "metadata.json")["status"], "in_progress")
        self.assertFalse((first / "output.json").exists())
        transport = Capture([INTAKE, {"questions": [FIRST]}])
        agent = AgentService(self.config, LLMClient(self.config, transport))
        self.assertEqual(agent.advance(session_id).pending_questions, [FIRST])
        self.assert_call(root / "01_intake/call_002", transport, 0, "intake", "intake.txt")
        self.assertEqual(load(first / "metadata.json")["status"], "in_progress")

    def test_resumes_failed_assessment_in_same_round(self):
        config = replace(self.config, llm_attempts=1)
        failing = Capture([INTAKE, {"questions": [FIRST]}, {"bad": "assessment"}])
        agent = AgentService(config, LLMClient(config, failing))
        session = agent.create(DESCRIPTION)
        with self.assertRaises(StateError):
            agent.answer(session.session_id, {FIRST: "1000"})
        root = self.trace(session.session_id) / "02_interview/round_001"
        self.assertEqual(load(root / "answers.json")["answers"], {FIRST: "1000"})
        self.assertEqual(load(root / "assessment/call_001/output.json")["status"], "validation_error")
        resuming = Capture([FOLLOW])
        agent = AgentService(config, LLMClient(config, resuming))
        agent.advance(session.session_id)
        self.assert_call(root / "assessment/call_002", resuming, 0, "interview", "assess.txt", 1)
        self.assertEqual(load(root / "result.json")["assessment_call"], "02_interview/round_001/assessment/call_002")

    def test_parallel_sessions_keep_their_own_input_output_and_usage(self):
        barrier = Barrier(2, timeout=5)

        def transport(url, key, body, timeout):
            request = json.loads(body["messages"][1]["content"])
            if "description" in request:
                marker = request["description"]
                barrier.wait()
                value = {**INTAKE, "actors": [marker]}
            else:
                marker = request["interview_summary"]["intake"]["actors"][0]
                value = {"questions": [marker + "?"]}
            return {"choices": [{"message": {"content": json.dumps(value)}}],
                    "usage": {"prompt_tokens": len(marker), "completion_tokens": 1}}

        agent = AgentService(self.config, LLMClient(self.config, transport))
        with ThreadPoolExecutor(max_workers=2) as pool:
            sessions = list(pool.map(agent.create, ["alpha", "bravo-charlie"]))
        for session in sessions:
            root = self.trace(session.session_id)
            intake = root / "01_intake/call_001"
            marker = session.intake_text
            self.assertEqual(load(intake / "input.json")["user_payload"]["description"], marker)
            self.assertEqual(load(intake / "output.json")["provider_usage"]["prompt_tokens"], len(marker))
            output = load(root / "02_interview/round_001/questions/call_001/output.json")
            self.assertEqual(output["parsed_response"], {"questions": [marker + "?"]})
            self.assertEqual(len(list(root.rglob("input.json"))), 2)

    def test_multiple_repairs_and_sql_execution(self):
        agent, session, _ = through_design(self.config)
        agent.approve(session.session_id)
        second_bad = {"patches": {"seed:2": ORDER.replace("25.40", "-1")}}
        transport = Capture([BAD, second_bad, SQL_PATCH])
        agent.llm.transport = transport
        result = agent.generate_sql(session.session_id)
        self.assertEqual(result["attempts"], 3)
        root = self.trace(session.session_id)
        run = root / "06_sql/v1/run_001"
        generation, _, _ = self.assert_call(run / "generation/call_001", transport, 0, "sql", "sql.txt")
        self.assertEqual(generation["user_payload"]["design"], sql_design(session.design.model))
        self.assertEqual((run / "generation/schema.sql").read_text(), SCHEMA)
        self.assertEqual((run / "generation/seed.sql").read_text(), BAD["seed_sql"])
        failure = load(run / "validation/attempt_001/error.json")
        self.assertEqual(failure["database_error"], "FOREIGN KEY constraint failed")
        self.assertEqual(failure["classification"], "SQLITE_CONSTRAINT_FOREIGNKEY")
        self.assertEqual(failure["file"], "seed.sql")
        self.assertEqual(failure["statement_index"], 1)
        self.assertEqual(failure["failed_statement"], BAD_ORDER)
        self.assertEqual(failure["related_tables"], ["customers"])
        self.assertIn("schema:2", failure["related_statements"])
        self.assertEqual(load(run / "validation/attempt_001/result.json")["checks"],
                         {"preflight": "passed", "database": "failed"})
        first = run / "repairs/attempt_001"
        second = run / "repairs/attempt_002"
        repair, _, _ = self.assert_call(first / "call_001", transport, 1, "sql_repair", "sql_repair.txt")
        followup, _, _ = self.assert_call(second / "call_001", transport, 2, "sql_repair", "sql_repair_followup.txt")
        self.assertEqual(repair["user_payload"]["statements"], failure["related_statements"])
        self.assertEqual(repair["user_payload"]["editable"], failure["editable"])
        self.assertEqual(repair["repair_attempt"], 1)
        self.assertEqual(followup["workflow_attempt"], 3)
        self.assertEqual(followup["repair_attempt"], 2)
        first_patch = load(first / "patches.json")
        second_patch = load(second / "patches.json")
        self.assertEqual(first_patch["patches"], second_bad["patches"])
        self.assertEqual(first_patch["modified_ids"], ["seed:2"])
        self.assertEqual(first_patch["scripts_after"], second_patch["scripts_before"])
        self.assertEqual((root / first_patch["scripts_before"]["seed"]).read_text(), BAD["seed_sql"])
        self.assertIn("-1", (root / first_patch["scripts_after"]["seed"]).read_text())
        self.assertEqual((root / second_patch["scripts_after"]["seed"]).read_text(), GOOD["seed_sql"])
        self.assertEqual(first_patch["scripts_before"]["schema"], second_patch["scripts_after"]["schema"])
        self.assertEqual(load(first / "validation_result.json")["status"], "failed")
        self.assertEqual(load(second / "validation_result.json")["status"], "passed")
        self.assertEqual(load(run / "final/scripts.json")["scripts"], second_patch["scripts_after"])
        self.assertEqual(Path(result["seed"]).read_text(), GOOD["seed_sql"] + "\n")
        agent.execute_sql(session.session_id)
        execution = run.parent / "execution/attempt_001"
        self.assertEqual(load(execution / "result.json")["result"]["counts"], {"customers": 1, "orders": 1})
        Path(result["seed"]).write_text(BAD["seed_sql"], encoding="utf-8")
        with self.assertRaises(StateError):
            agent.verify_sqlite(session.session_id)
        error = load(run.parent / "execution/attempt_002/result.json")["error"]
        self.assertEqual(error["file"], "seed.sql")
        self.assertEqual(error["database_error"], "FOREIGN KEY constraint failed")

    def test_rejected_patch_followed_by_failed_provider_and_new_sql_run(self):
        agent, session, _ = through_design(self.config)
        agent.approve(session.session_id)
        transport = Capture([BAD, {"patches": {"schema:99": "SELECT 1;"}},
                             NetworkError("offline"), NetworkError("still offline")])
        agent.llm.transport = transport
        with self.assertRaises(LLMError):
            agent.generate_sql(session.session_id)
        root = self.trace(session.session_id) / "06_sql/v1"
        run = root / "run_001"
        first = load(run / "repairs/attempt_001/patches.json")
        self.assertEqual(first["returned_ids"], ["schema:99"])
        self.assertEqual(first["modified_ids"], [])
        self.assertEqual(first["status"], "rejected")
        self.assertIn("editable IDs", first["application_error"])
        self.assertEqual(first["scripts_before"], first["scripts_after"])
        self.assertEqual(load(run / "repairs/attempt_001/validation_result.json")["reason"], "patch_rejected")
        followup = run / "repairs/attempt_002"
        self.assertEqual(load(followup / "patches.json")["status"], "failed")
        self.assertIn("patch_error", load(followup / "call_002/input.json")["user_payload"])
        self.assertEqual(load(followup / "call_002/output.json")["status"], "network_error")
        self.assertEqual(agent.get(session.session_id).state, Stage.APPROVED)
        resumed = AgentService(self.config, LLMClient(self.config, Capture([GOOD])))
        resumed.generate_sql(session.session_id)
        self.assertEqual(load(root / "run_002/validation/attempt_001/result.json")["status"], "passed")
        self.assertEqual(load(run / "result.json")["status"], "failed")

    def test_redacts_credentials_without_changing_provider_payload(self):
        prompts = self.config.output_dir / "prompts"
        prompts.mkdir(parents=True)
        prompt = "Basic constraints are required.\nAuthorization: Basic enctZXhhbXBsZQ=="
        (prompts / "intake.txt").write_text(prompt, encoding="utf-8")
        config = replace(self.config, prompt_dir=prompts)
        transport = Capture([{"password": "echoed-pw", "url": "postgres://user:uri-pw@db",
                              "note": "The password column is a hash."}])
        client = LLMClient(config, transport)
        payload = {"description": "Keep password hashes. key fixture-api-key.", "api_key": "user-credential",
                   "notes": "Password: plain-pw"}
        response = client.ask("intake", "intake", payload, session_id="redaction")
        self.assertEqual(json.loads(transport.bodies[0]["messages"][1]["content"]), payload)
        self.assertEqual(transport.bodies[0]["messages"][0]["content"], prompt)
        self.assertEqual(response["password"], "echoed-pw")
        root = self.trace("redaction")
        files = "\n".join(path.read_text() for path in root.rglob("*.json")) + client.log_path.read_text()
        for secret in ("enctZXhhbXBsZQ==", "fixture-api-key", "user-credential", "echoed-pw", "uri-pw", "plain-pw"):
            self.assertNotIn(secret, files)
        self.assertIn("The password column is a hash.", files)
        self.assertIn("Basic constraints are required.", files)

    def test_trace_io_failure_does_not_change_workflow(self):
        transport = Capture([INTAKE, {"questions": [FIRST]}])
        agent = AgentService(self.config, LLMClient(self.config, transport))
        with patch("dba_agent.trace.atomic_write", side_effect=OSError("disk error")):
            with self.assertLogs("dba_agent.trace", level="WARNING"):
                session = agent.create(DESCRIPTION)
        self.assertEqual(session.pending_questions, [FIRST])
