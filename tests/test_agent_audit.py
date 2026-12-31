"""Audit tests for the autonomous agent core: real tools, argument checks,
the autonomous loop, verification, subagents, execution log, git and big files.

All file, process and git checks run on real temporary folders. The model is
scripted (no network), except where the tool itself performs a real action.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nanocode import hooks, mcp, memory, tools
from nanocode.agent import (
    AgentRunner,
    AgentStreamFilter,
    _looks_premature,
    _looks_refusal,
    parse_tool_calls,
    strip_tool_lines,
)
from nanocode.config import Config
from nanocode.files import Workspace


class BaseTmp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.config_tmp = self.tmp / ".config"
        self.patches = [
            mock.patch.object(hooks, "HOOKS_PATH", self.config_tmp / "hooks.json"),
            mock.patch.object(mcp, "MCP_PATH", self.config_tmp / "mcp.json"),
            mock.patch.object(memory, "GLOBAL_MEMORY", self.config_tmp / "NANOCODE.md"),
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_tmp)}),
        ]
        for p in self.patches:
            p.start()
        self.ws_root = self.tmp / "project"
        self.ws_root.mkdir()
        self.ws = Workspace(self.ws_root)
        self.cfg = Config()
        self.reg = tools.build_registry(include_subagents=True, include_plugins=False)

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp_obj.cleanup()

    def ctx(self, **kw) -> tools.ToolContext:
        return tools.ToolContext(self.ws, self.cfg, **kw)


# ------------------------------------------------------------ 1. validation
class ToolValidationTests(BaseTmp):
    def test_missing_path_and_other_required_arguments_are_rejected(self):
        ctx = self.ctx()
        out, ok, reason = self.reg.execute(ctx, "read_file", {})
        self.assertFalse(ok)
        self.assertIn("path", out)
        self.assertIn("Не хватает обязательного аргумента", out)
        self.assertIn("неверные аргументы", reason)

        # write_file without path must not create anything
        out, ok, _ = self.reg.execute(ctx, "write_file", {"content": "x"})
        self.assertFalse(ok)
        self.assertIn("path", out)
        self.assertEqual(list(self.ws_root.rglob("*.txt")), [])

        for name, args, key in [
            ("edit_file", {"path": "a.py", "old": "x"}, "new"),
            ("delete_file", {}, "path"),
            ("rename_path", {"src": "a"}, "dst"),
            ("copy_path", {"dst": "b"}, "src"),
            ("run_command", {}, "command"),
            ("git_commit", {}, "message"),
            ("subagent", {"role": "developer"}, "task"),
            ("mcp_call", {"server": "s"}, "tool"),
            ("recall", {}, "query"),
        ]:
            out, ok, _ = self.reg.execute(ctx, name, args)
            self.assertFalse(ok, f"{name} must fail without {key}")
            self.assertIn(key, out, f"{name}: error must name {key}")

    def test_empty_path_is_rejected_for_file_tools(self):
        ctx = self.ctx()
        out, ok, _ = self.reg.execute(ctx, "write_file", {"path": "   ", "content": "x"})
        self.assertFalse(ok)
        self.assertIn("path", out)
        out, ok, _ = self.reg.execute(ctx, "delete_file", {"path": ""})
        self.assertFalse(ok)

    def test_bad_argument_types_are_rejected_with_explanation(self):
        ctx = self.ctx()
        (self.ws_root / "a.txt").write_text("one\n", encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "read_file", {"path": "a.txt", "offset": "abc"})
        self.assertFalse(ok)
        self.assertIn("должен быть числом", out)
        out, ok, _ = self.reg.execute(ctx, "delete_lines", {"path": "a.txt", "start": "x", "end": 1})
        self.assertFalse(ok)
        self.assertIn("числом", out)
        out, ok, _ = self.reg.execute(ctx, "read_many", {"paths": {"a": 1}})
        self.assertFalse(ok)
        self.assertIn("списком", out)
        out, ok, _ = self.reg.execute(ctx, "update_plan", {"steps": 5})
        self.assertFalse(ok)
        self.assertIn("steps", out)

    def test_argument_aliases_work_like_real_models_use(self):
        ctx = self.ctx()
        out = self.reg.execute(ctx, "write_file", {"file_path": "alias.txt", "text": "привет\n"})
        self.assertTrue(out[1], out)
        self.assertEqual((self.ws_root / "alias.txt").read_text(encoding="utf-8"), "привет\n")

        out = self.reg.execute(ctx, "edit_file", {"filename": "alias.txt", "old_string": "привет", "new_string": "пока"})
        self.assertTrue(out[1], out)
        self.assertEqual((self.ws_root / "alias.txt").read_text(encoding="utf-8"), "пока\n")

        out = self.reg.execute(ctx, "run_command", {"cmd": "python3 -c \"print(2+3)\""})
        self.assertTrue(out[1], out)
        self.assertIn("5", out[0])

        out = self.reg.execute(ctx, "copy_path", {"from": "alias.txt", "to": "alias2.txt"})
        self.assertTrue(out[1], out)
        self.assertTrue((self.ws_root / "alias2.txt").is_file())

        out = self.reg.execute(ctx, "rename_path", {"from": "alias2.txt", "to": "alias3.txt"})
        self.assertTrue(out[1], out)
        self.assertTrue((self.ws_root / "alias3.txt").is_file())

        # JSON list passed as a string
        out = self.reg.execute(ctx, "read_many", {"paths": '["alias.txt", "alias3.txt"]'})
        self.assertTrue(out[1], out)
        self.assertIn("пока", out[0])

        out = self.reg.execute(ctx, "read_file", {"file": "alias.txt"})
        self.assertTrue(out[1], out)
        self.assertIn("пока", out[0])

    def test_unknown_tool_returns_error_not_crash(self):
        ctx = self.ctx()
        out, ok, reason = self.reg.execute(ctx, "nope_tool", {})
        self.assertFalse(ok)
        self.assertIn("неизвестный инструмент", out.lower())
        self.assertIn("нет такого инструмента", reason)

    def test_real_tool_error_is_returned_to_the_model(self):
        ctx = self.ctx()
        out, ok, reason = self.reg.execute(ctx, "read_file", {"path": "missing.py"})
        self.assertFalse(ok)
        self.assertIn("не найден", out)
        self.assertIn("не найден", reason)
        # edit_file with absent old fragment reports a real error
        (self.ws_root / "e.txt").write_text("abc\n", encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "edit_file", {"path": "e.txt", "old": "zzz", "new": "y"})
        self.assertFalse(ok)
        self.assertIn("не найден", out)
        self.assertEqual((self.ws_root / "e.txt").read_text(encoding="utf-8"), "abc\n")


# --------------------------------------------------------- 2. file system
class FileSystemAuditTests(BaseTmp):
    def test_all_file_operations_really_change_disk(self):
        ctx = self.ctx()
        self.reg.execute(ctx, "mkdir", {"path": "pkg/sub"})
        self.assertTrue((self.ws_root / "pkg/sub").is_dir())
        self.reg.execute(ctx, "write_file", {"path": "pkg/sub/app.py", "content": "a = 1\nb = 2\n"})
        self.assertTrue((self.ws_root / "pkg/sub/app.py").is_file())
        self.reg.execute(ctx, "edit_file", {"path": "pkg/sub/app.py", "old": "a = 1", "new": "a = 10"})
        self.assertIn("a = 10", (self.ws_root / "pkg/sub/app.py").read_text(encoding="utf-8"))
        self.reg.execute(ctx, "insert_lines", {"path": "pkg/sub/app.py", "after_line": 1, "content": "c = 3"})
        self.assertIn("c = 3", (self.ws_root / "pkg/sub/app.py").read_text(encoding="utf-8"))
        self.reg.execute(ctx, "delete_lines", {"path": "pkg/sub/app.py", "start": 2, "end": 2})
        self.assertNotIn("c = 3", (self.ws_root / "pkg/sub/app.py").read_text(encoding="utf-8"))
        self.reg.execute(ctx, "copy_path", {"src": "pkg/sub/app.py", "dst": "pkg/sub/copy.py"})
        self.assertTrue((self.ws_root / "pkg/sub/copy.py").is_file())
        self.reg.execute(ctx, "rename_path", {"src": "pkg/sub/copy.py", "dst": "pkg/moved.py"})
        self.assertFalse((self.ws_root / "pkg/sub/copy.py").exists())
        self.assertTrue((self.ws_root / "pkg/moved.py").is_file())
        self.assertTrue(any(dst == "pkg/moved.py" for _src, dst in ctx.renamed))
        self.reg.execute(ctx, "delete_file", {"path": "pkg/moved.py"})
        self.assertFalse((self.ws_root / "pkg/moved.py").exists())
        out, ok, _ = self.reg.execute(ctx, "read_file", {"path": "pkg/sub/app.py"})
        self.assertTrue(ok)
        self.assertIn("a = 10", out)
        self.assertIn("b = 2", out)
        self.assertIn("pkg/sub/app.py", ctx.created)
        self.assertIn("pkg/sub/app.py", ctx.edited)
        self.assertIn("pkg/moved.py", ctx.deleted)
        # after the move the old path is no longer listed as a created file
        self.assertNotIn("pkg/sub/copy.py", ctx.created)
        # verification accepts renamed-then-deleted files as a valid final state
        runner = AgentRunner(self.cfg, None, self.ws, chat_fn=lambda m: "Готово.")
        runner.ctx = ctx
        ok_v, issues, _info = runner._verify_changes()
        self.assertTrue(ok_v, issues)

    def test_failed_file_operations_never_claim_success(self):
        ctx = self.ctx()
        # delete a missing file
        out, ok, _ = self.reg.execute(ctx, "delete_file", {"path": "ghost.txt"})
        self.assertFalse(ok)
        self.assertNotIn("ghost.txt", ctx.deleted)
        self.assertNotIn("ghost.txt", ctx.changed)
        # write_file onto a directory
        (self.ws_root / "dir").mkdir()
        out, ok, _ = self.reg.execute(ctx, "write_file", {"path": "dir", "content": "x"})
        self.assertFalse(ok)
        self.assertNotIn("dir", ctx.created)
        # mkdir where a file exists
        (self.ws_root / "f.txt").write_text("x", encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "mkdir", {"path": "f.txt"})
        self.assertFalse(ok)
        # rename onto an existing target
        out, ok, _ = self.reg.execute(ctx, "rename_path", {"src": "f.txt", "dst": "dir"})
        self.assertFalse(ok)
        self.assertTrue((self.ws_root / "f.txt").is_file())
        # copy onto an existing target
        out, ok, _ = self.reg.execute(ctx, "copy_path", {"src": "f.txt", "dst": "dir"})
        self.assertFalse(ok)
        # failed edit is not recorded
        out, ok, _ = self.reg.execute(ctx, "edit_file", {"path": "f.txt", "old": "no-such", "new": "y"})
        self.assertFalse(ok)
        self.assertNotIn("f.txt", ctx.edited)

    def test_rename_and_copy_are_rollback_safe(self):
        ctx = self.ctx()
        (self.ws_root / "orig.txt").write_text("original\n", encoding="utf-8")
        self.reg.execute(ctx, "rename_path", {"src": "orig.txt", "dst": "renamed.txt"})
        self.assertTrue((self.ws_root / "renamed.txt").is_file())
        tools.rollback_checkpoint(self.ws_root, ctx.auto_checkpoint)
        self.assertTrue((self.ws_root / "orig.txt").is_file())
        self.assertFalse((self.ws_root / "renamed.txt").exists())

        ctx2 = self.ctx()
        self.reg.execute(ctx2, "copy_path", {"src": "orig.txt", "dst": "copied.txt"})
        self.assertTrue((self.ws_root / "copied.txt").is_file())
        tools.rollback_checkpoint(self.ws_root, ctx2.auto_checkpoint)
        self.assertFalse((self.ws_root / "copied.txt").exists())
        self.assertTrue((self.ws_root / "orig.txt").is_file())

    def test_delete_after_create_reports_both_real_actions(self):
        ctx = self.ctx()
        events = []
        ctx.emit = events.append
        self.reg.execute(ctx, "write_file", {"path": "tmp.txt", "content": "x"})
        self.reg.execute(ctx, "delete_file", {"path": "tmp.txt"})
        self.assertFalse((self.ws_root / "tmp.txt").exists())
        # final state: the file is deleted, not "created"
        self.assertNotIn("tmp.txt", ctx.created)
        self.assertIn("tmp.txt", ctx.deleted)
        touches = [e for e in events if e[0] == "file"]
        self.assertEqual([e[2] for e in touches], ["created", "deleted"])
        file_done = [e for e in events if e[0] == "file_done"]
        self.assertEqual(len(file_done), 2)
        self.assertEqual(file_done[0][2], "")
        self.assertEqual(file_done[1][2], "")


# ----------------------------------------------------------- 3. big files
class LargeFileTests(BaseTmp):
    def test_read_file_reads_over_1000_lines_and_reports_partial(self):
        ctx = self.ctx()
        lines = [f"line{i:05d}" for i in range(1, 2501)]
        (self.ws_root / "big.txt").write_text("\n".join(lines), encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "read_file", {"path": "big.txt", "offset": 1, "limit": 1500})
        self.assertTrue(ok)
        self.assertIn("line00001", out)
        self.assertIn("line01500", out)
        self.assertIn("ЧАСТИЧНО", out)
        self.assertIn("offset=1501", out)
        out2, ok, _ = self.reg.execute(ctx, "read_file", {"path": "big.txt", "offset": 1501, "limit": 1500})
        self.assertTrue(ok)
        self.assertIn("line02500", out2)
        self.assertIn("полностью", out2)

    def test_sequential_reading_has_no_gaps(self):
        ctx = self.ctx()
        count = 900
        body = "\n".join(f"{i:04d} " + "x" * 150 for i in range(1, count + 1))
        (self.ws_root / "wide.txt").write_text(body, encoding="utf-8")
        seen: list[int] = []
        offset = 1
        rounds = 0
        while True:
            rounds += 1
            self.assertLess(rounds, 30, "reading must finish in bounded steps")
            out, ok, _ = self.reg.execute(ctx, "read_file", {"path": "wide.txt", "offset": offset, "limit": 200})
            self.assertTrue(ok, out)
            for line in out.splitlines():
                if "| " in line:
                    num = line.split("|", 1)[0].strip()
                    if num.isdigit():
                        seen.append(int(num))
            if "прочитан полностью" in out:
                break
            hint = [l for l in out.splitlines() if "offset=" in l]
            self.assertTrue(hint, out)
            offset = int(hint[-1].split("offset=")[1].split()[0])
        self.assertEqual(seen, list(range(1, count + 1)))
        self.assertGreater(rounds, 1)

    def test_read_many_reports_skipped_files_honestly(self):
        ctx = self.ctx()
        paths = []
        for i in range(25):
            name = f"f{i}.txt"
            (self.ws_root / name).write_text(f"content {i}\n", encoding="utf-8")
            paths.append(name)
        out, ok, _ = self.reg.execute(ctx, "read_many", {"paths": paths})
        self.assertTrue(ok)
        self.assertIn("content 0", out)
        self.assertIn("Не прочитаны", out)
        self.assertIn("f24.txt", out)


# ------------------------------------------------------------------ 4. git
@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitAuditTests(BaseTmp):
    def test_git_operations_are_real_and_verified(self):
        ctx = self.ctx()
        # not a repository yet
        out, ok, reason = self.reg.execute(ctx, "git_status", {})
        self.assertFalse(ok)
        self.assertIn("git_init", out)

        out, ok, _ = self.reg.execute(ctx, "git_init", {})
        self.assertTrue(ok, out)
        self.assertTrue((self.ws_root / ".git").is_dir())

        (self.ws_root / "a.txt").write_text("one\n", encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "git_commit", {"message": "first commit"})
        self.assertTrue(ok, out)
        self.assertIn("подтверждён git", out)
        self.assertIn("first commit", out)
        head1 = tools._git_head(ctx)
        self.assertTrue(head1)

        # nothing to commit -> explicitly not confirmed
        out, ok, reason = self.reg.execute(ctx, "git_commit", {"message": "empty"})
        self.assertFalse(ok)
        self.assertIn("не создан", out)
        self.assertEqual(tools._git_head(ctx), head1)

        self.assertIn("first commit", self.reg.execute(ctx, "git_log", {})[0])

        (self.ws_root / "a.txt").write_text("two\n", encoding="utf-8")
        out, ok, _ = self.reg.execute(ctx, "git_diff", {})
        self.assertIn("+two", out)

        out, ok, _ = self.reg.execute(ctx, "git_branch", {"name": "feature"})
        self.assertTrue(ok, out)
        self.assertEqual(tools._git_branch_now(ctx), "feature")
        self.reg.execute(ctx, "git_commit", {"message": "feature work"})
        head_feature = tools._git_head(ctx)

        # revert really reverts the last commit on this branch
        (self.ws_root / "a.txt").write_text("three\n", encoding="utf-8")
        self.reg.execute(ctx, "git_commit", {"message": "third"})
        out, ok, _ = self.reg.execute(ctx, "git_revert", {"commit": "HEAD"})
        self.assertTrue(ok, out)
        self.assertNotEqual(tools._git_head(ctx), head_feature)
        self.assertEqual((self.ws_root / "a.txt").read_text(encoding="utf-8"), "two\n")

        default = "master" if "master" in self.reg.execute(ctx, "git_branches", {})[0] and "main" not in self.reg.execute(ctx, "git_branches", {})[0] else "main"
        out, ok, _ = self.reg.execute(ctx, "git_checkout", {"name": default})
        self.assertTrue(ok, out)
        self.assertEqual(tools._git_branch_now(ctx), default)
        out, ok, _ = self.reg.execute(ctx, "git_merge", {"name": "feature"})
        self.assertTrue(ok, out)
        self.assertIn("подтверждено git", out)
        self.assertIn("feature work", self.reg.execute(ctx, "git_log", {})[0])


# ----------------------------------------------------- 5. helpers and rules
class AgentRuleHelperTests(unittest.TestCase):
    def test_premature_announcement_detection(self):
        for text in (
            "Запускаю выполнение.",
            "Сейчас сделаю файл и проверю.",
            "Начинаю работу над проектом.",
            "Создам файл app.py",
            "I will now create the file.",
            "Let me check the project.",
        ):
            self.assertTrue(_looks_premature(text), text)
        for text in (
            "Готово: файл app.py создан и проверен.",
            "Файл создан, тесты пройдены.",
            "Не могу выполнить: нет доступа.",
            "",
        ):
            self.assertFalse(_looks_premature(text), text)
        self.assertTrue(_looks_refusal("Команда отклонена политикой безопасности."))
        self.assertFalse(_looks_refusal("Файл создан."))


# ------------------------------------------------------- 6. agent behaviour
class AgentAuditTests(BaseTmp):
    def make_runner(self, chat_fn, **kw):
        return AgentRunner(self.cfg, None, self.ws, chat_fn=chat_fn, **kw)

    def test_premature_stop_without_tools_is_pushed_back(self):
        replies = [
            "Запускаю выполнение задачи.",
            '@@TOOL {"name": "write_file", "args": {"path": "out.txt", "content": "real\\n"}}',
            "Готово: файл out.txt создан.",
        ]
        seen = []

        def chat(messages):
            seen.append([m["content"] for m in messages])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        events = []
        runner = self.make_runner(chat, emit=events.append, max_steps=6)
        result = runner.run("создай файл out.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "out.txt").read_text(encoding="utf-8"), "real\n")
        self.assertEqual(result["steps"], 3)
        # the first "promise" did not stop the loop: the model was told to continue
        self.assertIn("объявлении намерения", seen[1][-1])
        self.assertTrue(result["verified"])

    def test_continues_after_successful_tool_call_when_model_announces_next_step(self):
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "a.txt", "content": "hello\\n"}}',
            "Продолжаю: сейчас проверю файл командой.",
            '@@TOOL {"name": "run_command", "args": {"command": "cat a.txt"}}',
            "Готово: файл создан и проверен командой.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай a.txt и проверь")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"], 4)
        self.assertEqual([e["tool"] for e in result["log"]], ["write_file", "run_command"])
        # the third model call saw the real command output
        self.assertIn("hello", seen[3])

    def test_retry_after_tool_error_and_missing_path(self):
        replies = [
            '@@TOOL {"name": "edit_file", "args": {"path": "missing.txt", "old": "a", "new": "b"}}',
            '@@TOOL {"name": "write_file", "args": {"content": "no path yet"}}',
            '@@TOOL {"name": "write_file", "args": {"path": "fixed.txt", "content": "ok\\n"}}',
            "Готово: файл fixed.txt создан.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай fixed.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "fixed.txt").read_text(encoding="utf-8"), "ok\n")
        self.assertEqual([e["tool"] for e in result["log"]], ["edit_file", "write_file", "write_file"])
        self.assertFalse(result["log"][0]["ok"])
        self.assertIn("не найден", result["log"][0]["error"])
        self.assertFalse(result["log"][1]["ok"])
        self.assertIn("path", result["log"][1]["result"])
        self.assertTrue(result["log"][2]["ok"])
        # the model really got the error text back
        self.assertIn("Ошибка", seen[1])
        self.assertIn("Не хватает обязательного аргумента", seen[2])

    def test_false_success_without_tools_is_rejected(self):
        reply = "Готово: файл result.txt создан и проверен."

        def chat(messages):
            return reply

        runner = self.make_runner(chat, max_steps=5)
        result = runner.run("создай файл result.txt с текстом")
        self.assertFalse(result["ok"])
        self.assertFalse(result["stopped"])
        self.assertIn("не подтверждена", result["stop_reason"])
        self.assertIn("Не подтверждено", result["text"])
        self.assertFalse((self.ws_root / "result.txt").exists())
        self.assertEqual(result["tools"], 0)
        self.assertEqual(result["steps"], 2)

    def test_refusal_after_real_denied_tool_is_accepted(self):
        replies = [
            '@@TOOL {"name": "run_command", "args": {"command": "rm -rf / && echo sudo"}}',
            "Команда отклонена политикой безопасности, выбрал безопасный путь.",
        ]

        def chat(messages):
            return replies[0] if len(messages) == 2 else replies[1]

        runner = self.make_runner(chat, max_steps=5)
        result = runner.run("удали системную папку")
        self.assertTrue(result["ok"], result)
        self.assertIn("отклонена", result["text"])
        self.assertFalse(result["log"][0]["ok"])

    def test_verification_catches_syntax_error_and_loop_fixes_it(self):
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "broken.py", "content": "def f(:\\n    pass\\n"}}',
            "Готово: модуль broken.py создан.",
            '@@TOOL {"name": "write_file", "args": {"path": "broken.py", "content": "def f():\\n    return 1\\n"}}',
            "Готово: ошибка исправлена.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай модуль broken.py")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["verified"])
        self.assertEqual(result["verification"]["syntax_checked"], 1)
        self.assertIn("def f():", (self.ws_root / "broken.py").read_text(encoding="utf-8"))
        # after the first final answer the model was told about the real syntax error
        self.assertTrue(any("ошибки синтаксиса" in text for text in seen), seen)
        self.assertIn("Проверено инструментами", result["text"])
        self.assertEqual(result["steps"], 4)

    def test_verification_runs_real_tests_and_feeds_failure_back(self):
        (self.ws_root / "tests").mkdir()
        (self.ws_root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.ws_root / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n",
            encoding="utf-8",
        )
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "calc.py", "content": "def add(a, b):\\n    return a - b\\n"}}',
            "Готово: калькулятор готов.",
            '@@TOOL {"name": "write_file", "args": {"path": "calc.py", "content": "def add(a, b):\\n    return a + b  # fixed\\n"}}',
            "Готово: калькулятор исправлен, тесты должны проходить.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай calc.py с функцией add и проверь тестами")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["verified"])
        self.assertTrue(result["verification"].get("tests_ran"))
        self.assertTrue(result["verification"].get("tests_ok"))
        self.assertTrue(any("тесты не пройдены" in text for text in seen), seen)
        self.assertEqual((self.ws_root / "calc.py").read_text(encoding="utf-8"), "def add(a, b):\n    return a + b  # fixed\n")
        # the real test run appears in the execution log
        self.assertTrue(any(e["tool"] == "run_tests" for e in result["log"]))

    def test_execution_log_matches_real_operations(self):
        replies = [
            "@@TOOL {\"name\": \"write_file\", \"args\": {\"path\": \"a.txt\", \"content\": \"one\\n\"}}\n"
            "@@TOOL {\"name\": \"edit_file\", \"args\": {\"path\": \"a.txt\", \"old\": \"one\", \"new\": \"two\"}}\n"
            "@@TOOL {\"name\": \"copy_path\", \"args\": {\"src\": \"a.txt\", \"dst\": \"b.txt\"}}\n"
            "@@TOOL {\"name\": \"rename_path\", \"args\": {\"src\": \"b.txt\", \"dst\": \"c.txt\"}}\n"
            "@@TOOL {\"name\": \"delete_file\", \"args\": {\"path\": \"c.txt\"}}\n"
            "@@TOOL {\"name\": \"read_file\", \"args\": {\"path\": \"a.txt\"}}\n"
            "@@TOOL {\"name\": \"run_command\", \"args\": {\"command\": \"python3 -c \\\"import sys; sys.exit(2)\\\"\"}}\n",
            "Готово: операции выполнены, одна команда завершилась с ошибкой.",
        ]
        events = []

        def chat(messages):
            idx = sum(1 for m in messages if m.get("role") == "user") - 1
            return replies[min(idx, len(replies) - 1)]

        runner = self.make_runner(chat, emit=events.append, max_steps=6)
        result = runner.run("выполни операции с файлами")
        self.assertTrue(result["ok"], result)
        log = result["log"]
        self.assertEqual(
            [e["tool"] for e in log],
            ["write_file", "edit_file", "copy_path", "rename_path", "delete_file", "read_file", "run_command"],
        )
        self.assertEqual(
            [e["action"] for e in log],
            ["create", "edit", "copy", "move", "delete", "read", "command"],
        )
        self.assertTrue(all(e["ok"] for e in log[:6]))
        self.assertFalse(log[6]["ok"])
        self.assertIn("код 2", log[6]["error"])
        self.assertEqual(log[6]["error"] != "", True)
        self.assertTrue(all(e["error"] == "" for e in log[:6]))
        self.assertTrue(all(e["seconds"] >= 0 for e in log))
        self.assertIn("two", log[5]["result"])
        self.assertEqual((self.ws_root / "a.txt").read_text(encoding="utf-8"), "two\n")
        self.assertTrue((self.ws_root / "a.txt").is_file())
        # ops shown to the UI are the same real tool operations (plus thinking),
        # and nothing from the model's plain text becomes a log entry.
        op_done = [e for e in events if e[0] == "op_done"]
        tool_done = [e for e in op_done if e[3] in (
            "Создаю файл a.txt", "Изменяю файл a.txt", "Копирую a.txt → b.txt",
            "Переименовываю b.txt → c.txt", "Удаляю файл c.txt", "Читаю файл a.txt",
            "Выполняю команду: python3 -c \"import sys; sys.exit(2)\"",
        )]
        self.assertEqual(len(tool_done), 7)
        self.assertTrue(all(len(e) == 6 and isinstance(e[5], float) for e in tool_done))
        self.assertTrue(all(e[2] is True for e in tool_done[:6]))
        self.assertTrue(tool_done[6][2] is False)

    def test_no_progress_stops_the_loop(self):
        calls = {"n": 0}

        def chat(messages):
            calls["n"] += 1
            return '@@TOOL {"name": "read_file", "args": {}}'

        runner = self.make_runner(chat, max_steps=10)
        result = runner.run("прочитай файл")
        self.assertFalse(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertIn("нет прогресса", result["stop_reason"])
        self.assertEqual(result["steps"], 4)
        self.assertTrue(all(not e["ok"] for e in result["log"]))

    def test_step_limit_saves_progress_in_the_summary(self):
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "a.txt", "content": "one\\n"}}\n'
            '@@TOOL {"name": "write_file", "args": {"path": "b.txt", "content": "two\\n"}}',
            '@@TOOL {"name": "read_file", "args": {"path": "a.txt"}}',
            '@@TOOL {"name": "read_file", "args": {"path": "b.txt"}}',
            "Готово.",
        ]
        seen = []

        def chat(messages):
            seen.append(1)
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=3)
        result = runner.run("создай два файла")
        self.assertTrue(result["stopped"])
        self.assertFalse(result["ok"])
        self.assertIn("лимит шагов", result["stop_reason"])
        self.assertIn("a.txt", result["text"])
        self.assertIn("b.txt", result["text"])
        self.assertIn("Что осталось", result["text"])
        self.assertTrue((self.ws_root / "a.txt").is_file())
        self.assertTrue((self.ws_root / "b.txt").is_file())

    def test_truncated_generation_is_continued_automatically(self):
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "cut.txt", "content": "part"}',  # missing }
            "}\n",
            "Готово: файл cut.txt создан.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=6)
        result = runner.run("создай cut.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "cut.txt").read_text(encoding="utf-8"), "part")
        self.assertTrue(any("оборвался" in text for text in seen), seen)
        self.assertEqual(result["log"][0]["tool"], "write_file")
        self.assertTrue(result["log"][0]["ok"])

    def test_finish_reason_length_triggers_continuation_flag(self):
        runner = self.make_runner(lambda m: "Готово.")
        runner._last_finish_reason = "length"
        self.assertFalse(runner._truncated("Готово."))
        self.assertTrue(runner._truncated("Готово, сейчас созда"))
        runner._last_finish_reason = "stop"
        self.assertFalse(runner._truncated("Готово."))
        self.assertTrue(runner._truncated("```tool\n{\"name\": \"x\"}"))
        self.assertTrue(runner._truncated('@@TOOL {"name": "x", "args": {'))
        self.assertFalse(runner._truncated('@@TOOL {"name": "x", "args": {}}'))

    def test_multi_step_autonomous_cycle_study_plan_act_check(self):
        replies = [
            "@@TOOL {\"name\": \"tree\", \"args\": {}}\n"
            "@@TOOL {\"name\": \"update_plan\", \"args\": {\"steps\": [\"изучить\", \"создать\", \"проверить\"]}}\n"
            "@@TOOL {\"name\": \"read_file\", \"args\": {\"path\": \"data.txt\"}}",
            '@@TOOL {"name": "write_file", "args": {"path": "report.txt", "content": "lines=2\\n"}}',
            '@@TOOL {"name": "run_command", "args": {"command": "python3 -c \\"print(open(\'report.txt\').read().strip())\\""}}',
            "Готово: отчёт report.txt создан и проверен.",
        ]
        seen = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        (self.ws_root / "data.txt").write_text("one\ntwo\n", encoding="utf-8")
        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай report.txt по data.txt и проверь")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["plan"], ["изучить", "создать", "проверить"])
        self.assertEqual((self.ws_root / "report.txt").read_text(encoding="utf-8"), "lines=2\n")
        tools_used = [e["tool"] for e in result["log"]]
        self.assertEqual(tools_used, ["tree", "update_plan", "read_file", "write_file", "run_command"])
        self.assertIn("lines=2", seen[3])  # the model saw the real command output
        self.assertEqual(result["steps"], 4)

    def test_subagent_failure_is_reported_as_tool_error(self):
        replies = [
            '@@TOOL {"name": "subagent", "args": {"role": "developer", "task": "сломайся"}}',
            "Готово: субагент не смог выполнить задачу, сообщаю ошибку.",
        ]
        seen = []

        def chat(messages):
            if "Твоя роль:" in messages[0]["content"]:
                raise RuntimeError("модель субагента недоступна")
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=5)
        result = runner.run("делегируй задачу разработчику")
        self.assertIn("ошибка запуска", result["log"][0]["result"])
        self.assertIn("ошибка субагента", result["log"][0]["error"])
        self.assertFalse(result["log"][0]["ok"])

    def test_unknown_subagent_role_is_rejected(self):
        ctx = self.ctx(run_subagent=lambda role, task, context="": f"ran {role}")
        out, ok, _ = self.reg.execute(ctx, "subagent", {"role": "hacker", "task": "x"})
        self.assertFalse(ok)
        for role in ("developer", "analyst", "tester", "debugger"):
            self.assertIn(role, out)
        out, ok, _ = self.reg.execute(ctx, "subagent", {"role": "tester", "task": "x"})
        self.assertTrue(ok, out)


# ------------------------------------------------ 7. real parallel subagents
class ParallelSubagentTests(BaseTmp):
    def make_runner(self, chat_fn, **kw):
        return AgentRunner(self.cfg, None, self.ws, chat_fn=chat_fn, **kw)

    def test_two_subagents_work_in_parallel_and_return_real_results(self):
        lock = threading.Lock()
        rounds: dict[str, int] = {}
        active = {"now": 0, "max": 0}
        main_rounds = {"n": 0}
        seen_main_results: list[str] = []

        def chat(messages):
            system = messages[0]["content"]
            if "Твоя роль:" in system:
                if "субагент-разработчик" in system:
                    role = "developer"
                    file_name = "dev_out.txt"
                else:
                    role = "tester"
                    file_name = "test_out.txt"
                with lock:
                    rounds[role] = rounds.get(role, 0) + 1
                    n = rounds[role]
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                try:
                    time.sleep(0.15)
                finally:
                    with lock:
                        active["now"] -= 1
                if n == 1:
                    return (
                        f'@@TOOL {{"name": "write_file", "args": {{"path": "{file_name}", '
                        f'"content": "{role} result\\n"}}}}'
                    )
                return f"Отчёт субагента {role}: файл {file_name} создан."
            with lock:
                main_rounds["n"] += 1
                n = main_rounds["n"]
            if n == 1:
                return (
                    '@@TOOL {"name": "subagents", "args": {"tasks": ['
                    '{"role": "developer", "task": "создай dev_out.txt"},'
                    '{"role": "tester", "task": "создай test_out.txt"}]}}'
                )
            seen_main_results.append(messages[-1]["content"])
            return "Готово: оба субагента завершили работу, результаты объединены."

        events = []
        runner = self.make_runner(chat, emit=events.append, max_steps=10)
        result = runner.run("запусти двух субагентов")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "dev_out.txt").read_text(encoding="utf-8"), "developer result\n")
        self.assertEqual((self.ws_root / "test_out.txt").read_text(encoding="utf-8"), "tester result\n")
        # both subagents really ran (each had 2 model rounds) and in parallel
        self.assertEqual(rounds.get("developer"), 2)
        self.assertEqual(rounds.get("tester"), 2)
        self.assertEqual(active["max"], 2)
        # the main agent received both real reports and merged the file changes
        self.assertTrue(seen_main_results)
        self.assertIn("Отчёт субагента developer", seen_main_results[0])
        self.assertIn("Отчёт субагента tester", seen_main_results[0])
        self.assertIn("dev_out.txt", result["created"])
        self.assertIn("test_out.txt", result["created"])
        sub_entries = [e for e in result["log"] if e.get("subagent")]
        self.assertEqual({e["subagent"] for e in sub_entries}, {"developer", "tester"})
        self.assertTrue(all(e["tool"] == "write_file" and e["ok"] for e in sub_entries))
        labels = [e[4] for e in events if e[0] == "op"]
        self.assertTrue(any("Запускаю субагентов параллельно" in label for label in labels))
        self.assertTrue(any("Создаю файл dev_out.txt" in label for label in labels))
        self.assertTrue(any("Создаю файл test_out.txt" in label for label in labels))


# ------------------------------------ 8. no limits, new subagent roles, fixes
LISTED_SUBAGENT_ROLES = ("developer", "analyst", "tester", "debugger")


class UnlimitedAndSubagentRolesTests(BaseTmp):
    def make_runner(self, chat_fn, **kw):
        return AgentRunner(self.cfg, None, self.ws, chat_fn=chat_fn, **kw)

    def test_all_listed_roles_exist_with_prompts_and_titles(self):
        from nanocode.agent import SUBAGENT_ROLES
        from nanocode.subagents import ROLE_INFO, role_title

        for role in LISTED_SUBAGENT_ROLES:
            self.assertIn(role, SUBAGENT_ROLES, role)
            self.assertIn(role, tools.SUBAGENT_ROLE_NAMES, role)
            self.assertIn(role, ROLE_INFO, role)
            self.assertNotEqual(role_title(role), role)
        self.assertEqual(set(SUBAGENT_ROLES), set(LISTED_SUBAGENT_ROLES))
        self.assertEqual(len(SUBAGENT_ROLES), 4)
        self.assertEqual(len(set(SUBAGENT_ROLES.values())), len(SUBAGENT_ROLES))

    def test_role_title_is_shown_in_thinking_label(self):
        spec = self.reg.get("subagent")
        label = tools.format_label(spec, {"role": "analyst", "task": "изучи проект"})
        self.assertEqual(label, "Запускаю субагента Analyst Agent: изучи проект")
        label2 = tools.format_label(self.reg.get("subagents"), {"tasks": [{"role": "tester", "task": "проверь тесты"}]})
        self.assertEqual(label2, "Запускаю субагента Tester Agent: проверь тесты")

    def test_no_step_or_time_limit_by_default(self):
        runner = self.make_runner(lambda m: "ok")
        self.assertEqual(runner.max_steps, 0)
        self.assertEqual(runner.max_seconds, 0)
        # an explicit step limit still stops the loop (old behaviour stays)
        replies = ['@@TOOL {"name": "write_file", "args": {"path": "a.txt", "content": "x\\n"}}']

        def chat(messages):
            return replies[0]

        limited = self.make_runner(chat, max_steps=1)
        result = limited.run("создай a.txt")
        self.assertTrue(result["stopped"])
        self.assertIn("лимит шагов", result["stop_reason"])
        self.assertEqual((self.ws_root / "a.txt").read_text(encoding="utf-8"), "x\n")

    def test_subagent_has_no_step_or_time_cap(self):
        from nanocode import agent as agent_module

        created: list[tuple[int, int, int]] = []
        orig_init = agent_module.AgentRunner.__init__

        def spy(self, *args, **kwargs):
            orig_init(self, *args, **kwargs)
            created.append((self.depth, self.max_steps, self.max_seconds))

        seen: list[str] = []

        def chat(messages):
            if "Твоя роль:" in messages[0]["content"]:
                return "Отчёт: факты найдены."
            if len(messages) == 2:
                return '@@TOOL {"name": "subagent", "args": {"role": "analyst", "task": "найди факты"}}'
            seen.append(messages[-1]["content"])
            return "Готово: субагент нашёл факты."

        runner = self.make_runner(chat)
        with mock.patch.object(agent_module.AgentRunner, "__init__", spy):
            result = runner.run("делегируй поиск субагенту")
        self.assertTrue(result["ok"], result)
        self.assertIn((1, 0, 0), created)
        self.assertTrue(any(e["tool"] == "subagent" and e["ok"] for e in result["log"]))
        self.assertTrue(seen and "Analyst Agent" in seen[0])

    def test_parallel_subagents_accept_more_than_six_tasks(self):
        seen: list[str] = []
        ctx = self.ctx(run_subagent=lambda role, task, context="": (seen.append(role) or f"ok {role}"))
        tasks = [{"role": "analyst", "task": f"задача {i}"} for i in range(10)]
        out, ok, _ = self.reg.execute(ctx, "subagents", {"tasks": tasks})
        self.assertTrue(ok, out)
        self.assertEqual(len(seen), 10)
        self.assertIn("=== Субагент 10", out)

    def test_write_file_accepts_content_aliases(self):
        ctx = self.ctx()
        out, ok, _ = self.reg.execute(ctx, "write_file", {"path": "alias1.txt", "contents": "hi"})
        self.assertTrue(ok, out)
        self.assertEqual((self.ws_root / "alias1.txt").read_text(encoding="utf-8"), "hi")
        out, ok, _ = self.reg.execute(ctx, "write_file", {"file_name": "alias2.txt", "text": "yo"})
        self.assertTrue(ok, out)
        self.assertEqual((self.ws_root / "alias2.txt").read_text(encoding="utf-8"), "yo")

    def test_cut_tool_call_is_continued_and_file_is_created(self):
        calls = {"n": 0}

        def chat(messages):
            calls["n"] += 1
            if calls["n"] == 1:
                return '@@TOOL {"name": "write_file", "args": {"path": "big.txt", "content": "part one '
            if calls["n"] == 2:
                return 'rest"}}'
            return "Готово: файл big.txt создан и проверен."

        runner = self.make_runner(chat, max_steps=6)
        result = runner.run("создай файл big.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "big.txt").read_text(encoding="utf-8"), "part one rest")
        self.assertFalse(any("неверные аргументы" in e["error"] for e in result["log"]))

    def test_xml_tool_call_tags_are_hidden_and_parsed(self):
        raw = (
            "Сейчас создам файл.\n"
            '<tool_call>{"name": "write_file", "args": {"path": "xml.txt", "content": "ok\\n"}}</tool_call>\n'
            "<tool_call:start>\n{\"name\": \"read_file\", \"args\": {\"path\": \"xml.txt\"}}\n<tool_call:end>\n"
            "<|tool_call|>\nГотово."
        )
        calls = parse_tool_calls(raw)
        self.assertEqual([c["name"] for c in calls], ["write_file", "read_file"])
        self.assertEqual(calls[0]["args"]["path"], "xml.txt")
        visible = strip_tool_lines(raw)
        for tag in ("<tool_call", "tool_call:start", "<|tool_call|>", "\"name\""):
            self.assertNotIn(tag, visible)
        self.assertIn("Сейчас создам файл.", visible)
        self.assertIn("Готово.", visible)

    def test_xml_tool_call_tags_never_reach_chat_output(self):
        replies = [
            '<tool_call:start>\ntool_code()\n<tool_call:end>',
            "Привет! Чем помочь?",
        ]
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        events: list[tuple] = []
        runner = self.make_runner(chat, emit=events.append, max_steps=4)
        result = runner.run("привет")
        deltas = [ev[1] for ev in events if ev and ev[0] == "delta"]
        joined = "".join(deltas) + result["text"]
        self.assertNotIn("<tool_call", joined)
        self.assertNotIn("tool_code", joined)
        self.assertIn("Привет", result["text"])
        self.assertTrue(any("XML" in text for text in seen))

    def test_harmony_rfl_tool_calls_are_hidden_and_parsed(self):
        raw = (
            '<|start|>assistant to=subagent<|channel|>analysis <|constrain|>xml<|message|>'
            '<rfl:parameter name="task">Сделай игру</rfl:parameter><|call|>\n'
            "Запускаю субагента.\n"
            'name="subagent"\nname="task"Определи точки\n</rfl:parameter>\n'
            'name="subagents"\nname="tasks"[{"role":"architect","task":"код"}]\n'
            '<rfl:parameter name="path">a.py</rfl:parameter>\nГотово.'
        )
        calls = parse_tool_calls(raw)
        self.assertEqual([c["name"] for c in calls], ["subagent"])
        self.assertEqual(calls[0]["args"]["task"], "Сделай игру")
        filt = AgentStreamFilter()
        out = "".join(filt.feed(raw[i:i + 7]) for i in range(0, len(raw), 7)) + filt.flush()
        for junk in ("rfl", "name=", "subagent", "tasks", "architect", "assistant", "analysis", "xml"):
            self.assertNotIn(junk, out)
        self.assertIn("Запускаю субагента.", out)
        self.assertIn("Готово.", out)
        visible = strip_tool_lines(raw)
        self.assertNotIn("name=", visible)
        self.assertNotIn("rfl", visible)

    def test_harmony_rfl_leak_never_reaches_chat_output(self):
        replies = [
            'name="subagent"\nname="task"Сделай игру\n</rfl:parameter>',
            "Привет! Чем помочь?",
        ]
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        events: list[tuple] = []
        runner = self.make_runner(chat, emit=events.append, max_steps=4)
        result = runner.run("привет")
        deltas = [ev[1] for ev in events if ev and ev[0] == "delta"]
        joined = "".join(deltas) + result["text"]
        for junk in ("rfl", "name=", "subagent"):
            self.assertNotIn(junk, joined)
        self.assertIn("Привет", result["text"])
        self.assertTrue(any("XML" in text for text in seen))

    def test_bare_name_leaks_inline_and_multiline_are_hidden(self):
        raw = (
            'Согласен, начинаю. Сначала смотрю проект.name="project_map"\n'
            'name="list_dir"\n'
            'name="path" string="true"/home/user/racer\n'
            'name="command"\nEOF\nnode --check /tmp/game.js && echo "JS_SYNTAX_OK"\nname="timeout"15\n'
            "Готово: проверил."
        )
        visible = strip_tool_lines(raw)
        self.assertIn("Сначала смотрю проект.", visible)
        self.assertIn("Готово: проверил.", visible)
        for junk in ("name=", "project_map", "list_dir", "racer", "EOF", "node --check", "timeout", "JS_SYNTAX"):
            self.assertNotIn(junk, visible)

    def test_code_blocks_are_hidden_unless_user_asks_for_code(self):
        reply = "Сделал.\n```python\nprint('secret code')\n```\nФайл готов."
        self.assertNotIn("secret code", strip_tool_lines(reply))
        self.assertIn("secret code", strip_tool_lines(reply, hide_code=False))
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return reply

        hidden = self.make_runner(chat, max_steps=2).run("сделай файл")
        self.assertNotIn("secret code", hidden["text"])
        self.assertIn("Файл готов.", hidden["text"])
        shown = self.make_runner(chat, max_steps=2).run("покажи код")
        self.assertIn("secret code", shown["text"])

    def test_fake_action_claim_without_tools_is_not_accepted(self):
        replies = [
            'name="update_plan"\nname="steps"["сделать игру"]\nСначала смотрю проект и запускаю субагентов.',
            "Задача завершена. Файл создан.",
            "Не могу выполнить: инструменты недоступны.",
        ]
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        events: list[tuple] = []
        runner = self.make_runner(chat, emit=events.append, max_steps=8)
        result = runner.run("сделай игру")
        joined = "".join(ev[1] for ev in events if ev and ev[0] == "delta")
        self.assertNotIn("name=", joined)
        self.assertNotIn("update_plan", joined)
        self.assertTrue(any("вызов инструмента" in text for text in seen))
        self.assertTrue(any("ни одна операция инструментов" in text for text in seen))
        self.assertIn("Не могу выполнить", result["text"])

    def test_continuation_is_capped_and_stops_without_growth(self):
        calls = {"n": 0}

        def chat(messages):
            calls["n"] += 1
            return 'Готово, сейчас созда'  # never ends cleanly

        runner = self.make_runner(chat, max_steps=3)
        result = runner.run("привет")
        self.assertLessEqual(calls["n"], 1 + 4)
        self.assertLessEqual(sum(1 for e in runner.exec_log if e.get("tool") == "think"), 0)
        self.assertIn("Готово", result["text"])

    def test_broken_json_call_gets_clear_error_and_retry(self):
        replies = [
            '@@TOOL {"name": "write_file", "args": {"path": "x.txt", "content": "a" "b"}}',
            '@@TOOL {"name": "write_file", "args": {"path": "x.txt", "content": "ab\\n"}}',
            "Готово: файл x.txt создан и проверен.",
        ]
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=8)
        result = runner.run("создай x.txt")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.ws_root / "x.txt").read_text(encoding="utf-8"), "ab\n")
        self.assertFalse(result["log"][0]["ok"])
        self.assertIn("некорректный JSON", result["log"][0]["error"])
        self.assertIn("некорректный JSON", seen[1])
        self.assertTrue(result["log"][1]["ok"])



# ------------------------------- 9. JSON tool results and auto subagents
class JsonResultAndAutoSubagentTests(BaseTmp):
    def make_runner(self, chat_fn, **kw):
        return AgentRunner(self.cfg, None, self.ws, chat_fn=chat_fn, **kw)

    def test_tool_results_are_valid_json_for_read_file_and_run_command(self):
        (self.ws_root / "a.txt").write_text("hello\nworld\n", encoding="utf-8")
        replies = [
            '@@TOOL {"name": "read_file", "args": {"path": "a.txt"}}\n'
            '@@TOOL {"name": "run_command", "args": {"command": "echo hi"}}\n'
            '@@TOOL {"name": "run_command", "args": {"command": "python3 -c \\"import sys; sys.exit(3)\\""}}',
            "Готово: файл прочитан, команды выполнены.",
        ]
        seen: list[str] = []

        def chat(messages):
            seen.append(messages[-1]["content"])
            return replies[min(len(seen) - 1, len(replies) - 1)]

        runner = self.make_runner(chat, max_steps=4)
        result = runner.run("прочитай a.txt и выполни echo")
        self.assertTrue(result["ok"], result)
        ok_blocks = {
            m.group(1): json.loads(m.group(2))
            for m in re.finditer(r"@@RESULT ok (\w+)\n(.*?)\n@@END", seen[1], re.DOTALL)
        }
        self.assertIn("read_file", ok_blocks)
        self.assertIn("run_command", ok_blocks)
        self.assertEqual(ok_blocks["read_file"]["tool"], "read_file")
        self.assertTrue(ok_blocks["read_file"]["ok"])
        self.assertIn("hello", ok_blocks["read_file"]["result"])
        self.assertEqual(ok_blocks["run_command"]["tool"], "run_command")
        self.assertIn("hi", ok_blocks["run_command"]["result"])
        err = re.search(r"@@RESULT error run_command\n(.*?)\n@@END", seen[1], re.DOTALL)
        self.assertIsNotNone(err)
        failed = json.loads(err.group(1))
        self.assertEqual(failed["tool"], "run_command")
        self.assertFalse(failed["ok"])
        self.assertIn("error", failed)

    def test_needed_subagents_start_automatically_and_send_real_data(self):
        (self.ws_root / "app.py").write_text("value = 41\n", encoding="utf-8")
        counts: dict[str, int] = {}
        main_rounds = {"n": 0}
        main_seen: list[str] = []
        events: list[tuple] = []

        def chat(messages):
            system = messages[0]["content"]
            if "Твоя роль:" in system:
                role = "analyst" if "аналитик" in system else "debugger"
                counts[role] = counts.get(role, 0) + 1
                if counts[role] == 1:
                    return '@@TOOL {"name": "read_file", "args": {"path": "app.py"}}'
                return f"Отчёт ({role}): данные собраны."
            main_rounds["n"] += 1
            main_seen.append(messages[-1]["content"])
            if main_rounds["n"] == 1:
                return '@@TOOL {"name": "read_file", "args": {"path": "app.py"}}'
            return "Готово: проект изучен, данные субагентов получены."

        runner = self.make_runner(chat, emit=events.append, max_steps=6)
        result = runner.run("проанализируй проект и исправь ошибку в app.py")
        self.assertTrue(result["ok"], result)
        # both subagents ran without the model asking for them
        self.assertEqual(main_rounds["n"], 2)
        self.assertEqual(counts.get("analyst"), 2)
        self.assertEqual(counts.get("debugger"), 2)
        sub_entries = [e for e in result["log"] if e.get("subagent")]
        self.assertEqual({e["subagent"] for e in sub_entries}, {"analyst", "debugger"})
        # the main AI received the real data collected by the subagents
        self.assertIn("value = 41", main_seen[0])
        self.assertIn("Собранные данные", main_seen[0])
        self.assertIn("read_file", main_seen[0])
        labels = [e[4] for e in events if e[0] == "op"]
        self.assertTrue(any("Запускаю субагента Analyst Agent" in label for label in labels))
        self.assertTrue(any("Запускаю субагента Debugger Agent" in label for label in labels))

    def test_auto_subagents_can_be_disabled_explicitly(self):
        main_rounds = {"n": 0}

        def chat(messages):
            if "Твоя роль:" in messages[0]["content"]:
                raise AssertionError("subagent must not start")
            main_rounds["n"] += 1
            return "Привет!"

        runner = self.make_runner(chat, max_steps=2)
        result = runner.run("проанализируй проект без субагентов")
        self.assertEqual(main_rounds["n"], 1)
        self.assertTrue(result["ok"], result)


if __name__ == "__main__":
    unittest.main()
