"""Tests for the real tool core and the autonomous agent loop.

All tool tests work on real files and real processes in temporary folders.
The agent loop is tested with a scripted model (no network).
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from nanocode import codeintel, hooks, memory, mcp, skills, tools
from nanocode.agent import AgentRunner, AgentStreamFilter, parse_tool_calls, strip_tool_lines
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
        self.reg = tools.build_registry(include_subagents=False, include_plugins=False)

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp_obj.cleanup()

    def ctx(self, **kw) -> tools.ToolContext:
        return tools.ToolContext(self.ws, self.cfg, **kw)

    def call(self, ctx, tool_name: str, **args):
        spec = self.reg.get(tool_name)
        self.assertIsNotNone(spec, f"no tool {tool_name}")
        return spec.func(ctx, args)


class FileToolTests(BaseTmp):
    def test_write_edit_read_insert_delete(self):
        ctx = self.ctx()
        out = self.call(ctx, "write_file", path="src/app.py", content="print('hi')\n")
        self.assertIn("создан", out)
        self.assertEqual((self.ws_root / "src/app.py").read_text(encoding="utf-8"), "print('hi')\n")

        out = self.call(ctx, "edit_file", path="src/app.py", old="hi", new="hello")
        self.assertIn("+1 −1", out)
        self.assertIn("print('hello')", (self.ws_root / "src/app.py").read_text(encoding="utf-8"))

        # old not found -> ToolError with hint
        with self.assertRaises(tools.ToolError):
            self.call(ctx, "edit_file", path="src/app.py", old="нет такого", new="x")

        out = self.call(ctx, "insert_lines", path="src/app.py", after_line=0, content="# header")
        self.assertIn("# header", (self.ws_root / "src/app.py").read_text(encoding="utf-8"))
        out = self.call(ctx, "delete_lines", path="src/app.py", start=1, end=1)
        self.assertNotIn("# header", (self.ws_root / "src/app.py").read_text(encoding="utf-8"))

        # big file, read parts
        (self.ws_root / "big.txt").write_text("\n".join(f"line{i}" for i in range(1, 301)), encoding="utf-8")
        out = self.call(ctx, "read_file", path="big.txt", offset=100, limit=5)
        self.assertIn("line100", out)
        self.assertNotIn("line105", out)
        self.assertIn("offset=105", out)
        out = self.call(ctx, "read_many", paths=["big.txt", "src/app.py"])
        self.assertIn("line1", out)
        self.assertIn("print('hello')", out)

        # rename, copy, mkdir, delete
        self.call(ctx, "mkdir", path="lib")
        self.assertTrue((self.ws_root / "lib").is_dir())
        self.call(ctx, "copy_path", src="src/app.py", dst="lib/app_copy.py")
        self.assertTrue((self.ws_root / "lib/app_copy.py").is_file())
        self.call(ctx, "rename_path", src="lib/app_copy.py", dst="lib/app2.py")
        self.assertFalse((self.ws_root / "lib/app_copy.py").exists())
        self.assertTrue((self.ws_root / "lib/app2.py").is_file())
        self.call(ctx, "delete_file", path="lib/app2.py")
        self.assertFalse((self.ws_root / "lib/app2.py").exists())
        self.assertIn("src/app.py", ctx.created)
        self.assertIn("src/app.py", ctx.edited)
        self.assertTrue(any(dst.endswith("app2.py") for _src, dst in ctx.renamed))

    def test_search_and_project_tools(self):
        ctx = self.ctx()
        self.call(ctx, "write_file", path="app.py", content="def main():\n    return helper()\n")
        self.call(ctx, "write_file", path="pkg/helper.py", content="def helper():\n    return 42\n")
        self.call(ctx, "write_file", path="pkg/__init__.py", content="")
        self.assertTrue(self.call(ctx, "glob", pattern="**/*.py"))
        self.assertIn("helper.py", self.call(ctx, "glob", pattern="*.py"))
        hits = self.call(ctx, "grep", pattern=r"def helper", glob="*.py")
        self.assertIn("pkg/helper.py:1", hits)
        self.assertIn("app.py", self.call(ctx, "tree"))
        self.assertIn("app.py", self.call(ctx, "list_dir", path="."))
        info = self.call(ctx, "file_info", path="app.py")
        self.assertIn("python", info)
        self.assertIn("строк: 2", info)
        pmap = self.call(ctx, "project_map")
        self.assertIn("python", pmap)
        self.assertIn("app.py", pmap)
        syms = self.call(ctx, "symbols", name="helper")
        self.assertTrue(any("helper" in line and "pkg/helper.py" in line for line in syms.splitlines()))
        refs = self.call(ctx, "references", name="helper")
        self.assertIn("app.py", refs)

    def test_checkpoints_rollback_and_backup(self):
        ctx = self.ctx()
        self.call(ctx, "write_file", path="a.txt", content="one\n")
        self.call(ctx, "write_file", path="b.txt", content="two\n")
        created = self.call(ctx, "checkpoint", label="before")
        cid = created.split()[-2].rstrip(".")
        self.assertIn(cid, self.call(ctx, "list_checkpoints"))
        self.call(ctx, "edit_file", path="a.txt", old="one", new="changed")
        self.call(ctx, "write_file", path="c.txt", content="new file\n")
        self.call(ctx, "delete_file", path="b.txt")

        out = self.call(ctx, "rollback", id=cid)
        self.assertIn("восстановлено", out)
        self.assertEqual((self.ws_root / "a.txt").read_text(encoding="utf-8"), "one\n")
        self.assertEqual((self.ws_root / "b.txt").read_text(encoding="utf-8"), "two\n")
        self.assertFalse((self.ws_root / "c.txt").exists())
        # backup of the original exists
        backups = list((self.ws_root / ".nanocode" / "backups").rglob("a.txt"))
        self.assertTrue(backups)

    def test_lazy_auto_checkpoint_rolls_back_task_changes(self):
        ctx = self.ctx()
        (self.ws_root / "keep.txt").write_text("original\n", encoding="utf-8")
        self.call(ctx, "write_file", path="keep.txt", content="broken\n")
        self.call(ctx, "write_file", path="created.txt", content="new\n")
        auto_id = ctx.auto_checkpoint
        self.assertTrue(auto_id)
        tools.rollback_checkpoint(self.ws_root, auto_id)
        self.assertEqual((self.ws_root / "keep.txt").read_text(encoding="utf-8"), "original\n")
        self.assertFalse((self.ws_root / "created.txt").exists())


class TerminalAndTestsTools(BaseTmp):
    def test_run_command_success_failure_and_policy(self):
        ctx = self.ctx()
        out, ok, reason = self.call(ctx, "run_command", command="python3 -c \"print(6*7)\"")
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertIn("42", out)
        self.assertIn("exit_code: 0", out)

        out, ok, reason = self.call(ctx, "run_command", command="python3 -c \"import sys; sys.exit(3)\"")
        self.assertFalse(ok)
        self.assertEqual(reason, "код 3")
        self.assertIn("exit_code: 3", out)

        # dangerous command is refused without approval
        marker = self.ws_root / "should_not_exist.txt"
        out, ok, _ = self.call(ctx, "run_command", command="echo x > should_not_exist.txt && sudo true")
        self.assertFalse(ok)
        self.assertIn("отклонена", out)
        self.assertFalse(marker.exists())

        # approval callback is asked and can allow a harmless sudo-looking command
        asked = []

        def approve(cmd, reason):
            asked.append(reason)
            return True

        ctx2 = self.ctx(approve=approve)
        out, ok, _ = self.call(ctx2, "run_command", command="echo sudo")
        self.assertTrue(ok)
        self.assertIn("sudo", out)
        self.assertTrue(asked and "администратора" in asked[0])

        def deny(cmd, reason):
            return False

        ctx3 = self.ctx(approve=deny)
        out, ok, _ = self.call(ctx3, "run_command", command="echo sudo")
        self.assertFalse(ok)
        self.assertIn("Отклонено пользователем", out)

        # timeout really stops the process
        out, ok, reason = self.call(ctx, "run_command", command="sleep 5", timeout=1)
        self.assertFalse(ok)
        self.assertIn("Таймаут", out)

    def test_background_process_start_list_stop(self):
        ctx = self.ctx()
        out = self.call(ctx, "start_process", command="python3 -c \"import time; print('up', flush=True); time.sleep(30)\"")
        self.assertIn("Процесс запущен", out)
        listing = self.call(ctx, "list_processes")
        self.assertIn("работает", listing)
        entry = ctx.processes[0]
        stopped = self.call(ctx, "stop_process", id=entry["id"])
        self.assertIn("остановлен", stopped)
        time.sleep(0.3)
        self.assertNotIn("работает", self.call(ctx, "list_processes"))

    def test_run_tests_real_project(self):
        ctx = self.ctx()
        (self.ws_root / "mathx.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.ws_root / "tests").mkdir()
        (self.ws_root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.ws_root / "tests" / "test_mathx.py").write_text(
            "import unittest\nfrom mathx import add\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 2), 4)\n",
            encoding="utf-8",
        )
        out, ok, _ = self.call(ctx, "run_tests")
        self.assertTrue(ok, out)
        self.assertIn("100%", out)
        # break the test -> failed and percent 0
        (self.ws_root / "tests" / "test_mathx.py").write_text(
            "import unittest\nfrom mathx import add\n\nclass T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 2), 12345)\n",
            encoding="utf-8",
        )
        out, ok, reason = self.call(ctx, "run_tests")
        self.assertFalse(ok)
        self.assertIn("0%", out)
        # syntax error in source is detected
        (self.ws_root / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
        diags = self.call(ctx, "code_check", path="broken.py")
        self.assertIn("ошибок: 1", diags)

    def test_parse_test_report(self):
        r = tools.parse_test_report("5 passed, 1 failed in 0.5s")
        self.assertEqual((r["passed"], r["failed"], r["percent"]), (5, 1, 83))
        r = tools.parse_test_report("Ran 4 tests in 0.001s\n\nOK")
        self.assertEqual((r["passed"], r["percent"]), (4, 100))
        r = tools.parse_test_report("Ran 4 tests in 0.001s\n\nFAILED (failures=1, errors=2)")
        self.assertEqual((r["passed"], r["failed"], r["errors"], r["percent"]), (1, 1, 2, 25))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitTools(BaseTmp):
    def test_git_flow(self):
        ctx = self.ctx()
        self.call(ctx, "write_file", path="a.txt", content="one\n")
        self.assertIn("инициализирован", self.call(ctx, "git_init"))
        out = self.call(ctx, "git_commit", message="first commit")
        self.assertIn("first commit", out)
        self.assertIn("first commit", self.call(ctx, "git_log"))
        (self.ws_root / "a.txt").write_text("two\n", encoding="utf-8")
        self.assertIn("+1", self.call(ctx, "git_diff"))
        self.call(ctx, "git_commit", message="second commit")
        self.call(ctx, "git_branch", name="feature")
        (self.ws_root / "b.txt").write_text("feature file\n", encoding="utf-8")
        self.call(ctx, "git_commit", message="feature work")
        self.call(ctx, "git_checkout", name="master" if "master" in self.call(ctx, "git_branches") and "main" not in self.call(ctx, "git_branches") else "main")
        self.assertFalse((self.ws_root / "b.txt").exists())
        out, ok, _ = self.call(ctx, "git_merge", name="feature")
        self.assertTrue(ok, out)
        self.assertEqual((self.ws_root / "b.txt").read_text(encoding="utf-8"), "feature file\n")
        compared = self.call(ctx, "git_compare", base="HEAD~1", head="HEAD")
        self.assertIn("b.txt", compared)


class AnalysisTools(BaseTmp):
    def test_static_analysis(self):
        ctx = self.ctx()
        self.call(ctx, "write_file", path="a.py", content="import os\nimport json\nimport b\ndef alpha():\n    return eval('1')\n")
        self.call(ctx, "write_file", path="b.py", content="import a\ndef beta():\n    return a.alpha()\n")
        self.call(ctx, "write_file", path="lonely.py", content="def nobody_uses_me():\n    return 1\n")
        unused = self.call(ctx, "unused_imports", path="a.py")
        self.assertIn("os", unused)
        self.assertIn("json", unused)
        cycles = self.call(ctx, "import_cycles")
        self.assertIn("a", cycles)
        self.assertIn("b", cycles)
        security = self.call(ctx, "security_scan")
        self.assertIn("eval", security)
        # duplicate files by content
        self.call(ctx, "write_file", path="x/copy1.txt", content="same content " * 10)
        self.call(ctx, "write_file", path="x/copy2.txt", content="same content " * 10)
        dups = self.call(ctx, "duplicates")
        self.assertIn("copy1.txt", dups)
        self.assertIn("copy2.txt", dups)
        suspects = self.call(ctx, "unused_files")
        self.assertIn("lonely.py", suspects)

    def test_check_syntax_python_json(self):
        d, checked = codeintel.check_syntax(self.ws_root)
        self.assertEqual(d, [])
        (self.ws_root / "bad.json").write_text('{"a": }', encoding="utf-8")
        diags, checked = codeintel.check_syntax(self.ws_root)
        self.assertTrue(any("JSON" in line for line in diags))
        self.assertGreaterEqual(checked, 1)

    def test_image_info_png(self):
        ctx = self.ctx()
        # minimal PNG header with IHDR dimensions 3x2
        import struct
        import zlib
        raw = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 3, 2) + b"\x08\x02\x00\x00\x00" + b"\x00\x00\x00\x00"
        (self.ws_root / "pic.png").write_bytes(raw)
        out = self.call(ctx, "image_info", path="pic.png")
        self.assertIn("3x2", out)
        self.assertIn("pic.png", self.call(ctx, "list_images"))


class ExtensionTests(BaseTmp):
    def test_memory_remember_and_recall(self):
        ctx = self.ctx()
        out = self.call(ctx, "remember", text="Архитектура: Flask + SQLite")
        self.assertIn("NANOCODE.md", out)
        text = (self.ws_root / "NANOCODE.md").read_text(encoding="utf-8")
        self.assertIn("Flask + SQLite", text)
        self.assertIn("Flask + SQLite", memory.load_memory(self.ws_root))
        found = self.call(ctx, "recall", query="sqlite")
        self.assertIn("Flask + SQLite", found)
        self.assertIn("ничего не найдено", self.call(ctx, "recall", query="несуществующее-слово-zzz"))

    def test_skills_save_use_delete(self):
        ctx = self.ctx()
        self.call(ctx, "save_skill", name="web-check", content="# web-check\n\nВсегда проверяй сайт в браузере.", scope="project")
        self.assertTrue((self.ws_root / ".nanocode" / "skills" / "web-check.md").is_file())
        self.assertIn("web-check", self.call(ctx, "list_skills"))
        loaded = self.call(ctx, "use_skill", name="web-check")
        self.assertIn("проверяй сайт", loaded)
        with self.assertRaises(tools.ToolError):
            self.call(ctx, "use_skill", name="nope")
        self.assertEqual(skills.delete_skill("web-check", self.ws_root), 1)
        self.assertIsNone(skills.get_skill("web-check", self.ws_root))

    def test_hooks_run_with_variables_and_agent_events(self):
        hooks.add_hook("PostToolUse", f"{sys.executable} -c \"import sys; open('hook_out.txt','a').write(sys.argv[1]+'\\n')\" {{file}}")
        results = hooks.run_hooks("PostToolUse", cwd=self.ws_root, variables={"file": "app.py"})
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"], results)
        self.assertIn("app.py", (self.ws_root / "hook_out.txt").read_text(encoding="utf-8"))
        self.assertEqual(hooks.remove_hook("PostToolUse"), 1)
        self.assertEqual(hooks.run_hooks("PostToolUse", cwd=self.ws_root), [])

    def test_plugin_registers_real_tool(self):
        plugin_dir = self.config_tmp / "nanocode" / "plugins"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "hello.py").write_text(
            "def register(registry):\n"
            "    registry.add('hello', lambda ctx, args: 'Привет, ' + str(args.get('name', 'мир')),\n"
            "                 label='Говорю привет {name}', description='тестовый плагин')\n",
            encoding="utf-8",
        )
        reg = tools.build_registry(include_subagents=False, include_plugins=True)
        spec = reg.get("hello")
        self.assertIsNotNone(spec)
        ctx = self.ctx()
        self.assertEqual(spec.func(ctx, {"name": "NanoCode"}), "Привет, NanoCode")
        self.assertIn("Говорю привет NanoCode", tools.format_label(spec, {"name": "NanoCode"}))

    def test_mcp_stdio_server_real(self):
        server_py = self.tmp / "fake_mcp.py"
        server_py.write_text(
            "import sys, json\n"
            "TOOLS = [{'name': 'echo', 'description': 'echo text', 'inputSchema': {'type': 'object'}}]\n"
            "for line in sys.stdin:\n"
            "    line = line.strip()\n"
            "    if not line:\n"
            "        continue\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id'); method = msg.get('method')\n"
            "    if mid is None:\n"
            "        continue\n"
            "    if method == 'initialize':\n"
            "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': 'fake', 'version': '1'}}\n"
            "    elif method == 'tools/list':\n"
            "        res = {'tools': TOOLS}\n"
            "    elif method == 'tools/call':\n"
            "        text = str((msg.get('params') or {}).get('arguments', {}).get('text', ''))\n"
            "        res = {'content': [{'type': 'text', 'text': 'echo: ' + text}]}\n"
            "    else:\n"
            "        res = {}\n"
            "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
            "    sys.stdout.flush()\n",
            encoding="utf-8",
        )
        mcp.add_server("fake", sys.executable, [str(server_py)])
        self.assertEqual(len(mcp.list_servers()), 1)
        ctx = self.ctx()
        catalog = ctx.mcp_catalog()
        self.assertIn("fake/echo", catalog)
        self.assertIn("fake", self.call(ctx, "mcp_list"))
        out = self.call(ctx, "mcp_call", server="fake", tool="echo", arguments={"text": "привет"})
        self.assertEqual(out, "echo: привет")
        ctx.close()
        self.assertTrue(mcp.remove_server("fake"))
        self.assertEqual(mcp.list_servers(), [])


class ParsingTests(unittest.TestCase):
    def test_parse_tool_calls_formats(self):
        text = (
            "Сейчас прочитаю.\n"
            '@@TOOL {"name": "read_file", "args": {"path": "app.py"}}\n'
            "@@TOOL: {\"tool\": \"grep\", \"arguments\": {\"pattern\": \"def\"}}\n"
            "```tool\n{\"name\": \"glob\", \"args\": {\"pattern\": \"*.py\"}}\n```\n"
            "=== FILE: hello.py ===\nprint('x')\n=== END FILE ===\n"
            "=== READ: app.py ===\n"
            "=== DELETE: old.txt ===\n"
        )
        calls = parse_tool_calls(text)
        names = [c["name"] for c in calls]
        self.assertEqual(names, ["read_file", "grep", "glob", "write_file", "read_file", "delete_file"])
        self.assertEqual(calls[0]["args"]["path"], "app.py")
        self.assertEqual(calls[2]["args"]["pattern"], "*.py")
        self.assertIn("print('x')", calls[3]["args"]["content"])
        # broken json becomes a parse error call, never a crash
        bad = parse_tool_calls("@@TOOL {not json at all}")
        self.assertEqual(bad[0]["name"], "__parse_error__")

    def test_stream_filter_hides_tool_lines(self):
        filt = AgentStreamFilter()
        out = ""
        chunks = [
            "Думаю.\n@@TOOL {\"name\": \"x\", \"args\": {}}\n",
            "Ещё текст.\n=== FILE: a.txt ===\nsecret body\n=== END FILE ===\n",
            "```tool\n{\"name\": \"y\"}\n```\n",
            "Финал.",
        ]
        for chunk in chunks:
            out += filt.feed(chunk)
        out += filt.flush()
        self.assertIn("Думаю.", out)
        self.assertIn("Ещё текст.", out)
        self.assertIn("Финал.", out)
        self.assertNotIn("@@TOOL", out)
        self.assertNotIn("secret body", out)
        self.assertNotIn("{\"name\": \"y\"}", out)
        self.assertEqual(strip_tool_lines('Ответ\n@@TOOL {"name":"a"}'), "Ответ")


class AgentLoopTests(BaseTmp):
    def make_runner(self, chat_fn, **kw):
        return AgentRunner(self.cfg, None, self.ws, chat_fn=chat_fn, **kw)

    def test_agent_writes_file_runs_command_and_reports(self):
        seen_messages = []

        def fake_chat(messages):
            seen_messages.append([dict(m) for m in messages])
            if len(seen_messages) == 1:
                return (
                    "Создам файл и проверю его запуском.\n"
                    '@@TOOL {"name": "write_file", "args": {"path": "hello.py", "content": "print(\\"привет из файла\\")\\n"}}\n'
                    '@@TOOL {"name": "run_command", "args": {"command": "python3 hello.py"}}\n'
                )
            return "Готово: файл hello.py создан, запущен и вывел «привет из файла»."

        events = []
        runner = self.make_runner(fake_chat, emit=events.append, max_steps=5)
        result = runner.run("создай hello.py и запусти")
        self.assertTrue(result["ok"])
        self.assertEqual(result["steps"], 2)
        self.assertEqual((self.ws_root / "hello.py").read_text(encoding="utf-8"), 'print("привет из файла")\n')
        self.assertIn("Готово", result["text"])
        # second model call saw the real command output in tool results
        self.assertIn("привет из файла", seen_messages[1][-1]["content"])
        labels = [e[4] for e in events if e[0] == "op"]
        self.assertTrue(any("В размышлениях" in label for label in labels))
        self.assertTrue(any("Создаю файл hello.py" in label for label in labels))
        self.assertTrue(any("Выполняю команду" in label for label in labels))
        done = [e for e in events if e[0] == "op_done"]
        self.assertTrue(any(e[2] is True and "Размышления завершены" in e[3] for e in done))
        self.assertTrue(any(e[0] == "file" and e[1] == "hello.py" for e in events))
        self.assertTrue(any(e[0] == "file_done" and e[1] == "hello.py" and not e[2] for e in events))
        # history is saved for recall
        hist = memory.read_history(self.ws_root)
        self.assertEqual(len(hist), 1)
        self.assertIn("hello.py", hist[0]["files"])
        # auto checkpoint allows rollback of the whole task
        tools.rollback_checkpoint(self.ws_root, runner.ctx.auto_checkpoint)
        self.assertFalse((self.ws_root / "hello.py").exists())

    def test_agent_legacy_file_blocks_still_work(self):
        def fake_chat(messages):
            if len(messages) == 2:
                return "=== FILE: legacy.txt ===\nиз блока\n=== END FILE ===\n"
            return "Файл создан."

        runner = self.make_runner(fake_chat)
        result = runner.run("создай файл")
        self.assertTrue(result["ok"])
        self.assertEqual((self.ws_root / "legacy.txt").read_text(encoding="utf-8"), "из блока\n")

    def test_agent_subagent_has_own_context_and_real_tools(self):
        log = []
        main_second_round = []

        def fake_chat(messages):
            system = messages[0]["content"]
            if "Твоя роль:" in system:  # subagent
                log.append("sub")
                users = [m for m in messages if m.get("role") == "user"]
                if len(users) == 1:
                    return '@@TOOL {"name": "write_file", "args": {"path": "sub_result.txt", "content": "analyst done\\n"}}'
                return "Отчёт субагента: файл sub_result.txt создан."
            if len(messages) == 2:  # main, first round
                return '@@TOOL {"name": "subagent", "args": {"role": "analyst", "task": "создай sub_result.txt"}}'
            main_second_round.append(messages[-1]["content"])
            return "Главный агент: субагент выполнил задачу."

        events = []
        runner = self.make_runner(fake_chat, emit=events.append, max_steps=10)
        result = runner.run("делегируй задачу аналитику")
        self.assertTrue(result["ok"])
        self.assertTrue((self.ws_root / "sub_result.txt").is_file())
        # the subagent has its own context and its report reaches the main agent
        self.assertTrue(main_second_round and "Отчёт субагента" in main_second_round[0])
        self.assertIn("субагент", result["text"])
        self.assertGreaterEqual(log.count("sub"), 2)
        # the subagent's thinking steps are visible in the main Thinking tree
        labels = [e[4] for e in events if e[0] == "op"]
        self.assertTrue(any("Запускаю субагента Analyst" in label for label in labels))
        self.assertTrue(any("Создаю файл sub_result.txt" in label for label in labels))

    def test_agent_dangerous_command_denied_by_policy(self):
        def fake_chat(messages):
            if len(messages) == 2:
                return '@@TOOL {"name": "run_command", "args": {"command": "rm -rf /tmp/nanocode-should-not-run && echo sudo"}}'
            self.assertIn("отклонена", messages[-1]["content"])
            return "Команда отклонена политикой, выбрал безопасный путь."

        events = []
        runner = self.make_runner(fake_chat, emit=events.append, max_steps=4)
        result = runner.run("удали временную папку")
        self.assertTrue(result["ok"])
        fail_ops = [e for e in events if e[0] == "op_done" and e[2] is False]
        self.assertTrue(any("отклонено" in (e[4] or "") for e in fail_ops))
        self.assertIn("отклонена", result["text"])

    def test_agent_unknown_tool_and_step_limit(self):
        def fake_chat(messages):
            return '@@TOOL {"name": "no_such_tool", "args": {}}'

        events = []
        runner = self.make_runner(fake_chat, emit=events.append, max_steps=2)
        result = runner.run("сделай что-нибудь")
        self.assertFalse(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertIn("лимит шагов", result["stop_reason"])
        self.assertTrue(any(e[0] == "op" and "Неизвестный инструмент" in e[4] for e in events))

    def test_agent_hooks_fire_on_tool_use(self):
        hooks.add_hook("PreToolUse", f"{sys.executable} -c \"import sys; open('pre.log','a').write(sys.argv[1]+'\\n')\" {{tool}}")
        hooks.add_hook("PostToolUse", f"{sys.executable} -c \"import sys; open('post.log','a').write(sys.argv[1]+'\\n')\" {{tool}}")

        def fake_chat(messages):
            if len(messages) == 2:
                return '@@TOOL {"name": "write_file", "args": {"path": "h.txt", "content": "x"}}'
            return "Готово."

        runner = self.make_runner(fake_chat)
        runner.run("создай h.txt")
        self.assertIn("write_file", (self.ws_root / "pre.log").read_text(encoding="utf-8"))
        self.assertIn("write_file", (self.ws_root / "post.log").read_text(encoding="utf-8"))

    def test_agent_ai_error_propagates_after_closing_op(self):
        from nanocode.ai import AIError

        def fake_chat(messages):
            raise AIError("нет связи")

        events = []
        runner = self.make_runner(fake_chat, emit=events.append)
        with self.assertRaises(AIError):
            runner.run("привет")
        self.assertTrue(events and events[-1][0] == "op_done" and events[-1][2] is False)


class _FakeModelHandler(http.server.BaseHTTPRequestHandler):
    calls: list = []
    replies: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        index = min(len(type(self).calls) - 1, len(type(self).replies) - 1)
        content = type(self).replies[index]
        payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # noqa: D401
        pass


class RealHttpAgentAndCliTests(BaseTmp):
    def setUp(self) -> None:
        super().setUp()
        _FakeModelHandler.calls = []
        _FakeModelHandler.replies = [
            'Сейчас создам файл и проверю.\n@@TOOL {"name": "write_file", "args": {"path": "srv.txt", "content": "from server\\n"}}\n'
            '@@TOOL {"name": "run_command", "args": {"command": "cat srv.txt"}}\n',
            "Готово: файл srv.txt создан и проверен.",
        ]
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeModelHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cfg = Config(selected_model="ollama:test-model", ollama_base=f"http://127.0.0.1:{self.port}", request_timeout=5)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def test_agent_over_real_stream_chat(self):
        events = []
        runner = AgentRunner(self.cfg, None, self.ws, emit=events.append, max_steps=5)
        result = runner.run("создай srv.txt и проверь")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"], 2)
        self.assertEqual((self.ws_root / "srv.txt").read_text(encoding="utf-8"), "from server\n")
        self.assertIn("Готово", result["text"])
        # the real HTTP body of the second call contains the command output
        self.assertEqual(len(_FakeModelHandler.calls), 2)
        second = _FakeModelHandler.calls[1]["messages"][-1]["content"]
        self.assertIn("from server", second)
        self.assertTrue(any(e[0] == "delta" and "Готово" in e[1] for e in events))

    def test_cli_task_headless(self):
        from nanocode import cli
        conf_dir = self.config_tmp / "nanocode"
        conf_dir.mkdir(parents=True, exist_ok=True)
        (conf_dir / "config.json").write_text(json.dumps({
            "selected_model": "ollama:test-model",
            "ollama_base": f"http://127.0.0.1:{self.port}",
            "request_timeout": 5,
        }), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["task", "создай srv.txt и проверь", "-d", str(self.ws_root), "--max-steps", "5"])
        out = buf.getvalue()
        self.assertEqual(code, 0, out)
        self.assertTrue((self.ws_root / "srv.txt").is_file())
        self.assertIn("В размышлениях", out)
        self.assertIn("Создаю файл srv.txt", out)
        self.assertIn("Готово", out)
        self.assertIn("Шагов: 2", out)


class TuiAgentEventsTests(unittest.TestCase):
    def test_answer_worker_maps_agent_events_to_thinking_ops(self):
        from nanocode import tui
        from nanocode.agent import AgentRunner as RealRunner

        class FakeRunner:
            def __init__(self, cfg, pool, workspace, **kw):
                self.emit = kw["emit"]

            def run(self, question):
                self.emit(("op", "a1", "think", "◈", "В размышлениях"))
                self.emit(("op_done", "a1", True, "Размышления завершены", ""))
                self.emit(("op", "a2", "github", "⇧", "Создаю репозиторий demo"))
                self.emit(("op_done", "a2", False, "Создаю репозиторий demo", "нет токена"))
                self.emit(("file", "new.txt", "created"))
                self.emit(("file_done", "new.txt", ""))
                self.emit(("delta", "Готово."))
                return {"text": "Готово.", "stopped": False, "ok": True}

        with tempfile.TemporaryDirectory() as tmp:
            app = tui.NanoTUI.__new__(tui.NanoTUI)
            app.workspace = Workspace(tmp)
            app.cfg = Config(selected_model="pollinations:openai-fast")
            app.chats = [{"id": "1", "title": "T", "messages": [{"role": "user", "content": "сделай"}], "updated": 0.0}]
            app.current_id = "1"
            app.mode = "Чат"
            app.q = queue.Queue()
            app.cancel = threading.Event()
            app.ops = []
            app.current_op = None
            app.pool = None
            app.log_collapsed = True
            app.ai_mode = "faster"
            app.busy_start = time.perf_counter()
            app.busy = True
            app._last_files = None
            app._turn_files = False
            app._last_elapsed = None
            app._mode_switch = None
            app.dirty_chat = False
            app._frame = 0
            op = app._op("Анализ запроса")
            assistant = {"role": "assistant", "content": ""}
            with mock.patch.object(RealRunner, "__init__", FakeRunner.__init__), \
                    mock.patch.object(RealRunner, "run", FakeRunner.run):
                app._answer_worker("сделай", False, op, assistant)
            events = []
            while not app.q.empty():
                events.append(app.q.get_nowait())
            kinds = [e[0] for e in events]
            self.assertIn("delta", kinds)
            self.assertIn("file_new", kinds)
            self.assertIn("file_created", kinds)
            self.assertIn("done", kinds)
            self.assertEqual(app.ops[0]["status"], "✓")
            self.assertEqual(app.ops[1]["status"], "✓")
            self.assertEqual(app.ops[1]["icon"], "◈")
            self.assertEqual(app.ops[2]["status"], "✕")
            self.assertIn("Создаю репозиторий demo — нет токена", app.ops[2]["text"])
            self.assertEqual(app._busy_ops(), 0)
            thinking = app._thinking_lines()
            self.assertTrue(any("Создаю репозиторий demo" in line for line, _ in thinking))
            # file card finalization (called by _drain on the done event)
            card = {"role": "files", "title": "Creating files", "files": [{"path": "new.txt", "done": False, "error": "", "action": "created"}], "done": False, "errors": []}
            app._last_files = card
            app._finalize_files_card()
            self.assertTrue(card["done"])
            self.assertTrue(card["files"][0]["done"])
            self.assertEqual(card["title"], "Files created")


class BrowserPlaywrightTests(BaseTmp):
    def test_ensure_playwright_installs_when_missing(self):
        from nanocode import browser as browser_mod
        events = []
        state = {"installed": False}
        cmds = []

        def fake_run(cmd, timeout):
            cmds.append(cmd)
            if "pip" in cmd and "playwright" in cmd:
                state["installed"] = True
            return True, "ok"

        with mock.patch.object(browser_mod, "playwright_installed", side_effect=lambda: state["installed"]), \
                mock.patch.object(browser_mod, "_run", side_effect=fake_run):
            ok, detail = browser_mod.ensure_playwright(emit=events.append)
        self.assertTrue(ok)
        self.assertEqual(detail, "ok")
        self.assertEqual(cmds[0][1:4], ["-m", "pip", "install"])
        self.assertIn("--target", cmds[0])
        self.assertIn("playwright", cmds[0])
        self.assertTrue(any(e[0] == "status" and "устанавливаю" in e[1] for e in events))

    def test_ensure_chromium_downloads_browser(self):
        from nanocode import browser as browser_mod
        events = []
        cmds = []

        def fake_run(cmd, timeout):
            cmds.append(cmd)
            return True, "downloaded"

        with mock.patch.object(browser_mod, "_run", side_effect=fake_run):
            ok, _detail = browser_mod.ensure_chromium(emit=events.append)
        self.assertTrue(ok)
        self.assertEqual(cmds[0][1:], ["-m", "playwright", "install", "chromium"])
        self.assertTrue(any(e[0] == "status" and "Chromium" in e[1] for e in events))

    def test_browser_page_installs_chromium_and_retries_after_launch_error(self):
        from nanocode import tools as tools_mod

        class FakePage:
            pass

        class FakeBrowser:
            def new_page(self, viewport=None):
                return FakePage()

        attempts = {"n": 0}

        class Chromium:
            def launch(self, headless=True):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("Executable doesn't exist")
                return FakeBrowser()

        class PW:
            def __init__(self):
                self.chromium = Chromium()
                self.stopped = False

            def stop(self):
                self.stopped = True

        class Sync:
            def start(self):
                return PW()

        pw_pkg = types.ModuleType("playwright")
        fake_mod = types.ModuleType("playwright.sync_api")
        fake_mod.sync_playwright = lambda: Sync()
        pw_pkg.sync_api = fake_mod
        pw_pkg.__path__ = []
        ctx = self.ctx()
        with mock.patch.dict(sys.modules, {"playwright": pw_pkg, "playwright.sync_api": fake_mod}), \
                mock.patch.object(tools_mod, "ensure_playwright", return_value=(True, "")), \
                mock.patch.object(tools_mod, "ensure_chromium", return_value=(True, "chromium installed")) as ensure:
            page = tools_mod._browser_page(ctx)
            self.assertIsInstance(page, FakePage)
            ensure.assert_called_once()
        ctx.close()

    def test_browser_check_reports_status_errors_and_broken_images(self):
        from nanocode import tools as tools_mod

        class Response:
            status = 200

        class FakeCheck:
            url = "http://127.0.0.1:3000/"

            def __init__(self):
                self.handlers = {}
                self.closed = False

            def on(self, event, fn):
                self.handlers[event] = fn

            def goto(self, url, timeout=None, wait_until=None):
                self.handlers["console"](types.SimpleNamespace(type="error", text="ReferenceError: x is not defined"))
                self.handlers["requestfailed"](types.SimpleNamespace(
                    method="GET", url="http://127.0.0.1:3000/missing.js", failure="net::ERR_ABORTED"
                ))
                return Response()

            def wait_for_load_state(self, state, timeout=None):
                pass

            def title(self):
                return "Demo"

            def inner_text(self, selector):
                return "Hello page"

            def evaluate(self, script):
                if "document.images" in script:
                    return ["http://127.0.0.1:3000/broken.png"]
                return {"links": 2, "buttons": 1, "inputs": 3}

            def close(self):
                self.closed = True

        class FakeBrowser:
            def __init__(self):
                self.page = FakeCheck()

            def new_page(self, viewport=None):
                return self.page

        ctx = self.ctx()
        browser = FakeBrowser()
        ctx._browser = (types.SimpleNamespace(stop=lambda: None), browser, FakeCheck())
        with mock.patch.object(tools_mod, "_browser_page", return_value=ctx._browser[2]):
            out, ok, reason = tools_mod.t_browser_check(ctx, {"url": "http://127.0.0.1:3000/"})
        self.assertTrue(ok, reason)
        self.assertIn("HTTP-статус: 200", out)
        self.assertIn("Заголовок: Demo", out)
        self.assertIn("Ошибки консоли (1)", out)
        self.assertIn("Неудачные запросы (1)", out)
        self.assertIn("Битые картинки (1)", out)
        self.assertTrue(browser.page.closed)
        self.assertIsNotNone(self.reg.get("browser_check"))


if __name__ == "__main__":
    unittest.main()
