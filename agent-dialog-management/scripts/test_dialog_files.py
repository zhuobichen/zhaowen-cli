"""Only temporary logs, no clients, API calls or process controls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import agent_dialog as dialog


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "dialog.jsonl"
        self.rec = dict(agent="codex", _file=str(self.log), id="sample", project="demo", time="")
        self.msg = {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                          "content": "Example question"}}
        self.log.write_text(json.dumps(self.msg))

    def test_no_export_over_original(self):
        original = self.log.read_bytes()
        with self.assertRaises(ValueError):
            dialog.export_markdown(self.rec, self.log)
        self.assertEqual(original, self.log.read_bytes())

    def test_non_object_or_bad_blocks_do_not_hide_following_text(self):
        malformed = {"type": "response_item", "payload": ["not a message"]}
        self.log.write_text("\n".join(json.dumps(x) for x in [None, malformed, self.msg]))
        self.assertEqual(dialog.first_user_text_codex(self.log), "Example question")
        self.assertEqual(dialog.load_messages(self.rec), [("", "user", "Example question")])
        self.assertEqual(dialog.text_from_blocks([{"type": "text", "text": 3},
                                                    {"type": "text", "text": "ok"}]), "ok")

    def test_skip_context_without_hiding_normal_questions(self):
        text = "<environment_context>\nexample\n</environment_context>"
        context = {**self.msg, "payload": {**self.msg["payload"], "content": text}}
        self.log.write_text(json.dumps(context) + "\n" + json.dumps(self.msg))
        self.assertEqual(dialog.first_user_text_codex(self.log), "Example question")
        self.assertEqual(dialog.load_messages(self.rec), [("", "user", "Example question")])

    def test_existing_export_survives_failed_replace(self):
        out = self.root / "report.md"
        out.write_text("old")
        with patch("os.replace", side_effect=OSError("simulated disk error")), self.assertRaises(OSError):
            dialog.export_markdown(self.rec, out)
        self.assertEqual(out.read_text(), "old")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_corrupt_notes_cannot_be_silently_overwritten(self):
        notes = self.root / "notes.json"
        notes.write_text("{")
        with patch.object(dialog, "STATE_DIR", self.root), patch.object(dialog, "NOTES_FILE", notes):
            with self.assertRaises(ValueError):
                dialog.save_notes({"id": "new"})
        self.assertEqual(notes.read_text(), "{")

    def test_claude_and_doubao_skip_bad_rows(self):
        body = {"role": "user", "content": "ok"}
        for agent, valid in [("claude", {"type": "user", "message": body}), ("doubao", body)]:
            self.log.write_text("[]\n" + json.dumps(valid))
            self.assertEqual(dialog.load_messages({**self.rec, "agent": agent}), [("", "user", "ok")])

    def test_old_session_lists_stay_compatible_but_invalid_json_survives(self):
        target = self.root / "open.json"
        with patch.object(dialog, "OPEN_FILE", target):
            target.write_text('["prior"]')
            dialog.save_open([{"id": "second"}])
            self.assertEqual(dialog.load_open()[0]["id"], "second")
            target.write_text("[]x")
            with self.assertRaises(ValueError):
                dialog.save_open([])
            self.assertEqual(target.read_text(), "[]x")
