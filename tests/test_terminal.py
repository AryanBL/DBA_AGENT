"""Keyboard regression coverage for slash-command completion."""
import tempfile
import unittest
from pathlib import Path

from textual.widgets import OptionList

from dba_agent.config import Config
from dba_agent.service import AgentService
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
