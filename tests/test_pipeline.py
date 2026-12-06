"""Offline end-to-end test with a deterministic scripted LLM; real SQL execution in SQLite."""
from __future__ import annotations

import json
import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Input

from dba_agent import AgentService, Config, Stage, StateError
from dba_agent.terminal import Workspace, Composer, Confirm, Preview, SQLConnection, MessageCard, HELP
from dba_agent.llm import LLMClient


REQUIREMENTS = {
    "entities": "Customers and orders, each with ID; customers have names",
    "relationships": "A customer has many orders; every order has one customer",
    "volume": "1000 customers and 5000 orders initially; 20 percent annual growth",
    "workload": "Most reads are customer order histories, and new orders are frequently written",
    "transactions": "Order creation is atomic; multiple writers may be active",
    "security": "Staff can see orders, only admins delete customer profiles",
    "business_rules": "Every order references an existing customer, amount must be positive",
}
COVERAGE = {key: True for key in REQUIREMENTS}


def model():
    return {
        "tables": [
            {"name": "customers", "description": "People placing orders", "columns": [{"name": "customer_id", "type": "INTEGER", "nullable": False}, {"name": "name", "type": "TEXT", "nullable": False}], "primary_key": ["customer_id"], "uniques": [], "foreign_keys": [], "checks": [], "indexes": []},
            {"name": "orders", "description": "Orders placed by customers", "columns": [{"name": "order_id", "type": "INTEGER", "nullable": False}, {"name": "customer_id", "type": "INTEGER", "nullable": False}, {"name": "amount", "type": "REAL", "nullable": False}], "primary_key": ["order_id"], "uniques": [], "foreign_keys": [{"columns": ["customer_id"], "references_table": "customers", "references_columns": ["customer_id"], "on_delete": "RESTRICT", "on_update": "CASCADE"}], "checks": ["amount > 0"], "indexes": [{"name": "idx_order_customer", "columns": ["customer_id"]}]},
        ],
        "relationships": [{"from": "customers", "to": "orders", "cardinality": "1 to many", "description": "Orders belong to customers"}],
        "functional_dependencies": [{"table": "customers", "determinant": ["customer_id"], "dependents": ["name"]}, {"table": "orders", "determinant": ["order_id"], "dependents": ["customer_id", "amount"]}],
        "normalization": [{"table": "customers", "normal_form": "3NF", "justification": "Atomic data, single-column key and no transitive dependencies"}, {"table": "orders", "normal_form": "3NF", "justification": "Atomic fields, non-key columns depend only on order_id"}],
        "assumptions": ["Amounts are in a single currency"], "ambiguities": ["Currency is not specified"],
        "business_rules": [{"rule": "Order amount is positive", "implementation": "CHECK amount > 0"}],
    }


def dbms_choice():
    names = ["PostgreSQL", "MySQL/MariaDB", "SQLite", "SQL Server"]
    return {"selected": "SQLite", "rationale": "Selected for a small self-contained local demonstration; concurrency needs must be revisited for production", "comparison": [{"dbms": name, "advantages": "Supports relational integrity", "tradeoffs": "Deployment/performance tradeoffs", "fit": "SQLite best for local proof of concept"} for name in names], "rejected": {name: "Requires additional server setup for the demo" for name in names if name != "SQLite"}}


