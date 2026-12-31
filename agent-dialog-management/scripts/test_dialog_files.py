"""Only temporary logs, no clients, API calls or process controls."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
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

    def test_export_refuses_overwriting_another_sessions_transcript(self):
        other = self.root / "other.jsonl"
        other.write_text(json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": "B 的原始转录"}},
            ensure_ascii=False), encoding="utf-8")
        original = other.read_bytes()
        with self.assertRaises(ValueError):
            dialog.export_markdown(self.rec, other)
        self.assertEqual(original, other.read_bytes())                   # 别会话的原始记录不能被 Markdown 覆盖

        with patch.object(dialog, "CODEX_DIR", self.root):                # 数据目录里的状态文件同样受保护
            state = self.root / "notes.json"
            state.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                dialog.export_markdown(self.rec, state)
            self.assertEqual("{}", state.read_text(encoding="utf-8"))

        dialog.export_markdown(self.rec, other, force=True)               # 显式 force 才放行
        self.assertIn("Example question", other.read_text(encoding="utf-8"))

    def test_export_still_overwrites_ordinary_markdown_without_force(self):
        out = self.root / "report.md"
        out.write_text("old", encoding="utf-8")
        dialog.export_markdown(self.rec, out)                             # 普通导出路径的既有行为不变
        self.assertIn("Example question", out.read_text(encoding="utf-8"))

    def test_export_force_flag_on_command_line(self):
        out = self.root / "backup.jsonl"
        out.write_text("keep", encoding="utf-8")
        argv = ["agent_dialog", "export", "sample", "--out", str(out)]
        with patch.object(dialog, "scan_all", return_value=[dict(self.rec)]), \
                patch.object(dialog.sys, "argv", argv), redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):
                dialog.main()
        self.assertEqual("keep", out.read_text(encoding="utf-8"))
        with patch.object(dialog, "scan_all", return_value=[dict(self.rec)]), \
                patch.object(dialog.sys, "argv", argv + ["--force"]), redirect_stdout(io.StringIO()):
            dialog.main()
        self.assertIn("Example question", out.read_text(encoding="utf-8"))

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

    def test_tail_messages_skips_system_context_and_bad_rows(self):
        """面板的 last_messages 与 load_messages 同口径；坏行只丢自己。"""
        env = {"type": "response_item", "payload": {"type": "message", "role": "user",
               "content": "<environment_context>\nexample\n</environment_context>"}}
        note = {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": "<task-notification>\n后台任务完成\n</task-notification>"}}
        bad = {"type": "response_item", "payload": ["not a message"]}
        latest = {"type": "response_item", "payload": {"type": "message", "role": "user",
                  "content": "Latest question"}}
        self.log.write_text("\n".join(json.dumps(x) for x in [env, self.msg, bad, note, latest]),
                            encoding="utf-8")
        self.assertEqual([m[2] for m in dialog.tail_messages(self.rec, 10)],
                         ["Example question", "Latest question"])

    def test_claude_and_doubao_skip_system_context_in_view_and_export(self):
        rows = [
            {"type": "user", "message": {"role": "user",
             "content": "<task-notification>\n后台任务完成\n</task-notification>"}},
            {"type": "assistant", "message": {"role": "assistant", "content": "好的"}},
            {"type": "user", "message": {"role": "user", "content": "真实提问"}},
        ]
        self.log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        rec = {**self.rec, "agent": "claude"}
        self.assertEqual(dialog.load_messages(rec),
                         [("", "assistant", "好的"), ("", "user", "真实提问")])
        out = self.root / "claude.md"
        dialog.export_markdown(rec, out)
        body = out.read_text(encoding="utf-8")
        self.assertNotIn("task-notification", body)          # 注入上下文不进导出
        self.assertIn("真实提问", body)

        self.log.write_text(json.dumps({"role": "user", "content":
                            "<environment_context>\nexample\n</environment_context>"})
                            + "\n" + json.dumps({"role": "user", "content": "真实提问"}),
                            encoding="utf-8")
        self.assertEqual(dialog.load_messages({**self.rec, "agent": "doubao"}),
                         [("", "user", "真实提问")])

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
