"""Autonomous NanoCode agent: plan, call tools, check, fix, repeat.

The AI talks to tools with plain text lines that any model can produce:

    @@TOOL {"name": "read_file", "args": {"path": "app.py"}}

Legacy ``=== FILE: path ===`` blocks, ``=== READ: path ===`` and
``=== DELETE: path ===`` are also accepted. Tool calls are executed for real
through ``nanocode.tools``; results go back to the model and the loop
continues until the model gives a final answer without tool calls, or the
step/time limit is reached. Every step is reported to the UI (Thinking tree).
"""

from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable

from . import __version__
from .ai import AIError, AIPool, route_from_spec, stream_chat
from .builder import parse_blocks
from .config import Config
from .files import Workspace
from .hooks import run_hooks
from .memory import append_history, load_memory
from .modes import mode_params, mode_prompt
from .skills import skills_text
from .tools import (
    ToolContext,
    ToolError,
    ToolRegistry,
    build_registry,
    format_label,
)
from .utils import short

TOOL_PREFIX = "@@TOOL"
RESULT_PREFIX = "@@RESULT"
END_MARK = "@@END"

_LEGACY_RE = re.compile(
    r"^===\s*(FILE|FILE64|FILEBASE64|DELETE|READ|END FILE)\s*(?::\s*(.*?))?\s*===\s*$"
)

SUBAGENT_ROLES: dict[str, str] = {
    "developer": "Ты субагент-разработчик: пишешь и правишь код, используешь инструменты.",
    "analyst": "Ты субагент-аналитик: изучаешь проект, архитектуру, зависимости и объясняешь, как всё устроено.",
    "tester": "Ты субагент-тестировщик: запускаешь тесты, пишешь новые тесты, проверяешь результат и сообщаешь процент успешных.",
    "debugger": "Ты субагент по поиску ошибок: находишь причину падений, читаешь логи и трассировки, исправляешь и перепроверяешь.",
    "reviewer": "Ты субагент-ревьюер: проверяешь качество и правильность кода других агентов, ищешь ошибки и риски.",
    "security": "Ты субагент по безопасности: ищешь уязвимости (eval, секреты, инъекции, XSS) и предлагаешь исправления.",
    "architect": "Ты субагент-архитектор: проектируешь структуру приложения, модули и интерфейсы, проверяешь циклические зависимости.",
    "documenter": "Ты субагент-документатор: пишешь README, документацию и комментарии по реальному коду проекта.",
    "researcher": "Ты субагент-исследователь: ищешь информацию в интернете и в проекте, читаешь документацию и возвращаешь факты с источниками.",
}

AGENT_RULES = """
Ты — NanoCode, автономный ИИ-разработчик в терминале Linux (версия {version}).
Ты работаешь сам, без постоянного участия пользователя.

Как работать:
1. Сначала изучи проект: project_map, tree, glob, grep, read_file. Пойми архитектуру и найди нужные файлы.
2. Составь план (update_plan) и выполняй подзадачи по очереди.
3. Действуй реально: файлы, команды, зависимости, серверы.
4. После изменений проверяй результат: code_check, run_tests, run_command, start_process, browser_*.
5. Упал тест или команда — прочитай ошибку, исправь причину, проверь снова.
6. Не останавливайся на макете: реализуй все части задачи и проверь систему.
7. Решение не работает — измени план.
8. В конце краткий отчёт на языке пользователя: что сделано, что проверено, что не удалось.

Как вызывать инструменты:
- Отдельной строкой: @@TOOL {{"name": "имя", "args": {{...}}}} (несколько — несколько строк).
- Результат придёт сообщением "@@RESULT ...". Старый формат тоже работает: === FILE: путь === ... === END FILE ===, === READ: путь ===, === DELETE: путь ===.
- Не выдумывай результаты: всё сделанное должно быть сделано инструментом. Ошибку инструмента прочитай и исправь вызов.
- Опасные команды (rm -rf /, sudo, shutdown, ...) требуют подтверждения. Отклонено — выбери безопасный путь.
- Файлы меняй только внутри папки проекта: write_file (переписать), edit_file (точная замена old → new).
"""