class ScriptedTransport:
    def __init__(self, outputs):
        self.outputs = [json.dumps(item) for item in outputs]
        self.calls = 0

    def __call__(self, url, key, body, timeout):
        response = self.outputs[self.calls]
        self.calls += 1
        return response


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cfg = Config(state_dir=root / "sessions", output_dir=root / "outputs")
        self.assessment = {"ready": True, "coverage": COVERAGE, "critical_contradictions": [], "missing_topics": [], "reason": "Enough information", "requirements": REQUIREMENTS}
        self.sql = {
            "schema_sql": "CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT NOT NULL); CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE RESTRICT ON UPDATE CASCADE, amount REAL NOT NULL CHECK (amount > 0)); CREATE INDEX idx_order_customer ON orders(customer_id);",
            "seed_sql": "INSERT INTO customers (customer_id,name) VALUES (1,'Jules Anderson'),(2,'Mina Park'); INSERT INTO orders (order_id,customer_id,amount) VALUES (10,1,25.40),(11,1,19.00),(12,2,100.00);",
        }

    def service(self, outputs):
        scripted = ScriptedTransport(outputs)
        agent = AgentService(self.cfg, LLMClient(self.cfg, transport=scripted))
        return agent, scripted

    def through_design(self):
        intro = {"actors": ["Customer"], "entities": ["customer", "order"], "processes": ["place order"], "requirements": ["keep order records"], "ambiguities": []}
        follow_up = {**self.assessment, "ready": False, "questions": ["Does an order need a customer?"]}
        follow_up.pop("requirements")
        outputs = [intro, {"questions": ["How many customers?"]}, follow_up, self.assessment, dbms_choice(), {"design": model()}]
        agent, transport = self.service(outputs)
        session = agent.create("Customers place orders")
        self.assertEqual(session.state, Stage.INTERVIEWING)
        session = agent.answer(session.session_id, {"How many customers?": "1000"})
        self.assertEqual(len(session.interview_rounds), 1)
        session = agent.answer(session.session_id, {"Does an order need a customer?": "Yes"})
        self.assertEqual(session.state, Stage.DESIGN_READY)
        self.assertEqual(transport.calls, len(outputs))
        return agent, session

    def test_workspace_copies_messages_and_individual_sql_commands(self):
        agent, _ = self.service([])
        commands = {"list_tables": "docker exec tables", "preview_rows": "docker exec rows"}
        self.assertIn("Copy on a message", HELP)

        async def exercise():
            app = Workspace(agent)
            async with app.run_test(size=(100, 30)) as pilot:
                await app.message("user", "A user prompt")
                await app.message("assistant", "An agent response")
                await app.show_sql_commands(commands)
                cards = list(app.query(MessageCard))
                cards[0].query_one(".copy-message").press()
                await pilot.pause()
                self.assertEqual(app.clipboard, "A user prompt")
                cards[1].query_one(".copy-message").press()
                await pilot.pause()
                self.assertEqual(app.clipboard, "An agent response")
                command_buttons = list(cards[2].query(".copy-command"))
                command_buttons[0].press()
                await pilot.pause()
                self.assertEqual(app.clipboard, commands["list_tables"])
                command_buttons[1].press()
                await pilot.pause()
                self.assertEqual(app.clipboard, commands["preview_rows"])

        asyncio.run(exercise())

    def test_generation_then_separate_real_sqlite_verification(self):
        agent, session = self.through_design()
        folder = self.cfg.output_dir / session.session_id / "versions" / "v1"
        for name in ("requirements.md", "dbms-choice.md", "conceptual-model.md", "logical-schema.md", "normalization.md", "assumptions.md"):
            self.assertTrue((folder / name).exists(), name)
        self.assertIn("erDiagram", (folder / "conceptual-model.md").read_text())
        with self.assertRaises(StateError):
            agent.generate_sql(session.session_id)
        agent.approve(session.session_id)
        agent.llm.transport = ScriptedTransport([self.sql])
        with self.assertRaises(StateError):
            agent.verify_sqlite(session.session_id)
        result = agent.generate_sql(session.session_id)
        self.assertNotIn("verified_sqlite", result)
        verified = agent.verify_sqlite(session.session_id)
        self.assertTrue(verified["verified_sqlite"])
        self.assertEqual(verified["counts"], {"customers": 2, "orders": 3})
        self.assertEqual(agent.get(session.session_id).state, Stage.SQL_GENERATED)
        self.assertEqual(len((self.cfg.output_dir / "llm-calls.jsonl").read_text().splitlines()), 7)

    def test_generated_sqlite_files_run_into_selected_database_file(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        agent.llm.transport = ScriptedTransport([self.sql])
        database = Path(self.temp.name) / "sample.sqlite"
        with self.assertRaises(StateError):
            agent.execute_sql(session.session_id, database=str(database))
        self.assertFalse(database.exists())
        agent.generate_sql(session.session_id)
        result = agent.execute_sql(session.session_id, database=str(database))
        self.assertTrue(result["executed"])
        self.assertEqual(result["counts"], {"customers": 2, "orders": 3})
        with sqlite3.connect(database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 3)
        automatic = agent.execute_sql(session.session_id)
        automatic_path = Path(automatic["database"])
        self.assertEqual(automatic_path.parent, Path(automatic["schema"]).parent)
        self.assertRegex(automatic_path.name, r"^dba_customers_v1_[a-f0-9]{8}\.sqlite$")
        self.assertEqual(automatic["counts"], result["counts"])

    def test_new_session_has_trace_and_empty_version_history(self):
        agent, _ = self.service([])
        session = agent.start("Customers place orders")
        root = self.cfg.output_dir / session.session_id
        self.assertTrue((root / "trace" / "manifest.json").is_file())
        self.assertEqual(json.loads((root / "versions" / "index.json").read_text()),
                         {"active_version": None, "versions": []})

    def test_resumed_legacy_design_keeps_sql_and_indexes_new_revision(self):
        agent, session = self.through_design()
        root = self.cfg.output_dir / session.session_id
        legacy = root / "v1"
        (root / "versions" / "v1").rename(legacy)
        index = root / "versions" / "index.json"
        index.unlink()
        for name in session.design.artifacts:
            session.design.artifacts[name] = str(legacy / name)
        agent.store.save(session)

        agent.advance(session.session_id)
        self.assertEqual(json.loads(index.read_text())["versions"], [{"number": 1, "directory": "v1"}])
        agent.approve(session.session_id)
        agent.llm.transport = ScriptedTransport([self.sql])
        self.assertEqual(Path(agent.generate_sql(session.session_id)["schema"]).parent, legacy)
        self.assertTrue(agent.verify_sqlite(session.session_id)["verified_sqlite"])
        agent.llm.transport = ScriptedTransport([{"reason": "Record currency", "requirements": REQUIREMENTS,
                                                  "design": {**model(), "assumptions": ["All amounts are USD"]}}])
        agent.revise(session.session_id, "Use USD")
        self.assertEqual([v["directory"] for v in json.loads(index.read_text())["versions"]],
                         ["v1", "versions/v2"])
        self.assertTrue((legacy / "schema.sql").is_file())
        self.assertFalse((root / "versions" / "v2" / "schema.sql").exists())

    def test_revision_creates_new_version_and_invalidates_approval(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        new_design = model()
        new_design["tables"][0]["columns"].append({"name": "email", "type": "TEXT", "nullable": True})
        agent.llm.transport = ScriptedTransport([{"reason": "Customer email needed", "requirements": {**REQUIREMENTS, "entities": "Customers have optional emails"}, "dbms_choice": dbms_choice(), "design": new_design}])
        revised = agent.revise(session.session_id, "Add optional customer email")
        self.assertEqual(revised.active_version, 2)
        self.assertIsNone(revised.approval_version)
        self.assertEqual(revised.state, Stage.DESIGN_READY)
        root = self.cfg.output_dir / revised.session_id
        index = json.loads((root / "versions" / "index.json").read_text())
        self.assertEqual(index, {"active_version": 2, "versions": [
            {"number": 1, "directory": "versions/v1"},
            {"number": 2, "directory": "versions/v2", "request": "Add optional customer email",
             "reason": "Customer email needed"},
        ]})
        self.assertNotIn("email", (root / "versions" / "v1" / "logical-schema.md").read_text())
        self.assertIn("email", (root / "versions" / "v2" / "logical-schema.md").read_text())
        self.assertIn("optional customer email", (self.cfg.output_dir / revised.session_id / "changelog.md").read_text())
        with self.assertRaises(StateError):
            agent.generate_sql(session.session_id)

    def test_interrupted_assessment_reuses_the_saved_answer_round(self):
        intake = {"actors": [], "entities": [], "processes": [], "requirements": [], "ambiguities": []}
        question = "How many customers?"
        agent, _ = self.service([intake, {"questions": [question]}])
        session = agent.create("Customers place orders.")
        submitted = []

        def interrupt(url, key, body, timeout):
            submitted.append(body)
            raise KeyboardInterrupt()

        agent.llm.transport = interrupt
        with self.assertRaises(KeyboardInterrupt):
            agent.answer(session.session_id, {question: "1000"})
        self.assertEqual(agent.get(session.session_id).interview_rounds[0]["answers"], {question: "1000"})

        def assess(url, key, body, timeout):
            self.assertEqual(body, submitted[0])
            return json.dumps({**self.assessment, "ready": False, "questions": ["What is peak concurrency?"]})

        restarted = AgentService(self.cfg, LLMClient(self.cfg, assess))
        resumed = restarted.advance(session.session_id)
        self.assertEqual(len(resumed.interview_rounds), 1)
        self.assertEqual(resumed.pending_questions, ["What is peak concurrency?"])
        self.assertEqual(resumed.pending_model, {})

    def test_interrupted_revision_resends_saved_request_after_restart(self):
        agent, session = self.through_design()
        request = "Use integer cents for order amounts."
        submitted = []

        def interrupt(url, key, body, timeout):
            submitted.append(body)
            raise KeyboardInterrupt()

        agent.llm.transport = interrupt
        with self.assertRaises(KeyboardInterrupt):
            agent.revise(session.session_id, request)
        saved = agent.get(session.session_id)
        self.assertEqual(saved.active_version, 1)
        self.assertEqual(saved.pending_model["payload"]["request"], request)

        def revise(url, key, body, timeout):
            self.assertEqual(body, submitted[0])
            return json.dumps({"requirements": REQUIREMENTS, "design": model(), "reason": "Use cents."})

        restarted = AgentService(self.cfg, LLMClient(self.cfg, revise))
        revised = restarted.advance(session.session_id)
        self.assertEqual(revised.active_version, 2)
        self.assertEqual(revised.pending_model, {})
        self.assertEqual([item["request"] for item in revised.revision_history], [request])

    def test_interrupted_sql_repair_resends_the_patch_input_after_restart(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        submitted = []

        def interrupt_repair(url, key, body, timeout):
            submitted.append(body)
            if len(submitted) == 1:
                invalid = {**self.sql, "seed_sql": self.sql["seed_sql"].replace("25.40", "-1")}
                return json.dumps(invalid)
            raise KeyboardInterrupt()

        agent.llm.transport = interrupt_repair
        with self.assertRaises(KeyboardInterrupt):
            agent.generate_sql(session.session_id)
        saved = agent.get(session.session_id)
        self.assertEqual(saved.state, Stage.APPROVED)
        self.assertEqual(saved.pending_model["stage"], "sql_repair")
        self.assertNotIn("schema.sql", saved.design.artifacts)

        def repair(url, key, body, timeout):
            self.assertEqual(body, submitted[1])
            statement = self.sql["seed_sql"].split(";")[1].strip() + ";"
            return json.dumps({"patches": {"seed:2": statement}})

        restarted = AgentService(self.cfg, LLMClient(self.cfg, repair))
        generated = restarted.advance(session.session_id)
        self.assertEqual(generated.state, Stage.SQL_GENERATED)
        self.assertEqual(generated.pending_model, {})
        self.assertEqual(restarted.verify_sqlite(session.session_id)["counts"], {"customers": 2, "orders": 3})

    def test_interactive_cli_resumes_and_generates_sql_files(self):
        intro = {
            "actors": ["Customer"], "entities": ["customer", "order"],
            "processes": ["place order"], "requirements": ["keep order records"], "ambiguities": [],
        }
        agent, _ = self.service([
            intro, {"questions": ["How many customers?"]},
            {**self.assessment, "ready": False, "questions": ["Does an order need a customer?"]},
            self.assessment, dbms_choice(), {"design": model()},
            {"reason": "Specify currency", "requirements": REQUIREMENTS,
             "design": {**model(), "assumptions": ["All amounts are USD"]}}, self.sql,
        ])
        async def exercise():
            app = Workspace(agent)
            async with app.run_test(size=(120, 40)) as pilot:
                async def send(text):
                    app.query_one(Composer).load_text(text)
                    await pilot.press("enter")
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
                    await pilot.pause()

                await send("Customers place orders")
                self.assertEqual(app.session.state, Stage.INTERVIEWING)
                await send("1000")
                await send("Yes")
                self.assertEqual(app.session.state, Stage.DESIGN_READY)
                await send("/revise Use USD for order amounts")
                self.assertEqual(app.session.active_version, 2)
                await send("/review")
                self.assertEqual(app.artifacts[0][0], "v2/assumptions.md")
                files = app.query_one("#files")
                files.highlighted = next(i for i, (name, _) in enumerate(app.artifacts) if name == "v1/assumptions.md")
                await pilot.press("enter")
                self.assertIsInstance(app.screen, Preview)
                self.assertIn("Amounts are in a single currency", app.screen.content)
                await pilot.press("escape")
                app.query_one(Composer).focus()
                await send("/approve")
                self.assertIsInstance(app.screen, Confirm)
                await pilot.click("#confirm")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(app.session.state, Stage.APPROVED)
                await send("/sql")
                self.assertEqual(app.session.state, Stage.SQL_GENERATED)
                await pilot.press("ctrl+b")
                self.assertFalse(app.query_one("#sidebar").display)

        asyncio.run(exercise())

        path, = self.cfg.state_dir.glob("*.json")
        session = agent.get(path.stem)
        self.assertEqual(session.state, Stage.SQL_GENERATED)
        self.assertEqual(len(session.interview_rounds), 2)
        self.assertTrue(Path(session.design.artifacts["schema.sql"]).is_file())

    def test_workspace_execute_sql_provisions_or_loads_existing_server(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        agent.llm.transport = ScriptedTransport([self.sql])
        files = agent.generate_sql(session.session_id)
        session = agent.get(session.session_id)
        session.dbms_choice["selected"] = "PostgreSQL"
        agent.store.save(session)

        async def exercise():
            app = Workspace(agent)
            async with app.run_test(size=(100, 27)) as pilot:
                await app.show_session(session)

                async def send(command):
                    app.query_one(Composer).focus()
                    app.query_one(Composer).load_text(command)
                    await pilot.press("enter")

                with patch.dict("os.environ", DBA_AGENT_SQL_PASSWORD="shared-password"):
                    await send("/execute-sql")
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
                self.assertEqual(agent.sql_inspection_commands(session.session_id), commands)
                with patch.object(app, "show_sql_commands") as show_commands:
                    await send("/sql-commands")
                    show_commands.assert_awaited_once_with(commands)
                provision.assert_called_once()
                self.assertEqual(provision.call_args.args, (Path(files["schema"]), Path(files["seed"])))
                self.assertRegex(provision.call_args.kwargs["database"], r"^dba_customers_v1_[a-f0-9]{8}$")
                self.assertEqual(provision.call_args.kwargs["username"], "shared_user")
                self.assertEqual(provision.call_args.kwargs["password"], "shared-password")

                await send('/execute-sql local-db "test database" tester')
                self.assertIsInstance(app.screen, SQLConnection)
                await pilot.press("escape")
                execute.assert_not_called()

                await send('/execute-sql local-db "test database" tester')
                self.assertTrue(await pilot.click("#sql-run"))
                self.assertIsInstance(app.screen, SQLConnection)
                execute.assert_not_called()
                password = app.screen.query_one("#sql-password", Input)
                self.assertTrue(password.password)
                password.value = "test password"
                password.focus()
                await pilot.press("enter")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, SQLConnection)
                await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
                execute.assert_called_once_with(Path(files["schema"]), Path(files["seed"]), dbms="PostgreSQL",
                                                container="local-db", database="test database",
                                                username="tester", password="test password")

                with patch.dict("os.environ", DBA_AGENT_SQL_PASSWORD="from-env"):
                    await send('/execute-sql local-db "test database" tester')
                    await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10)
                self.assertEqual(execute.call_count, 2)
                self.assertEqual(execute.call_args.kwargs["password"], "from-env")

        commands = {"list_tables": "docker exec list", "preview_rows": "docker exec rows"}
        with patch.dict("os.environ", DBA_AGENT_SQL_USER="shared_user", DBA_AGENT_SQL_PASSWORD=""), patch(
            "dba_agent.service.execute_docker_sql", return_value={"executed": True, **files, "inspection_commands": commands}
        ) as execute, patch("dba_agent.service.provision_docker_sql", return_value={"executed": True, **files, "inspection_commands": commands}) as provision:
            asyncio.run(exercise())

    def test_sql_inspection_commands_require_successful_current_version(self):
        agent, session = self.through_design()
        with self.assertRaisesRegex(StateError, "Run `/execute-sql` successfully first"):
            agent.sql_inspection_commands(session.session_id)
        session.metadata["sql_inspection"] = {"version": session.active_version, "commands": {"list_tables": "old"}}
        agent.store.save(session)
        with self.assertRaisesRegex(StateError, "Run `/execute-sql` successfully first"):
            agent.sql_inspection_commands(session.session_id)

    def test_workspace_resumes_previews_and_confirms_deletion(self):
        agent, session = self.through_design()

        async def exercise():
            app = Workspace(agent)
            async with app.run_test(size=(100, 35)) as pilot:
                await pilot.press("ctrl+l", "enter")
                await pilot.pause()
                self.assertEqual(app.session.session_id, session.session_id)
                app.query_one(Composer).load_text("/delete")
                await pilot.press("enter")
                await pilot.click("#cancel")
                self.assertEqual(agent.get(session.session_id).state, Stage.DESIGN_READY)
                app.query_one(Composer).focus()
                app.query_one(Composer).load_text("/delete")
                await pilot.press("enter")
                await pilot.click("#confirm")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsNone(app.session)
                self.assertFalse(agent.store.path_for(session.session_id).exists())
                self.assertTrue(Path(session.design.artifacts["requirements.md"]).is_file())
                await pilot.resize_terminal(65, 25)
                self.assertFalse(app.query_one("#sidebar").display)
                self.assertGreater(app.query_one(Composer).size.width, 40)

        asyncio.run(exercise())

    def test_bad_model_does_not_advance_state(self):
        agent, session = self.through_design()
        agent.llm.transport = ScriptedTransport([{"reason": "invalid model", "requirements": REQUIREMENTS, "dbms_choice": dbms_choice(), "design": {}}])
        with self.assertRaises(StateError):
            agent.revise(session.session_id, "add new entity")
        self.assertEqual(agent.get(session.session_id).active_version, 1)
        versions = self.cfg.output_dir / session.session_id / "versions"
        self.assertEqual(json.loads((versions / "index.json").read_text())["active_version"], 1)
        self.assertFalse((versions / "v2").exists())

    def test_sql_repair_appends_seed_for_missing_table(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        bad = {"schema_sql": self.sql["schema_sql"], "seed_sql": self.sql["seed_sql"].split("; ", 1)[0] + ";"}
        fragment = self.sql["seed_sql"].split("; ", 1)[1]
        agent.llm.transport = ScriptedTransport([bad, {"patches": {"append:seed": fragment}}])
        result = agent.generate_sql(session.session_id)
        self.assertEqual(result["attempts"], 2)
        self.assertTrue(Path(result["seed"]).read_text().startswith(bad["seed_sql"]))
        self.assertEqual(agent.llm.records[-1]["input"]["editable"], ["append:seed"])
        self.assertTrue((self.cfg.output_dir / "sql-validation.jsonl").exists())

    def test_sql_repair_sends_only_failing_statements_and_shortens_followup(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        broken = dict(self.sql, seed_sql=self.sql["seed_sql"].replace("25.40", "'invalid'").replace("19.00", "-1"))
        good_insert = self.sql["seed_sql"].split("; ", 1)[1]
        bodies = []
        responses = ScriptedTransport([broken, {"patches": {"seed:2": good_insert.replace("19.00", "-1")}},
                                      {"patches": {"seed:2": good_insert}}])

        def transport(url, key, body, timeout):
            bodies.append(body)
            return responses(url, key, body, timeout)

        agent.llm.transport = transport
        result = agent.generate_sql(session.session_id)
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(Path(result["seed"]).read_text(), self.sql["seed_sql"] + "\n")
        first, followup = [json.loads(body["messages"][1]["content"]) for body in bodies[1:]]
        self.assertIn("Incompatible SQLite type", first["validation_error"])
        self.assertIn("CHECK constraint failed", followup["validation_error"])
        for repair in (first, followup):
            self.assertEqual(set(repair["statements"]), {"seed:2", "schema:2"})
            self.assertEqual(repair["editable"], ["seed:2"])
            self.assertNotIn("design", repair)
        self.assertLess(len(bodies[2]["messages"][0]["content"]), len(bodies[1]["messages"][0]["content"]))

    def test_sql_repair_rejects_unrelated_edits_and_leaves_failed_artifacts_unpublished(self):
        agent, session = self.through_design()
        agent.approve(session.session_id)
        broken = dict(self.sql, seed_sql=self.sql["seed_sql"].replace("25.40", "-1"))
        wrong_patch = {"patches": {"schema:1": "CREATE TABLE unwanted(x INT);"}}
        agent.llm.transport = ScriptedTransport([broken, wrong_patch, wrong_patch])
        with self.assertRaisesRegex(StateError, "SQL failed validation after 3 attempt"):
            agent.generate_sql(session.session_id)
        self.assertIn("patch_error", agent.llm.records[-1]["input"])
        self.assertEqual(agent.get(session.session_id).state, Stage.APPROVED)
        folder = self.cfg.output_dir / session.session_id / "versions" / "v1"
        self.assertFalse((folder / "schema.sql").exists())
        self.assertFalse((folder / "seed.sql").exists())


if __name__ == "__main__":
    unittest.main()
