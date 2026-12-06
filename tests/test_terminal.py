"""Keyboard regression coverage for command completion and model cancellation."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from threading import Event

from textual.widgets import OptionList

from dba_agent.config import Config
from dba_agent.llm import LLMClient
from dba_agent.service import AgentService
from dba_agent.session import Stage
from dba_agent.terminal import COMMANDS, Composer, Workspace


class CommandCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_suggestions_and_keyboard_completion(self):
        with tempfile.TemporaryDirectory() as root:
            app = Workspace(AgentService(Config(output_dir=Path(root))))
            async with app.run_test() as pilot:
                composer = app.query_one(Composer)
                listing = app.query_one("#command-suggestions", OptionList)
                await pilot.press("/")
                self.assertTrue(listing.display)
                self.assertEqual(listing.option_count, len(COMMANDS))
                await pilot.press("s", "q", "l")
                self.assertEqual(listing.option_count, 2)
                await pilot.press("down", "tab")
                self.assertEqual(composer.text, "/sql-commands ")
                self.assertFalse(listing.display)
                self.assertIs(app.focused, composer)
                self.assertEqual(composer.cursor_location, (0, len(composer.text)))
                composer.load_text("/revis")
                await pilot.pause()
                await pilot.press("tab")
                self.assertEqual(composer.text, "/revise ")
                await pilot.press("m", "y", "space", "r", "e", "q")
                self.assertEqual(composer.text, "/revise my req")
                self.assertFalse(listing.display)

    async def test_only_command_prefixes_show_suggestions(self):
        with tempfile.TemporaryDirectory() as root:
            app = Workspace(AgentService(Config(output_dir=Path(root))))
            async with app.run_test() as pilot:
                composer = app.query_one(Composer)
                listing = app.query_one("#command-suggestions", OptionList)
                for text in ("", "hello /", "/unknown", "/revise request", "/sql\n"):
                    composer.load_text(text)
                    await pilot.pause()
                    self.assertFalse(listing.display, text)
                composer.load_text("/h")
                await pilot.pause()
                await pilot.press("escape")
                self.assertFalse(listing.display)
                self.assertEqual(composer.text, "/h")


class ModelCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_escape_stops_intake_and_continue_resends_the_saved_input(self):
        started = Event()
        release = Event()
        finished = Event()
        requests = []
        intake = {"actors": [], "entities": [], "processes": [], "requirements": [], "ambiguities": []}

        def transport(url, key, body, timeout):
            requests.append(body)
            if len(requests) == 1:
                started.set()
                try:
                    release.wait(15)
                    return json.dumps({**intake, "actors": ["stale"]})
                finally:
                    finished.set()
            if len(requests) == 2:
                return json.dumps(intake)
            return '{"questions": ["What does it store?"]}'

        with tempfile.TemporaryDirectory() as root:
            config = Config(state_dir=Path(root) / "state", output_dir=Path(root) / "output")
            agent = AgentService(config, LLMClient(config, transport))
            app = Workspace(agent)
            try:
                async with app.run_test(size=(110, 30)) as pilot:
                    composer = app.query_one(Composer)
                    composer.load_text("A system for library loans.")
                    await pilot.press("enter")
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    self.assertTrue(app.query_one("#stop").display)
                    await pilot.press("escape")
                    await asyncio.wait_for(app.workers.wait_for_complete(), 5)
                    self.assertFalse(finished.is_set())
                    self.assertFalse(app.busy)
                    self.assertFalse(app.query_one("#stop").display)
                    session_id = app.session.session_id
                    saved = agent.get(session_id)
                    self.assertEqual(saved.state, Stage.NEW)
                    self.assertEqual(saved.pending_model["payload"], {"description": "A system for library loans."})
                    self.assertEqual(agent.llm.records[-1]["error_kind"], "interrupted")

                    composer.load_text("/continue")
                    await pilot.press("enter")
                    await asyncio.wait_for(app.workers.wait_for_complete(), 5)
                    self.assertEqual(requests[0], requests[1])
                    self.assertEqual(app.session.pending_questions, ["What does it store?"])
                    self.assertEqual(app.session.pending_model, {})
                    release.set()
                    self.assertTrue(await asyncio.to_thread(finished.wait, 5))
                    self.assertEqual(agent.get(session_id).intake_summary, intake)
            finally:
                release.set()