class AgentStreamFilter:
    """Hide tool-call lines and file block bodies from the visible answer."""

    def __init__(self) -> None:
        self._buffer = ""
        self._in_file = False
        self._in_fence = False

    def _line(self, line: str) -> str | None:
        stripped = line.strip()
        match = _LEGACY_RE.match(stripped)
        if match:
            kind = match.group(1)
            if kind in ("FILE", "FILE64", "FILEBASE64"):
                self._in_file = True
            elif kind == "END FILE":
                self._in_file = False
            return None
        if self._in_file:
            return None
        if stripped.startswith("```tool"):
            self._in_fence = True
            return None
        if self._in_fence:
            if stripped.startswith("```"):
                self._in_fence = False
            return None
        if stripped.startswith(TOOL_PREFIX) or stripped.startswith(RESULT_PREFIX) or stripped == END_MARK:
            return None
        return line + "\n"

    def feed(self, chunk: str) -> str:
        self._buffer += chunk or ""
        out: list[str] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            shown = self._line(line)
            if shown is not None:
                out.append(shown)
        return "".join(out)

    def flush(self) -> str:
        tail, self._buffer = self._buffer, ""
        if not tail:
            return ""
        shown = self._line(tail)
        return shown or ""


def strip_tool_lines(text: str) -> str:
    """Remove tool-call lines from a finished answer."""
    filt = AgentStreamFilter()
    out = filt.feed(text or "") + filt.flush()
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _call_from_json(data: Any) -> dict | None:
    if isinstance(data, dict):
        name = data.get("name") or data.get("tool")
        args = data.get("args")
        if args is None:
            args = data.get("arguments")
        if args is None:
            args = data.get("input")
        if not name:
            return None
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"raw": args}
        if not isinstance(args, dict):
            args = {}
        return {"name": str(name).strip(), "args": args}
    return None


def _parse_tool_line(rest: str) -> dict | None:
    rest = rest.strip().lstrip(":").strip()
    if not rest:
        return None
    candidates = [rest]
    start = rest.find("{")
    end = rest.rfind("}")
    if start != -1 and end > start:
        candidates.append(rest[start:end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        call = _call_from_json(data)
        if call is not None:
            return call
    match = re.search(r'"name"\s*:\s*"([A-Za-z0-9_.-]+)"', rest)
    if match:
        return {"name": match.group(1), "args": {}, "__raw": rest[:200]}
    return {"name": "__parse_error__", "args": {"raw": rest[:300]}}


def parse_tool_calls(text: str) -> list[dict]:
    """Extract tool calls from one model answer (including legacy FILE blocks)."""
    calls: list[dict] = []
    if not text:
        return calls
    lines = text.splitlines()
    total = len(lines)
    i = 0
    while i < total:
        stripped = lines[i].strip()
        if stripped.startswith(TOOL_PREFIX):
            call = _parse_tool_line(stripped[len(TOOL_PREFIX):])
            if call is not None:
                calls.append(call)
            i += 1
            continue
        if stripped.startswith("```tool"):
            i += 1
            body: list[str] = []
            while i < total and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            i += 1
            raw = "\n".join(body).strip()
            if raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                if isinstance(data, dict) and ("name" in data or "tool" in data):
                    call = _call_from_json(data)
                    if call:
                        calls.append(call)
                elif isinstance(data, list):
                    for item in data:
                        call = _call_from_json(item)
                        if call:
                            calls.append(call)
                else:
                    for line in raw.splitlines():
                        line = line.strip()
                        if line.startswith("{"):
                            try:
                                call = _call_from_json(json.loads(line))
                            except ValueError:
                                call = None
                            if call:
                                calls.append(call)
            continue
        match = _LEGACY_RE.match(stripped)
        if match:
            kind = match.group(1)
            path = (match.group(2) or "").strip().strip("`").strip().replace("\\", "/")
            if kind in ("FILE", "FILE64", "FILEBASE64"):
                body: list[str] = []
                i += 1
                while i < total and not _LEGACY_RE.match(lines[i].strip()):
                    body.append(lines[i])
                    i += 1
                if kind == "FILE":
                    content = "\n".join(body)
                    while content.startswith("\n"):
                        content = content[1:]
                    content = content.rstrip("\n") + "\n" if content.strip() else ""
                    if path:
                        calls.append({"name": "write_file", "args": {"path": path, "content": content}})
                else:
                    data = "".join(part.strip() for part in body if part.strip())
                    if path:
                        calls.append({"name": "write_file_base64", "args": {"path": path, "data": data}})
                continue
            if kind == "DELETE" and path:
                calls.append({"name": "delete_file", "args": {"path": path}})
            elif kind == "READ" and path:
                calls.append({"name": "read_file", "args": {"path": path}})
            i += 1
            continue
        i += 1
    return calls


def build_agent_prompt(
    cfg: Config,
    workspace: Workspace,
    registry: ToolRegistry,
    *,
    ai_mode: str = "faster",
    extra: str = "",
    web_context: str = "",
    role_text: str = "",
    depth: int = 0,
) -> str:
    """System prompt: rules, compact tool catalog, memory, skills, MCP, project tree."""
    root = workspace.root
    parts: list[str] = [AGENT_RULES.format(version=__version__)]
    if role_text:
        parts.append("Твоя роль:\n" + role_text)
    if depth > 0:
        parts.append(
            "Ты работаешь как субагент: у тебя свой контекст и своя задача. "
            "Верни краткий фактический отчёт о сделанном и проверенном; не задавай вопросов пользователю."
        )
    parts.append("Папка проекта: " + str(root))
    mode_line = mode_prompt(ai_mode)
    if mode_line:
        parts.append(mode_line)
    parts.append("Доступные инструменты (вызов: @@TOOL {\"name\":\"имя\",\"args\":{...}}):\n" + registry.catalog())
    memory = ""
    try:
        memory = load_memory(root)
    except Exception:
        memory = ""
    if memory:
        parts.append("Память проекта (NANOCODE.md):\n" + _cut(memory, 1300))
    try:
        skills = skills_text(root)
    except Exception:
        skills = ""
    if skills:
        parts.append(skills)
    try:
        ctx_mcp = getattr(registry, "_mcp_catalog", "")
    except Exception:
        ctx_mcp = ""
    if ctx_mcp:
        parts.append("MCP-инструменты (вызывай через mcp_call):\n" + ctx_mcp)
    try:
        names = workspace.list_tree(max_depth=4, max_entries=150)
    except Exception:
        names = []
    tree = ", ".join(names) if names else "(папка пока пустая)"
    parts.append("Файлы проекта (до 150):\n" + _cut(tree, 1100))
    if web_context:
        parts.append(web_context)
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (сокращено)"


def _short_result(text: str, limit: int = 9000) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.8)
    tail = limit - head - 40
    return text[:head] + "\n… (результат сокращён) …\n" + text[-tail:]


class AgentRunner:
    """One autonomous agent run with real tools and live events."""

    def __init__(
        self,
        cfg: Config,
        pool: AIPool | None,
        workspace: Workspace,
        *,
        ai_mode: str = "faster",
        history: list[dict] | None = None,
        cancel: threading.Event | None = None,
        emit: Callable | None = None,
        approve: Callable | None = None,
        allow_dangerous: bool = False,
        max_steps: int = 30,
        max_seconds: int = 900,
        chat_fn: Callable | None = None,
        web_context: str = "",
        depth: int = 0,
        extra_system: str = "",
        registry: ToolRegistry | None = None,
    ) -> None:
        self.cfg = cfg
        self.pool = pool
        self.workspace = workspace
        self.ai_mode = ai_mode or "faster"
        self.history = list(history or [])
        self.cancel = cancel
        self._emit_fn = emit or (lambda ev: None)
        self.approve = approve
        self.allow_dangerous = allow_dangerous
        self.max_steps = max(1, int(max_steps))
        self.max_seconds = max(10, int(max_seconds))
        self.depth = depth
        self._chat_fn = chat_fn
        self._web_context = web_context
        self._extra_system = extra_system
        self.registry = registry or build_registry(include_subagents=(depth == 0 and registry is None))
        self._sub_registry: ToolRegistry | None = None
        self._rid = 0
        self._stopped = False
        self._all_visible = ""
        self._active_resp = None
        self.ctx = ToolContext(
            workspace, cfg, emit=self._emit, approve=approve, cancel=cancel,
            allow_dangerous=allow_dangerous, pool=pool, depth=depth,
            run_subagent=(self._run_subagent if depth == 0 else None),
        )

        try:
            self.registry.load_plugins(str(self.workspace.root))
        except Exception:
            pass

    # --------------------------------------------------------------- events
    def _emit(self, event: tuple) -> None:
        try:
            self._emit_fn(event)
        except Exception:
            pass

    def _op(self, kind: str, icon: str, text: str) -> str:
        self._rid += 1
        rid = f"{id(self):x}-{self.depth}-{self._rid}"
        self._emit(("op", rid, kind, icon, text))
        return rid

    def _op_done(self, rid: str, ok: bool, text: str = "", reason: str = "") -> None:
        self._emit(("op_done", rid, ok, text, reason))

    def _run_hook(self, event: str, variables: dict) -> str:
        try:
            results = run_hooks(event, cwd=str(self.ctx.root), variables=variables)
        except Exception:
            return ""
        if not results:
            return ""
        op = self._op("hook", "⟳", f"Запускаю хук {event}")
        failures = [r for r in results if not r["ok"]]
        self._op_done(op, not failures, f"Хук {event}", short(failures[0]["output"], 70) if failures else "")
        notes = []
        for item in results:
            if item["ok"]:
                notes.append(f"хук [{event}] выполнен: {item['command'][:70]}")
            else:
                notes.append(f"хук [{event}] ошибка: {item['command'][:70]} — {short(item['output'], 160)}")
        return "\n".join(notes)

    # ---------------------------------------------------------------- model
    def _resolve_route(self):
        if self.cfg.selected_model:
            return route_from_spec(self.cfg, self.cfg.selected_model)
        if self.pool is not None:
            return self.pool.workers[0].route
        return None

    def _on_response(self, resp) -> None:
        self._active_resp = resp

    def _chat(self, messages: list[dict], on_visible: Callable[[str], None]) -> str:
        if self._chat_fn is not None:
            raw = str(self._chat_fn(list(messages)) or "")
            filt = AgentStreamFilter()
            visible = filt.feed(raw) + filt.flush()
            if visible:
                on_visible(visible)
            return raw
        route = self._resolve_route()
        if route is None:
            raise AIError("Модель не выбрана и пул моделей недоступен.")
        temperature, max_tokens = mode_params(self.ai_mode)
        max_tokens = max(2400, int(max_tokens))
        filt = AgentStreamFilter()

        def on_delta(chunk: str) -> None:
            visible = filt.feed(chunk)
            if visible:
                on_visible(visible)

        text, stopped = stream_chat(
            self.cfg, route, messages, on_delta, self.cancel,
            on_response=self._on_response, max_tokens=max_tokens, temperature=temperature,
            on_wait=lambda sec: self._emit(("status", f"Лимит бесплатного ИИ: жду {int(sec)} с…")),
            on_notice=lambda note: self._emit(("status", note)),
        )
        tail = filt.flush()
        if tail:
            on_visible(tail)
        self._stopped = bool(stopped)
        return text

    # -------------------------------------------------------------- execute
    def _execute(self, call: dict) -> str:
        name = str(call.get("name") or "")
        args = call.get("args")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if name == "__parse_error__":
            raw = str((args or {}).get("raw") or "")
            op = self._op("tool", "◆", "Разбираю вызов инструмента")
            self._op_done(op, False, "Разбираю вызов инструмента", "некорректный JSON")
            return (
                "@@RESULT error parse\n"
                "Не удалось разобрать вызов инструмента. Пиши ровно одну строку: "
                "@@TOOL {\"name\": \"имя\", \"args\": {...}} с корректным JSON. "
                f"Получено: {raw[:200]}\n@@END"
            )
        spec = self.registry.get(name)
        if spec is None:
            names = ", ".join(self.registry.names())
            op = self._op("tool", "◆", f"Неизвестный инструмент: {name}")
            self._op_done(op, False, f"Неизвестный инструмент: {name}", "нет такого инструмента")
            return f"@@RESULT error {name}\nНеизвестный инструмент «{name}». Доступные: {names}\n@@END"
        label = format_label(spec, args, self.ctx)
        op = self._op(spec.kind, spec.icon, label)
        hook_notes: list[str] = []
        file_hint = ""
        for key in ("path", "src", "url", "name", "repo", "id"):
            if args.get(key):
                file_hint = str(args.get(key))
                break
        pre = self._run_hook("PreToolUse", {
            "tool": name, "args": json.dumps(args, ensure_ascii=False)[:400],
            "path": file_hint, "file": file_hint, "root": str(self.ctx.root),
        })
        if pre:
            hook_notes.append(pre)
        ok = True
        reason = ""
        out = ""
        try:
            result = spec.func(self.ctx, args)
            if isinstance(result, tuple) and len(result) == 3:
                out, ok, reason = str(result[0]), bool(result[1]), str(result[2] or "")
            elif isinstance(result, tuple) and len(result) == 2:
                out, ok = str(result[0]), bool(result[1])
            else:
                out = "" if result is None else str(result)
        except ToolError as exc:
            ok = False
            reason = short(str(exc), 120)
            out = f"Ошибка: {exc}"
        except Exception as exc:  # noqa: BLE001
            ok = False
            reason = f"внутренняя ошибка: {short(str(exc), 90)}"
            out = f"Ошибка выполнения инструмента: {exc}"
        post = self._run_hook("PostToolUse", {
            "tool": name, "ok": "1" if ok else "0", "result": short(out, 240),
            "path": file_hint, "file": file_hint, "root": str(self.ctx.root),
        })
        if post:
            hook_notes.append(post)
        if spec.category == "files" and ok and file_hint:
            edit_hook = self._run_hook("PostEdit", {
                "tool": name, "file": file_hint, "path": file_hint,
                "ok": "1", "root": str(self.ctx.root),
            })
            if edit_hook:
                hook_notes.append(edit_hook)
        if hook_notes:
            out = out + "\n" + "\n".join(note for note in hook_notes if note)
        self._op_done(op, ok, label, reason)
        header = f"@@RESULT {'ok' if ok else 'error'} {name}"
        return f"{header}\n{_short_result(out)}\n@@END"

    # ------------------------------------------------------------- subagents
    def _sub_emit(self, event: tuple) -> None:
        if event and event[0] == "delta":
            return
        self._emit(event)

    def _run_subagent(self, role: str, task: str, context: str = "") -> str:
        role_key = (role or "developer").strip().lower()
        role_text = SUBAGENT_ROLES.get(role_key, SUBAGENT_ROLES["developer"])
        if self._sub_registry is None:
            self._sub_registry = build_registry(include_subagents=False, include_plugins=True)
        extra = ""
        if context:
            extra = "Контекст от главного агента:\n" + _cut(context, 1800)
        try:
            sub = AgentRunner(
                self.cfg, self.pool, self.workspace,
                ai_mode=self.ai_mode, cancel=self.cancel, emit=self._sub_emit,
                approve=None, allow_dangerous=self.allow_dangerous,
                max_steps=min(10, self.max_steps), max_seconds=min(240, self.max_seconds),
                chat_fn=self._chat_fn, depth=self.depth + 1, extra_system=extra,
                registry=self._sub_registry,
            )
            # Subagent gets its own role prompt instead of the main rules.
            result = sub.run(task, role_text=role_text, history=[])
        except Exception as exc:  # noqa: BLE001
            return f"Субагент [{role_key}] — ошибка: {exc}"
        status = "готово" if result.get("ok") else ("остановлен" if result.get("stopped") else "не завершено")
        text = (result.get("text") or "").strip() or "(нет текста отчёта)"
        return (
            f"Субагент [{role_key}] — {status}, шагов {result.get('steps', 0)}, "
            f"изменено файлов {len(result.get('changed') or [])}.\nОтчёт:\n{text}"
        )

    # ------------------------------------------------------------ compression
    @staticmethod
    def _compress(messages: list[dict], limit: int = 46000) -> list[dict]:
        if sum(len(m.get("content", "")) for m in messages) <= limit:
            return messages
        head = messages[:2]
        middle = [dict(m) for m in messages[2:]]
        keep_tail = 8
        if len(middle) > keep_tail:
            middle = middle[-keep_tail:]
        for m in middle[:-2]:
            content = m.get("content", "")
            if len(content) > 700:
                m["content"] = content[:450] + "\n… [сжато для экономии контекста] …\n" + content[-150:]
        messages = head + middle
        if sum(len(m.get("content", "")) for m in messages) > limit:
            for m in messages[2:-1]:
                if len(m.get("content", "")) > 2200:
                    m["content"] = m["content"][:1600] + "\n… [сжато] …"
        return messages

    # ------------------------------------------------------------------- run
    def run(
        self,
        question: str,
        *,
        role_text: str = "",
        history: list[dict] | None = None,
    ) -> dict[str, Any]:
        started = time.time()
        self._stopped = False
        self._all_visible = ""
        ctx = self.ctx
        # Connect MCP servers once so their tools appear in the prompt.
        try:
            mcp_catalog = ctx.mcp_catalog()
        except Exception:
            mcp_catalog = ""
        registry = self.registry
        try:
            registry._mcp_catalog = mcp_catalog  # type: ignore[attr-defined]
        except Exception:
            pass
        system = build_agent_prompt(
            self.cfg, self.workspace, registry, ai_mode=self.ai_mode,
            extra=self._extra_system, web_context=self._web_context,
            role_text=role_text, depth=self.depth,
        )
        messages: list[dict] = [{"role": "system", "content": system}]
        for item in (history if history is not None else self.history)[-12:]:
            role = item.get("role")
            content = str(item.get("content") or "")
            if role in ("user", "assistant") and content.strip():
                messages.append({"role": role, "content": _cut(content, 3500)})
        messages.append({"role": "user", "content": question})
        self._emit(("status", "Агент приступил к задаче"))
        self._run_hook("SessionStart", {"prompt": question[:300], "root": str(ctx.root), "cwd": str(ctx.root)})

        final_text = ""
        steps = 0
        ok = False
        stop_reason = ""
        try:
            for step in range(1, self.max_steps + 1):
                if self.cancel is not None and self.cancel.is_set():
                    self._stopped = True
                    stop_reason = "остановлено пользователем"
                    break
                if time.time() - started > self.max_seconds:
                    self._stopped = True
                    stop_reason = f"лимит времени {self.max_seconds} с"
                    op = self._op("plan", "≡", "Лимит времени — подвожу итог")
                    self._op_done(op, False, "Лимит времени", stop_reason)
                    break
                steps = step
                think = self._op("think", "◈", "В размышлениях")

                def on_visible(chunk: str) -> None:
                    self._all_visible += chunk
                    self._emit(("delta", chunk))

                try:
                    raw = self._chat(messages, on_visible)
                except AIError as exc:
                    self._op_done(think, False, "В размышлениях", short(str(exc), 100))
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._op_done(think, False, "В размышлениях", short(str(exc), 100))
                    raise AIError(f"Ошибка модели: {exc}") from None
                self._active_resp = None
                calls = parse_tool_calls(raw)
                if calls:
                    self._op_done(think, True, f"Обдумал действия: {len(calls)}")
                else:
                    self._op_done(think, True, "Размышления завершены")
                if self._stopped or (self.cancel is not None and self.cancel.is_set()) or not (raw or "").strip():
                    final_text = strip_tool_lines(raw or "")
                    if self._stopped or (self.cancel is not None and self.cancel.is_set()):
                        stop_reason = stop_reason or "остановлено пользователем"
                    break
                if not calls:
                    final_text = strip_tool_lines(raw)
                    ok = True
                    break
                messages.append({"role": "assistant", "content": raw})
                results: list[str] = []
                for call in calls:
                    if self.cancel is not None and self.cancel.is_set():
                        self._stopped = True
                        stop_reason = stop_reason or "остановлено пользователем"
                        break
                    results.append(self._execute(call))
                if self._stopped:
                    final_text = strip_tool_lines(self._all_visible)
                    break
                if not final_text:
                    # Remember the latest visible text in case the next round fails.
                    final_text = strip_tool_lines(self._all_visible)
                results.append(
                    "Продолжай выполнение задачи. Если всё готово и проверено — дай итоговый отчёт "
                    "на языке пользователя без вызовов инструментов."
                )
                messages.append({"role": "user", "content": "Результаты инструментов:\n" + "\n\n".join(results)})
                messages = self._compress(messages)
            else:
                self._stopped = True
                stop_reason = f"достигнут лимит шагов ({self.max_steps})"
                final_text = strip_tool_lines(self._all_visible)
                op = self._op("plan", "≡", "Лимит шагов — подвожу итог")
                self._op_done(op, False, "Лимит шагов", stop_reason)
            if self._stopped and stop_reason and self.cancel is not None and self.cancel.is_set():
                if self._all_visible.strip():
                    self._emit(("delta", "\n\n*Остановлено пользователем.*\n"))
            elif not ok and stop_reason and not final_text:
                self._emit(("delta", f"\n\n*Работа остановлена: {stop_reason}.*\n"))
                final_text = f"Работа остановлена: {stop_reason}."
        except Exception:
            try:
                ctx.close()
            except Exception:
                pass
            raise
        stop_hooks = self._run_hook("Stop", {
            "task": question[:200], "root": str(ctx.root), "files": ", ".join(ctx.changed[:10]),
        })
        if stop_hooks:
            self._emit(("status", short(stop_hooks.splitlines()[0], 90)))
        try:
            append_history(ctx.root, {
                "task": question[:300], "steps": steps, "ok": ok and not self._stopped,
                "files": ctx.changed[:60], "created": ctx.created[:60],
                "deleted": ctx.deleted[:60], "renamed": [f"{a} → {b}" for a, b in ctx.renamed[:20]],
            })
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        if not final_text.strip():
            final_text = strip_tool_lines(self._all_visible)
        return {
            "text": final_text,
            "steps": steps,
            "stopped": self._stopped,
            "ok": bool(ok and not self._stopped),
            "stop_reason": stop_reason,
            "created": list(ctx.created),
            "edited": list(ctx.edited),
            "deleted": list(ctx.deleted),
            "renamed": list(ctx.renamed),
            "changed": list(ctx.changed),
            "plan": list(ctx.plan),
        }


__all__ = [
    "AgentRunner",
    "AgentStreamFilter",
    "SUBAGENT_ROLES",
    "build_agent_prompt",
    "parse_tool_calls",
    "strip_tool_lines",
]
