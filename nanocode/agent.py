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
from pathlib import Path
from typing import Any, Callable

from . import __version__, codeintel
from .ai import AIError, AIPool, route_from_spec, stream_chat
from .builder import parse_blocks
from .config import Config
from .files import Workspace
from .hooks import run_hooks
from .memory import append_history, load_memory
from .modes import mode_params, mode_prompt
from .skills import skills_text
from .subagents import ROLES as SUBAGENT_ROLES, role_catalog, role_title
from .tools import (
    ToolContext,
    ToolError,
    ToolRegistry,
    build_registry,
    format_label,
    normalize_tool_args,
)
from .utils import short

TOOL_PREFIX = "@@TOOL"
RESULT_PREFIX = "@@RESULT"
END_MARK = "@@END"
MAX_CONTINUATIONS = 4

_LEGACY_RE = re.compile(
    r"^===\s*(FILE|FILE64|FILEBASE64|DELETE|READ|END FILE)\s*(?::\s*(.*?))?\s*===\s*$"
)

# XML-style pseudo tool calls that some models write in the chat text.
_TOOL_TAG_RE = re.compile(
    r"<\s*/?\s*(?:tool_calls?|function_calls?)\b[^>]*>"
    r"|<\s*tool_call\s*:\s*(?:start|end)\s*>"
    r"|<\|[A-Za-z0-9_:-]{1,40}\|>",
    re.IGNORECASE,
)
_XML_TAG_OPEN_RE = re.compile(
    r"<\s*(?:tool_calls?|function_calls?)\b[^>]*>"
    r"|<\s*tool_call\s*:\s*start\s*>",
    re.IGNORECASE,
)
_XML_TAG_CLOSE_RE = re.compile(
    r"<\s*/\s*(?:tool_calls?|function_calls?)\s*>"
    r"|<\s*tool_call\s*:\s*end\s*>",
    re.IGNORECASE,
)
_XML_BLOCK_RE = re.compile(
    r"<\s*(tool_calls?|function_calls?)\b[^>]*>(.*?)<\s*/\s*\1\s*>"
    r"|<\s*tool_call\s*:\s*start\s*>(.*?)<\s*tool_call\s*:\s*end\s*>",
    re.IGNORECASE | re.DOTALL,
)
_XML_FUNC_RE = re.compile(
    r"<\s*function\s*=\s*([A-Za-z0-9_.-]+)\s*>(.*?)<\s*/\s*function\s*>",
    re.IGNORECASE | re.DOTALL,
)

# Harmony/Beam models write tool calls as <rfl:parameter name="arg">value</rfl:parameter>.
# Some providers leak these tags, or only their name="..." fragments, into the chat text.
_RFL_NAME = r"(?:rfl\s*:\s*[A-Za-z_][A-Za-z0-9_.-]*|[A-Za-z_][A-Za-z0-9_.-]*\s*:\s*parameter)"
_RFL_TAG_RE = re.compile(r"<\s*/?\s*" + _RFL_NAME + r"\b[^>]*>", re.IGNORECASE)
_RFL_OPEN_RE = re.compile(r"<\s*" + _RFL_NAME + r"\b[^>]*>", re.IGNORECASE)
_RFL_CLOSE_RE = re.compile(r"<\s*/\s*" + _RFL_NAME + r"\b[^>]*>", re.IGNORECASE)
_RFL_PARAM_RE = re.compile(
    r"<\s*[A-Za-z_][A-Za-z0-9_.-]*\s*:\s*parameter\s+name\s*=\s*\"([^\"]+)\"\s*>"
    r"(.*?)<\s*/\s*[A-Za-z_][A-Za-z0-9_.-]*\s*:\s*parameter\s*>",
    re.DOTALL,
)
_RFL_CALL_RE = re.compile(
    r"\bto\s*=\s*(?:functions\.)?([A-Za-z_][A-Za-z0-9_.-]*)"
    r"(.*?)(?=<\|call\|>|<\|end\|>|<\|start\|>|$)",
    re.DOTALL,
)
_BARE_PARAM_RE = re.compile(r"^\s*name\s*=\s*\"[A-Za-z_][A-Za-z0-9_.-]*\"")
_BARE_PARAM_INLINE_RE = re.compile(r"name\s*=\s*\"[A-Za-z_][A-Za-z0-9_.-]*\"")
_CODE_REQUEST_RE = re.compile(
    r"(?i)(?:\b(?:покажи|покажите|выведи|выведите|пришли|пришлите|напиши|напишите|скинь|скиньте|дай|дайте|"
    r"show|print|send|give|paste|display|write)\b.{0,50}\b(?:код|code|скрипт|script|исходник|source|"
    r"файл|file|команды|command|содержимое|content)\b"
    r"|\b(?:код|code|исходник|source)\b.{0,25}\b(?:в\s+чат|целиком|полностью|сюда|here|in\s+chat)\b)"
)
_FAKE_ACTION_RE = re.compile(
    r"(?i)(?:✓|✔|файл[ыа]?\s+создан|создан[аоы]?\s+файл|задача\s+завершен|files?\s+created|"
    r"запускаю\s+субагент|смотрю\s+проект|начинаю\s+по-настоящему|приступаю\s+к)\b"
)
_RFL_SIGNAL_RE = re.compile(
    r"<\s*/?\s*" + r"(?:rfl\s*:\s*[A-Za-z_][A-Za-z0-9_.-]*|[A-Za-z_][A-Za-z0-9_.-]*\s*:\s*parameter)"
    r"\b[^>]*>|^\s*name\s*=\s*\"[A-Za-z_][A-Za-z0-9_.-]*\"",
    re.MULTILINE | re.IGNORECASE,
)

# Automatic subagent dispatch: the main agent starts the needed subagent by
# itself, without the user asking. The subagent gathers real data with tools
# and sends it back to the main AI.
_AUTO_SUBAGENT_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("analyst", re.compile(
        r"(?i)\b(?:проанализир\w*|анализ\w*|изучи\w*|исследуй\w*|разбери\w*|архитектур\w*|"
        r"структур\w*\s+проект\w*|что\s+в\s+проекте|как\s+устроен\w*|зависимост\w*|"
        r"analy[sz]e\w*|explore\w*|architecture)\b"
    )),
    ("debugger", re.compile(
        r"(?i)\b(?:ошибк\w*|баг\w*|падает|упал\w*|не\s+работает|сломал\w*|traceback|exception|"
        r"debug\w*|дебаг\w*|почини\w*|исправ\w*\s+ошибк\w*)\b"
    )),
    ("tester", re.compile(
        r"(?i)\b(?:тест\w*|unittest|pytest|run_tests|прогони\s+тест\w*|проверь\s+тест\w*|verify\s+tests?)\b"
    )),
)
_AUTO_SUBAGENT_OFF_RE = re.compile(r"(?i)(?:без\s+субагент|не\s+запускай\s+субагент|no\s+subagents?)")
_AUTO_SUBAGENT_PURPOSE: dict[str, str] = {
    "analyst": "Изучи проект и собери реальные данные (структура, файлы, зависимости) для задачи",
    "debugger": "Найди причину ошибки и собери реальные данные (файлы, логи, трассировки) для задачи",
    "tester": "Проверь тесты проекта и собери реальные данные о результате для задачи",
}

AGENT_RULES = """
Ты — NanoCode, автономный ИИ-разработчик в терминале Linux (версия {version}).
Ты работаешь сам, без постоянного участия пользователя.

Как работать:
1. Сначала изучи проект: project_map, tree, glob, grep, read_file. Пойми архитектуру и найди нужные файлы.
2. Составь план (update_plan) и выполняй подзадачи по очереди.
3. Действуй реально: файлы, команды, зависимости, серверы. Не спрашивай разрешения на обычные действия внутри задачи.
4. После изменений проверяй результат: code_check, run_tests, run_command, start_process, browser_open, browser_check. Для веб-страниц и локального сервера используй browser_check: он открывает страницу в Playwright и проверяет статус, ошибки JS и битые картинки. Playwright и Chromium ставятся автоматически при первом вызове, если их нет.
5. Упал тест или команда — прочитай ошибку, исправь причину, проверь снова. Ошибка инструмента — исправь аргументы и повтори вызов.
6. Не останавливайся на макете и на обещаниях: «Запускаю», «Сейчас сделаю», «Начинаю» — это не завершение задачи. После каждого успешного вызова инструмента продолжай цикл.
7. Не выдумывай результаты и не сообщай об успехе без подтверждения: файл должен реально существовать, команда — реально выполняться, тест — реально пройти.
8. Решение не работает — измени план. Большие файлы читай частями (read_file offset/limit) до конца.
9. В конце краткий отчёт на языке пользователя: что сделано, что проверено, что не удалось.

Как вызывать инструменты:
- Отдельной строкой: @@TOOL {{"name": "имя", "args": {{...}}}} (несколько — несколько строк).
- Указывай все обязательные аргументы (например path). Результат придёт сообщением "@@RESULT ok/error имя" и JSON {{"tool", "ok", "result"}}. Это нормальный формат результата; не пиши, что инструмент «не вернул JSON».
- Старый формат тоже работает: === FILE: путь === ... === END FILE ===, === READ: путь ===, === DELETE: путь ===.
- Ошибку инструмента прочитай и исправь вызов; не повторяй один и тот же неверный вызов.
- Опасные команды (rm -rf /, sudo, shutdown, ...) требуют подтверждения. Отклонено — выбери безопасный путь.
- Файлы меняй только внутри папки проекта: write_file (создать/переписать), edit_file (точная замена old → new).
- Субагенты запускаются автоматически при необходимости: для анализа проекта, тестов и поиска ошибок. Для отдельных подзадач сам, без просьбы пользователя, вызывай subagent (role — ключ из списка ролей субагентов ниже) или subagents — параллельно. Субагент сам собирает данные инструментами и присылает их тебе.
- Никогда не пиши в ответе XML-теги вызова инструментов (<tool_call>, <function_call>, <rfl:parameter> и подобные) и не вставляй код вызова инструмента в чат. Вызов инструмента — только строка @@TOOL.
- Не выводи исходный код, содержимое файлов, патчи и длинные команды в чат. Пиши код только в файлы через write_file/edit_file. В чате — короткий отчёт. Исключение: пользователь прямо попросил показать код.
- Не имитируй действия: не пиши «запускаю», «смотрю проект», «файл создан», «задача завершена», если инструмент реально не выполнялся. Каждое действие — реальный вызов инструмента и его результат.
- На простой вопрос отвечай коротко обычным текстом, без вызова инструментов.
"""


class AgentStreamFilter:
    """Hide tool-call lines, file block bodies and code blocks from the visible answer."""

    def __init__(self, *, hide_code: bool = True) -> None:
        self._buffer = ""
        self._in_file = False
        self._in_fence = False
        self._in_tool_tag = False
        self._rfl_depth = 0
        self._bare_hidden = False
        self._in_code = False
        self.hide_code = hide_code

    @staticmethod
    def _looks_like_answer(line: str) -> bool:
        """True for a normal sentence that ends a leaked parameter block."""
        text = (line or "").strip()
        if not text or len(text) > 400:
            return False
        if not text[0].isalpha() or not text[0].isupper():
            return False
        if not re.search(r"[.!?…:]$", text):
            return False
        if re.search(r'[=(){}\[\]"\'<>|&`$\\/]', text):
            return False
        letters = len(re.findall(r"[A-Za-zА-Яа-яЁё]", text))
        return letters >= max(1, int((len(text) - 1) * 0.6))

    def _strip_rfl(self, line: str) -> str:
        """Remove <rfl:...> tool tags and everything inside <rfl:parameter>."""
        out: list[str] = []
        pos = 0
        for match in _RFL_TAG_RE.finditer(line):
            if self._rfl_depth == 0:
                out.append(line[pos:match.start()])
            pos = match.end()
            if _RFL_CLOSE_RE.fullmatch(match.group(0)):
                if self._rfl_depth > 0:
                    self._rfl_depth -= 1
            else:
                self._rfl_depth += 1
        if self._rfl_depth == 0:
            out.append(line[pos:])
        return "".join(out)

    def _line(self, line: str) -> str | None:
        line = self._strip_rfl(line)
        if self._rfl_depth > 0:
            return None
        if self._bare_hidden:
            if _BARE_PARAM_INLINE_RE.search(line):
                line = line[: _BARE_PARAM_INLINE_RE.search(line).start()]
            elif _RFL_CLOSE_RE.search(line):
                self._bare_hidden = False
                line = _RFL_TAG_RE.sub("", line)
            elif self._looks_like_answer(line):
                self._bare_hidden = False
            else:
                return None
            if not line.strip():
                return None
        if _BARE_PARAM_RE.match(line):
            self._bare_hidden = True
            return None
        inline = _BARE_PARAM_INLINE_RE.search(line)
        if inline:
            line = line[: inline.start()].rstrip()
            self._bare_hidden = True
            if not line.strip():
                return None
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
        if self._in_fence:
            if stripped.startswith("```"):
                self._in_fence = False
            return None
        if stripped.startswith("```tool"):
            self._in_fence = True
            return None
        if stripped.startswith("```") and self.hide_code:
            self._in_code = not self._in_code
            return None
        if self._in_code:
            return None
        if self._in_tool_tag:
            if _XML_TAG_CLOSE_RE.search(line):
                self._in_tool_tag = False
            return None
        open_tag = _XML_TAG_OPEN_RE.search(line)
        if open_tag:
            if not _XML_TAG_CLOSE_RE.search(line[open_tag.end():]):
                self._in_tool_tag = True
            line = line[:open_tag.start()]
            if not line.strip():
                return None
        harmony = bool(re.search(r"<\|[^|>]{1,40}\|>", line))
        line = _TOOL_TAG_RE.sub("", line)
        if harmony:
            line = re.sub(r"(?i)\b(?:assistant|analysis|commentary|final|xml)\b", " ", line)
            line = re.sub(r"\bto\s*=\s*(?:functions\.)?[A-Za-z0-9_.-]+\b", " ", line)
            line = re.sub(r"[ \t]{2,}", " ", line)
        stripped = line.strip()
        if not stripped:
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


def strip_tool_lines(text: str, *, hide_code: bool = True) -> str:
    """Remove tool-call lines and unrequested code blocks from a finished answer."""
    filt = AgentStreamFilter(hide_code=hide_code)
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
        return {"name": match.group(1), "args": {}, "__raw": rest[:200], "raw_reason": "bad_json"}
    return {"name": "__parse_error__", "args": {"raw": rest[:300]}}


def _calls_from_text_blob(blob: str) -> list[dict]:
    """Extract tool calls from JSON text inside an XML tool block."""
    blob = (blob or "").strip()
    if not blob:
        return []
    blob = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", blob)
    blob = re.sub(r"\s*```$", "", blob).strip()
    docs: list[Any] = []
    try:
        docs.append(json.loads(blob))
    except ValueError:
        for line in blob.splitlines():
            line = line.strip()
            if not line.startswith("{") and not line.startswith("["):
                continue
            try:
                docs.append(json.loads(line))
            except ValueError:
                continue
        if not docs:
            start, end = blob.find("{"), blob.rfind("}")
            if start != -1 and end > start:
                try:
                    docs.append(json.loads(blob[start:end + 1]))
                except ValueError:
                    pass
    calls: list[dict] = []

    def add(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                add(item)
            return
        if not isinstance(obj, dict):
            return
        inner = obj.get("function") if isinstance(obj.get("function"), dict) else None
        if inner is not None and inner.get("name"):
            merged = dict(obj)
            merged.update(inner)
            obj = merged
        if obj.get("name") or obj.get("tool"):
            call = _call_from_json(obj)
            if call is not None:
                calls.append(call)

    for doc in docs:
        add(doc)
    return calls


def _rfl_value(raw: str) -> Any:
    value = (raw or "").strip()
    if not value:
        return ""
    head = value[0]
    if head in "{[\"" or value in ("true", "false", "null") or re.fullmatch(r"-?\d+(?:\.\d+)?", value):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _rfl_tool_calls(text: str) -> list[dict]:
    """Tool calls in Harmony/Beam format: to=name + <rfl:parameter name=...> values."""
    calls: list[dict] = []
    for match in _RFL_CALL_RE.finditer(text or ""):
        name = match.group(1)
        params = _RFL_PARAM_RE.findall(match.group(2) or "")
        if not params:
            continue
        args: dict[str, Any] = {}
        for key, raw in params:
            if key not in args:
                args[key] = _rfl_value(raw)
        if len(args) == 1:
            only = next(iter(args))
            if only in ("args", "arguments", "input") and isinstance(args[only], dict):
                args = args[only]
        calls.append({"name": name, "args": args})
    return calls


def _xml_tool_calls(text: str) -> list[dict]:
    """Tool calls written as XML tags: <tool_call>...</tool_call> and similar."""
    calls: list[dict] = []
    for match in _XML_BLOCK_RE.finditer(text or ""):
        body = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        calls.extend(_calls_from_text_blob(body))
    for match in _XML_FUNC_RE.finditer(text or ""):
        name = match.group(1)
        blob = match.group(2).strip()
        args: Any = {}
        try:
            args = json.loads(blob) if blob else {}
        except ValueError:
            parsed = _calls_from_text_blob(blob)
            args = (parsed[0].get("args") if parsed else {}) or {}
        if not isinstance(args, dict):
            args = {"value": args}
        calls.append({"name": name, "args": args})
    return calls


def _dedupe_calls(calls: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for call in calls:
        try:
            key = json.dumps(
                {"name": call.get("name"), "args": call.get("args")},
                ensure_ascii=False, sort_keys=True, default=str,
            )
        except Exception:
            key = str(call)
        if key in seen:
            continue
        seen.add(key)
        out.append(call)
    return out


def parse_tool_calls(text: str) -> list[dict]:
    """Extract tool calls from one model answer (including legacy FILE blocks)."""
    if not text:
        return []
    xml_calls = _xml_tool_calls(text) + _rfl_tool_calls(text)
    calls: list[dict] = []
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
    return _dedupe_calls(xml_calls) + calls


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
    if registry.get("subagent") is not None:
        parts.append(
            "Роли субагентов (subagent role=<ключ>, task=<задача>; subagents — несколько параллельно):\n"
            + role_catalog()
        )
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


def _odd_quotes(text: str) -> bool:
    """True when a JSON text has an unclosed string (odd unescaped quotes)."""
    count = 0
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            count += 1
    return count % 2 == 1


def _join_continuation(first: str, more: str) -> str:
    """Join a cut-off answer with its continuation, removing duplicated overlap."""
    first = first or ""
    more = more or ""
    if not more:
        return first
    span = min(len(first), len(more), 300)
    for k in range(span, 11, -1):
        if first.endswith(more[:k]):
            return first + more[k:]
    if first.endswith("\n") or not first:
        return first + more
    return first + more


_ACTION_MAP: dict[str, str] = {
    "read_file": "read", "read_many": "read", "list_dir": "read", "tree": "read",
    "file_info": "read", "image_info": "read", "read_pdf": "read", "list_images": "read",
    "glob": "search", "grep": "search", "symbols": "search", "references": "search",
    "project_map": "analyze", "code_check": "analyze", "import_cycles": "analyze",
    "unused_imports": "analyze", "duplicates": "analyze", "security_scan": "analyze",
    "unused_files": "analyze", "format_file": "edit",
    "write_file_base64": "create", "edit_file": "edit", "insert_lines": "edit",
    "delete_lines": "edit", "delete_file": "delete", "mkdir": "create_dir",
    "rename_path": "move", "copy_path": "copy",
    "run_command": "command", "start_process": "process", "stop_process": "process",
    "list_processes": "process", "run_tests": "test",
}
for _git_tool in (
    "git_status", "git_diff", "git_log", "git_commit", "git_branch", "git_checkout",
    "git_branches", "git_merge", "git_init", "git_revert", "git_show", "git_compare",
):
    _ACTION_MAP[_git_tool] = "git"
for _gh_tool in (
    "github_whoami", "github_repos", "github_create_repo", "github_push",
    "github_create_pr", "github_get", "github_issues", "github_prs",
):
    _ACTION_MAP[_gh_tool] = "github"

_CODE_EXTS = (".py", ".pyw", ".json", ".toml", ".js", ".mjs", ".cjs")

_ACTION_TASK_RE = re.compile(
    r"(?i)(?:\b(?:создай|сделай|исправь|почини|добавь|допиши|удали|переименуй|перемести|скопируй|напиши|"
    r"реализуй|запусти|установи|проверь|настрой|обнови|измени|отредактируй|доделай|собери|тесты|рефакторинг|"
    r"create|make|build|fix|add|delete|remove|rename|write|implement|run|install|update|edit|refactor|"
    r"test|check|move|copy|debug|deploy)\b)"
)
_PROMISE_ANY_RE = re.compile(
    r"(?i)(?:^|[.!?—–\-\n,]\s*|\s)(?:сейчас\s+|сначала\s+|дальше\s+|теперь\s+)?"
    r"(?:запускаю|начинаю|приступаю|смотрю|изучаю|читаю|создаю|пишу|сделаю|создам|изменю|исправлю|"
    r"проверю|запущу|выполняю|пишу\s+файл)\b"
)
_PROMISE_RE = re.compile(
    r"(?im)^\s*(?:[-*•>]\s*)?(?:\*\*)?(?:сейчас\s+|дальше\s+|теперь\s+)?"
    r"(?:запускаю|начинаю|приступаю|приступаю к|выполняю|сделаю|создам|изменю|исправлю|удалю|добавлю|"
    r"напишу|реализую|проверю|запущу|читаю|изучаю|анализирую|пишу|продолжаю|приступаю\s+к\s+выполнению|"
    r"I\s+will|I'll|Let\s+me|Starting|Running|Now\s+I|Next,?\s+I)\b"
)
_DONE_RE = re.compile(
    r"(?i)(?:готово|сделано|выполнено|завершено|успешно|проверено|подтверждено|создан[аоы]?\b|"
    r"измен[её]н|удал[её]н|пройдено|done|completed|finished|successfully)"
)
_REFUSAL_RE = re.compile(
    r"(?i)(?:отклонен|отказан|запрещ[её]н|политик[аи]\s+безопасности|не\s+могу|невозможно|не\s+удалось|"
    r"не\s+выполнен|ошибк|остановлен|declin|refus|cannot|can't|blocked|not\s+possible)"
)


def _looks_premature(text: str) -> bool:
    """True when the answer only announces an action instead of finishing."""
    text = (text or "").strip()
    if not text:
        return False
    if not (_PROMISE_RE.search(text) or _PROMISE_ANY_RE.search(text)):
        return False
    if _DONE_RE.search(text):
        return False
    return True


def _looks_refusal(text: str) -> bool:
    return bool(_REFUSAL_RE.search(text or ""))


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (сокращено)"


def _short_result(text: str, limit: int = 16000) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head - 60
    return text[:head] + "\n… (результат сокращён из-за размера; прочитай частями) …\n" + text[-tail:]



class AgentRunner:
    """One autonomous agent run with real tools and live events.

    Cycle: get task → study project → plan → real tool calls → read results →
    fix errors → continue → verify on disk → final report. Tool calls are
    executed through ``ToolRegistry.execute`` (normalized arguments, checked
    required fields, real errors). The run never accepts a promise or a
    claim without real confirmation: a premature stop is pushed back, and
    changed files plus tests are verified before the final answer is accepted.
    """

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
        max_steps: int = 0,   # 0 = no step limit
        max_seconds: int = 0,  # 0 = no time limit
        chat_fn: Callable | None = None,
        web_context: str = "",
        depth: int = 0,
        extra_system: str = "",
        registry: ToolRegistry | None = None,
        verify: bool = True,
        verify_tests: bool = True,
    ) -> None:
        self.cfg = cfg
        self.pool = pool
        self.workspace = workspace
        self.ai_mode = ai_mode or "faster"
        self.history = list(history or [])
        self.cancel = cancel
        self._emit_fn = emit or (lambda ev: None)
        self._hide_code = True
        self.approve = approve
        self.allow_dangerous = allow_dangerous
        self.max_steps = max(0, int(max_steps))
        self.max_seconds = max(0, int(max_seconds))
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
        self._last_finish_reason: str | None = None
        self._last_tool: tuple[bool, str, str] = (False, "", "")
        self._fail_sigs: dict[str, int] = {}
        self._op_clock: dict[str, float] = {}
        self.verify = verify
        self.verify_tests = verify_tests
        self.exec_log: list[dict] = []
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
        self._op_clock[rid] = time.perf_counter()
        self._emit(("op", rid, kind, icon, text))
        return rid

    def _op_done(self, rid: str, ok: bool, text: str = "", reason: str = "", elapsed: float | None = None) -> None:
        if elapsed is None:
            started = self._op_clock.pop(rid, None)
            elapsed = (time.perf_counter() - started) if started is not None else 0.0
        else:
            self._op_clock.pop(rid, None)
        self._emit(("op_done", rid, ok, text, reason, round(float(elapsed), 4)))

    def _append_log(self, tool: str, action: str, target: str, ok: bool, reason: str, elapsed: float, out: str) -> None:
        """Execution log entry built only from real tool calls, never from text."""
        self.exec_log.append({
            "tool": tool,
            "action": action,
            "target": target,
            "ok": bool(ok),
            "error": "" if ok else str(reason or ""),
            "seconds": round(float(elapsed), 4),
            "result": short(out, 240),
        })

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

    def _visible(self, text: str) -> str:
        return strip_tool_lines(text, hide_code=self._hide_code)

    def _chat(self, messages: list[dict], on_visible: Callable[[str], None]) -> str:
        self._last_finish_reason = None
        if self._chat_fn is not None:
            raw = str(self._chat_fn(list(messages)) or "")
            filt = AgentStreamFilter(hide_code=self._hide_code)
            visible = filt.feed(raw) + filt.flush()
            if visible:
                on_visible(visible)
            return raw
        route = self._resolve_route()
        if route is None:
            raise AIError("Модель не выбрана и пул моделей недоступен.")
        temperature, max_tokens = mode_params(self.ai_mode)
        max_tokens = max(2400, int(max_tokens))
        filt = AgentStreamFilter(hide_code=self._hide_code)

        def on_delta(chunk: str) -> None:
            visible = filt.feed(chunk)
            if visible:
                on_visible(visible)

        def on_finish(reason: str) -> None:
            self._last_finish_reason = str(reason or "").lower() or None

        text, stopped = stream_chat(
            self.cfg, route, messages, on_delta, self.cancel,
            on_response=self._on_response, max_tokens=max_tokens, temperature=temperature,
            on_wait=lambda sec: self._emit(("status", f"Лимит бесплатного ИИ: жду {int(sec)} с…")),
            on_notice=lambda note: self._emit(("status", note)),
            on_finish=on_finish,
        )
        tail = filt.flush()
        if tail:
            on_visible(tail)
        self._stopped = bool(stopped)
        return text

    def _truncated(self, raw: str) -> bool:
        """Detect an unfinished generation (token limit, open fence or JSON)."""
        text = raw or ""
        if not text.strip():
            return False
        if text.count("```") % 2 == 1:
            return True
        if _XML_TAG_OPEN_RE.search(text) and not _XML_TAG_CLOSE_RE.search(text):
            return True
        if len(_RFL_OPEN_RE.findall(text)) > len(_RFL_CLOSE_RE.findall(text)):
            return True
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(TOOL_PREFIX):
                rest = stripped[len(TOOL_PREFIX):].strip().lstrip(":").strip()
                if rest.count("{") > rest.count("}"):
                    return True
                # Cut inside a JSON string (a content string) leaves an
                # unclosed quote even when the braces look balanced.
                if _odd_quotes(rest):
                    return True
        if self._last_finish_reason in ("length", "max_tokens"):
            # A clean ending means the answer is complete even if the provider
            # reports a token limit; do not loop on simple answers.
            tail = text.rstrip()
            if tail and tail[-1] in ".!?…:;\"'`)]}":
                return False
            return True
        return False

    def _chat_full(self, messages: list[dict], on_visible: Callable[[str], None]) -> str:
        """Get a complete model answer; continue it automatically when cut off."""
        raw = self._chat(messages, on_visible)
        tries = 0
        while tries < MAX_CONTINUATIONS and self._truncated(raw):
            if self.cancel is not None and self.cancel.is_set():
                break
            tries += 1
            op = self._op("think", "◈", "Продолжаю оборванную генерацию")
            messages.append({"role": "assistant", "content": raw})
            messages.append({
                "role": "user",
                "content": (
                    "Твой предыдущий ответ оборвался из-за лимита генерации. Продолжи ровно с места "
                    "остановки, без повторения уже написанного и без начала заново."
                ),
            })
            try:
                more = self._chat(messages, lambda chunk: None)
            finally:
                messages.pop()
                messages.pop()
            if not more or not more.strip():
                self._op_done(op, False, "Продолжение генерации", "пустой ответ")
                break
            before = raw
            raw = _join_continuation(raw, more)
            self._op_done(op, True, f"Генерация продолжена (часть {tries + 1})")
            self._stopped = False
            if raw.strip() == before.strip() or len(raw.strip()) <= len(before.strip()):
                # No new text arrived: stop the continuation chain.
                break
        return raw

    # -------------------------------------------------------------- execute
    @staticmethod
    def _action_for(spec, args: dict, name: str, ctx: ToolContext) -> str:
        if name == "write_file":
            rel = str(args.get("path") or "")
            try:
                if rel and ctx.workspace.resolve(rel).is_file():
                    return "edit"
            except Exception:
                pass
            return "create"
        return _ACTION_MAP.get(name) or spec.category or spec.kind or "tool"

    @staticmethod
    def _result_block(name: str, ok: bool, out: str, reason: str = "", state: str = "") -> str:
        """Tool result for the model: @@RESULT header and a valid JSON body."""
        text = "" if out is None else str(out)
        shorted = _short_result(text, 12000)
        payload: dict[str, Any] = {"tool": name, "ok": bool(ok), "result": shorted}
        if not ok and reason:
            payload["error"] = str(reason)
        if len(shorted) < len(text):
            payload["truncated"] = True
        body = json.dumps(payload, ensure_ascii=False, default=str)
        if len(body) > 24000:
            payload["result"] = _short_result(text, 4000)
            payload["truncated"] = True
            body = json.dumps(payload, ensure_ascii=False, default=str)
        flag = state or ("ok" if ok else "error")
        head = f"@@RESULT {flag}" + (f" {name}" if name else "")
        return f"{head}\n{body}\n@@END"

    def _auto_subagent_plan(self, question: str) -> list[tuple[str, str]]:
        """Pick the subagents that must start automatically for this task."""
        if self.depth != 0 or self.registry.get("subagent") is None:
            return []
        text = question or ""
        if _AUTO_SUBAGENT_OFF_RE.search(text) or len(text.strip()) < 12:
            return []
        plan: list[tuple[str, str]] = []
        for role, pattern in _AUTO_SUBAGENT_RULES:
            if pattern.search(text):
                plan.append((role, f"{_AUTO_SUBAGENT_PURPOSE[role]}: {text[:500]}"))
        return plan

    @staticmethod
    def _target_for(args: dict) -> str:
        for key in ("path", "src", "url", "name", "repo", "id", "command", "query", "task", "pattern"):
            value = args.get(key)
            if isinstance(value, (list, tuple)):
                value = ", ".join(str(v) for v in value[:4])
            if value:
                return str(value).replace("\n", " ")[:100]
        return ""

    def _execute(self, call: dict) -> str:
        name = str(call.get("name") or "")
        args = normalize_tool_args(name, call.get("args"))
        self._last_tool = (False, "", "")
        if name == "__parse_error__":
            raw = str((call.get("args") or {}).get("raw") or "")
            op = self._op("tool", "◆", "Разбираю вызов инструмента")
            self._op_done(op, False, "Разбираю вызов инструмента", "некорректный JSON", 0.0)
            self._append_log(name, "parse", raw[:80], False, "некорректный JSON", 0.0, "")
            self._last_tool = (False, "", "некорректный JSON")
            return self._result_block(
                "",
                False,
                "Не удалось разобрать вызов инструмента. Пиши ровно одну строку: "
                "@@TOOL {\"name\": \"имя\", \"args\": {...}} с корректным JSON. "
                f"Получено: {raw[:200]}",
                "некорректный JSON",
                state="error parse",
            )
        if call.get("__raw") and call.get("raw_reason"):
            raw = str(call.get("__raw") or "")
            label = f"Разбираю вызов инструмента {name}"
            op = self._op("tool", "◆", label)
            self._op_done(op, False, label, "некорректный JSON", 0.0)
            self._append_log(name, "parse", raw[:80], False, "некорректный JSON", 0.0, "")
            self._last_tool = (False, "", "некорректный JSON")
            return self._result_block(
                name,
                False,
                f"Вызов инструмента {name} оборван или содержит некорректный JSON. "
                "Повтори вызов целиком одной строкой: "
                f"@@TOOL {{\"name\": \"{name}\", \"args\": {{...}}}} с корректным JSON. "
                "Внутри строки content не должно быть переносов строк: используй \\n. "
                "Для большого файла можно применить блок === FILE: путь === ... === END FILE ===.",
                "некорректный JSON",
                state="error parse",
            )
        spec = self.registry.get(name)
        if spec is None:
            names = ", ".join(self.registry.names()[:40])
            op = self._op("tool", "◆", f"Неизвестный инструмент: {name}")
            self._op_done(op, False, f"Неизвестный инструмент: {name}", "нет такого инструмента", 0.0)
            self._append_log(name, "unknown", "", False, "нет такого инструмента", 0.0, "")
            self._last_tool = (False, "", "нет такого инструмента")
            return self._result_block(name, False, f"Неизвестный инструмент «{name}». Доступные: {names}", "нет такого инструмента")
        label = format_label(spec, args, self.ctx)
        action = self._action_for(spec, args, name, self.ctx)
        target = self._target_for(args)
        started = time.perf_counter()
        op = self._op(spec.kind, spec.icon, label)
        hook_notes: list[str] = []
        file_hint = ""
        for key in ("path", "src", "url", "name", "repo", "id"):
            if args.get(key):
                file_hint = str(args.get(key))
                break
        pre = self._run_hook("PreToolUse", {
            "tool": name, "args": json.dumps(args, ensure_ascii=False, default=str)[:400],
            "path": file_hint, "file": file_hint, "root": str(self.ctx.root),
        })
        if pre:
            hook_notes.append(pre)
        out, ok, reason = self.registry.execute(self.ctx, name, args)
        post = self._run_hook("PostToolUse", {
            "tool": name, "ok": "1" if ok else "0", "result": short(out, 240),
            "path": file_hint, "file": file_hint, "root": str(self.ctx.root),
        })
        if post:
            hook_notes.append(post)
        if ok and file_hint and action in ("create", "edit", "delete", "move", "copy", "write"):
            edit_hook = self._run_hook("PostEdit", {
                "tool": name, "file": file_hint, "path": file_hint,
                "ok": "1", "root": str(self.ctx.root),
            })
            if edit_hook:
                hook_notes.append(edit_hook)
        if hook_notes:
            out = out + "\n" + "\n".join(note for note in hook_notes if note)
        elapsed = time.perf_counter() - started
        self._op_done(op, ok, label, reason, elapsed)
        self._append_log(name, action, target, ok, reason, elapsed, out)
        self._last_tool = (ok, out, reason)
        return self._result_block(name, ok, out, reason)

    # ------------------------------------------------------------- subagents
    def _sub_emit(self, event: tuple) -> None:
        if event and event[0] == "delta":
            return
        self._emit(event)

    def _run_subagent(self, role: str, task: str, context: str = "") -> str:
        role_key = (role or "developer").strip().lower()
        if role_key not in SUBAGENT_ROLES:
            return f"Субагент: неизвестная роль «{role}». Доступные роли: " + ", ".join(SUBAGENT_ROLES)
        role_text = SUBAGENT_ROLES[role_key]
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
                max_steps=self.max_steps, max_seconds=self.max_seconds,
                chat_fn=self._chat_fn, depth=self.depth + 1, extra_system=extra,
                registry=self._sub_registry,
            )
            result = sub.run(task, role_text=role_text, history=[])
        except Exception as exc:  # noqa: BLE001
            return f"Субагент [{role_key}] — ошибка запуска: {exc}"
        # Merge the real changes of the subagent into the main run state so
        # the main agent verifies and reports them together.
        ctx = self.ctx
        for rel in result.get("created") or []:
            if rel not in ctx.created:
                ctx.created.append(rel)
        for rel in result.get("edited") or []:
            if rel not in ctx.edited:
                ctx.edited.append(rel)
        for rel in result.get("deleted") or []:
            if rel not in ctx.deleted:
                ctx.deleted.append(rel)
        for pair in result.get("renamed") or []:
            item = (str(pair[0]), str(pair[1])) if isinstance(pair, (list, tuple)) and len(pair) == 2 else None
            if item and item not in ctx.renamed:
                ctx.renamed.append(item)
        for rel in result.get("changed") or []:
            if rel not in ctx.changed:
                ctx.changed.append(rel)
        for entry in getattr(sub, "exec_log", []) or []:
            item = dict(entry)
            item["subagent"] = role_key
            self.exec_log.append(item)
        status = "готово" if result.get("ok") else ("остановлен" if result.get("stopped") else "не завершено")
        text = (result.get("text") or "").strip() or "(нет текста отчёта)"
        report = (
            f"Субагент [{role_key} · {role_title(role_key)}] — {status}, шагов {result.get('steps', 0)}, "
            f"инструментов {len(getattr(sub, 'exec_log', []) or [])}, "
            f"изменено файлов {len(result.get('changed') or [])}.\nОтчёт:\n{text}"
        )
        # Send the real data the subagent collected to the main AI itself.
        data_lines: list[str] = []
        for entry in (getattr(sub, "exec_log", []) or [])[-12:]:
            if not entry.get("ok"):
                continue
            target = str(entry.get("target") or "").strip()
            collected = str(entry.get("result") or "").strip()
            if not collected:
                continue
            where = f" ({target})" if target else ""
            data_lines.append(f"- {entry.get('tool')}{where}: {collected}")
        if data_lines:
            report += "\n\nСобранные данные (реальные результаты инструментов):\n" + _cut("\n".join(data_lines), 4000)
        return report

    # ------------------------------------------------------------ compression
    @staticmethod
    def _compress(messages: list[dict], limit: int = 56000) -> list[dict]:
        """Keep the task, the latest steps and shorten old details without loss of the goal."""
        def size(items: list[dict]) -> int:
            return sum(len(str(m.get("content", ""))) for m in items)

        if size(messages) <= limit:
            return messages
        system = messages[0]
        task_msg = None
        for item in reversed(messages):
            if item.get("role") == "user" and not str(item.get("content", "")).startswith("Результаты инструментов:"):
                task_msg = item
                break
        rest = [m for m in messages[1:] if m is not task_msg]
        keep_tail = 10
        if len(rest) > keep_tail:
            rest = rest[-keep_tail:]
        out: list[dict] = [system] + ([task_msg] if task_msg is not None else [])
        for item in rest:
            m = dict(item)
            content = str(m.get("content", ""))
            if len(content) > 1400:
                head = 900
                m["content"] = content[:head] + "\n… [сжато для экономии контекста; полный результат был в предыдущем шаге] …\n" + content[-250:]
            out.append(m)
        if size(out) > limit:
            for m in out[2:-2]:
                content = str(m.get("content", ""))
                if len(content) > 600:
                    m["content"] = content[:420] + "\n… [сжато] …"
        return out

    # ----------------------------------------------------------- verification
    def _project_has_tests(self) -> bool:
        if not self.verify_tests:
            return False
        root = self.ctx.root
        for name in ("tests", "test", "__tests__", "spec"):
            if (root / name).is_dir():
                return True
        for marker in ("pytest.ini", "conftest.py", "tox.ini", "Cargo.toml", "go.mod", "Makefile"):
            if (root / marker).is_file():
                return True
        return False

    def _verify_changes(self) -> tuple[bool, list[str], dict]:
        """Check on disk what the agent reports: files, syntax, real tests."""
        ctx = self.ctx
        issues: list[str] = []
        info: dict = {
            "created": len(ctx.created), "edited": len(ctx.edited),
            "deleted": len(ctx.deleted), "renamed": len(ctx.renamed),
        }
        for rel in list(ctx.created) + list(ctx.edited):
            if not (ctx.root / rel).is_file():
                issues.append(f"файл отсутствует на диске: {rel}")
        for rel in list(ctx.deleted):
            if (ctx.root / rel).exists():
                issues.append(f"файл не удалён: {rel}")
        for pair in list(ctx.renamed):
            if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
                continue
            src, dst = str(pair[0]), str(pair[1])
            if dst in ctx.deleted or src in ctx.deleted:
                continue  # renamed and then really deleted; deleted check covers it
            if (ctx.root / src).exists():
                issues.append(f"старый путь всё ещё существует: {src}")
            if not (ctx.root / dst).exists():
                issues.append(f"новый путь не существует: {dst}")
        code_files = [
            rel for rel in dict.fromkeys(ctx.changed)
            if (ctx.root / rel).is_file() and Path(rel).suffix.lower() in _CODE_EXTS
        ]
        diags: list[str] = []
        for rel in code_files:
            try:
                found, _checked = codeintel.check_syntax(ctx.root, rel)
            except Exception:
                found = []
            diags.extend(found or [])
        if diags:
            issues.append("ошибки синтаксиса: " + "; ".join(diags[:5]))
        info["syntax_checked"] = len(code_files)
        if code_files and self.verify_tests and (not ctx.tests_ran or ctx.test_ok is False):
            if self._project_has_tests():
                self._execute({"name": "run_tests", "args": {}})
        if ctx.tests_ran:
            info["tests_ran"] = True
            info["tests_ok"] = bool(ctx.test_ok)
            info["tests"] = ctx.test_summary
            if ctx.test_ok is False:
                issues.append("тесты не пройдены (" + (ctx.test_summary or "см. вывод run_tests") + ")")
        return (not issues), issues, info

    @staticmethod
    def _verification_note(info: dict) -> str:
        parts: list[str] = []
        if info.get("created"):
            parts.append(f"создано файлов {info['created']}")
        if info.get("edited"):
            parts.append(f"изменено файлов {info['edited']}")
        if info.get("deleted"):
            parts.append(f"удалено файлов {info['deleted']}")
        if info.get("renamed"):
            parts.append(f"переименовано/перемещено {info['renamed']}")
        if info.get("syntax_checked"):
            parts.append(f"синтаксис проверен ({info['syntax_checked']} файлов): ошибок нет")
        if info.get("tests_ran"):
            ok = info.get("tests_ok")
            parts.append("тесты пройдены" if ok else "тесты не пройдены")
        if not parts:
            return "Проверено: реальных изменений файлов не было."
        return "Проверено инструментами: " + ", ".join(parts) + "."

    def _progress_summary(self) -> str:
        ctx = self.ctx
        parts: list[str] = []
        if ctx.created:
            parts.append("создано: " + ", ".join(ctx.created[:8]))
        if ctx.edited:
            parts.append("изменено: " + ", ".join(ctx.edited[:8]))
        if ctx.deleted:
            parts.append("удалено: " + ", ".join(ctx.deleted[:8]))
        if ctx.renamed:
            parts.append("переименовано: " + ", ".join(f"{a} → {b}" for a, b in ctx.renamed[:5]))
        if ctx.plan:
            parts.append("план: " + "; ".join(f"{i + 1}) {s}" for i, s in enumerate(ctx.plan[:8])))
        return "; ".join(parts)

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
        self._hide_code = not bool(_CODE_REQUEST_RE.search(question or ""))
        self._all_visible = ""
        self.exec_log = []
        self._fail_sigs = {}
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
        auto_plan = self._auto_subagent_plan(question)
        if auto_plan:
            names = ", ".join(role_title(role) for role, _ in auto_plan)
            self._emit(("status", "Автоматически запускаю субагентов: " + names))
            collected_blocks: list[str] = []
            for role, task in auto_plan:
                collected_blocks.append(self._execute({
                    "name": "subagent",
                    "args": {"role": role, "task": task, "context": str(question or "")[:1500]},
                }))
            messages.append({
                "role": "user",
                "content": (
                    "Результаты инструментов (автоматические субагенты уже собрали реальные данные "
                    "инструментами и передали их тебе):\n" + "\n\n".join(collected_blocks)
                ),
            })
        self._run_hook("SessionStart", {"prompt": question[:300], "root": str(ctx.root), "cwd": str(ctx.root)})

        final_text = ""
        steps = 0
        ok = False
        stop_reason = ""
        tool_rounds = 0
        tool_ok_total = 0
        no_progress = 0
        premature_nudges = 0
        no_tool_nudges = 0
        format_nudges = 0
        verify_attempts = 0
        verified = False
        verification_info: dict = {}
        verification_issues: list[str] = []
        action_task = bool(_ACTION_TASK_RE.search(question or "")) or bool(
            re.search(r"(?i)(?:ничего\s+не\s+сдела|не\s+сделал|переделай|запусти\s+субагент)", question or "")
        )
        try:
            step = 0
            while True:
                if self.cancel is not None and self.cancel.is_set():
                    self._stopped = True
                    stop_reason = "остановлено пользователем"
                    break
                if self.max_seconds and time.time() - started > self.max_seconds:
                    self._stopped = True
                    stop_reason = f"лимит времени {self.max_seconds} с"
                    op = self._op("plan", "≡", "Лимит времени — подвожу итог")
                    self._op_done(op, False, "Лимит времени", stop_reason)
                    break
                if self.max_steps and step >= self.max_steps:
                    self._stopped = True
                    stop_reason = f"достигнут лимит шагов ({self.max_steps})"
                    op = self._op("plan", "≡", "Лимит шагов — подвожу итог")
                    self._op_done(op, False, "Лимит шагов", stop_reason)
                    break
                step += 1
                steps = step
                think = self._op("think", "◈", "В размышлениях")

                def on_visible(chunk: str) -> None:
                    self._all_visible += chunk
                    self._emit(("delta", chunk))

                try:
                    raw = self._chat_full(messages, on_visible)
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
                    final_text = self._visible(raw or "")
                    if self._stopped or (self.cancel is not None and self.cancel.is_set()):
                        stop_reason = stop_reason or "остановлено пользователем"
                    break
                if calls:
                    tool_rounds += 1
                    messages.append({"role": "assistant", "content": raw})
                    results: list[str] = []
                    round_ok = 0
                    changed_before = len(ctx.changed)
                    repeated_fail = False
                    for call in calls:
                        if self.cancel is not None and self.cancel.is_set():
                            self._stopped = True
                            stop_reason = stop_reason or "остановлено пользователем"
                            break
                        results.append(self._execute(call))
                        ok_flag = self._last_tool[0]
                        try:
                            sig = json.dumps(
                                {"name": call.get("name"), "args": call.get("args")},
                                ensure_ascii=False, sort_keys=True, default=str,
                            )[:400]
                        except Exception:
                            sig = str(call.get("name"))
                        if ok_flag:
                            round_ok += 1
                            self._fail_sigs.pop(sig, None)
                        else:
                            self._fail_sigs[sig] = self._fail_sigs.get(sig, 0) + 1
                            if self._fail_sigs[sig] >= 3:
                                repeated_fail = True
                    tool_ok_total += round_ok
                    if self._stopped:
                        final_text = self._visible(self._all_visible)
                        break
                    if not final_text:
                        # Remember the latest visible text in case the next round fails.
                        final_text = self._visible(self._all_visible)
                    if round_ok or len(ctx.changed) > changed_before:
                        no_progress = 0
                    else:
                        no_progress += 1
                    if repeated_fail:
                        results.append(
                            "ВНИМАНИЕ: один и тот же вызов с ошибкой уже повторялся 3 раза. "
                            "Не повторяй его снова: прочитай текст ошибки, измени аргументы или выбери другой инструмент."
                        )
                    if not round_ok and no_progress >= 4:
                        self._stopped = True
                        stop_reason = "нет прогресса: 4 шага подряд без успешных действий"
                        op = self._op("plan", "≡", "Нет прогресса — подвожу итог")
                        self._op_done(op, False, "Нет прогресса", stop_reason)
                        break
                    results.append(
                        "Продолжай выполнение задачи. Если всё готово и проверено — дай итоговый отчёт "
                        "на языке пользователя без вызовов инструментов."
                    )
                    messages.append({"role": "user", "content": "Результаты инструментов:\n" + "\n\n".join(results)})
                    messages = self._compress(messages)
                    continue
                # No tool calls: the model wants to finish. Check it is real.
                visible = self._visible(raw)
                leaked_format = bool(
                    _TOOL_TAG_RE.search(raw or "")
                    or _RFL_SIGNAL_RE.search(raw or "")
                    or TOOL_PREFIX in (raw or "")
                    or "```tool" in (raw or "")
                )
                if leaked_format and format_nudges < 2:
                    format_nudges += 1
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({
                        "role": "user",
                        "content": (
                            "Не пиши вызов инструмента в чате, XML-тегами (<tool_call>, <rfl:parameter> "
                            "и подобными), обрывками name=\"...\" или блоком кода. Вызывай инструмент одной "
                            "строкой: @@TOOL {\"name\": \"имя\", \"args\": {...}}. "
                            "Если инструмент не нужен — ответь пользователю обычным текстом."
                        ),
                    })
                    continue
                if _looks_premature(visible) and premature_nudges < 2:
                    premature_nudges += 1
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({
                        "role": "user",
                        "content": (
                            "Ты остановился на объявлении намерения, но не выполнил задачу. Фразы «Запускаю», "
                            "«Сейчас сделаю», «Создам» не завершают задачу. Продолжи автономный цикл: вызови "
                            "нужные инструменты и проверь результат."
                        ),
                    })
                    continue
                fake_claim = bool(_FAKE_ACTION_RE.search(visible or ""))
                if (action_task or fake_claim or leaked_format) and not ctx.changed and tool_ok_total == 0:
                    if _looks_refusal(visible):
                        final_text = visible
                        ok = True
                        break
                    if no_tool_nudges < 1:
                        no_tool_nudges += 1
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({
                            "role": "user",
                            "content": (
                                "Задача требует действий, но ни одна операция инструментов не выполнена успешно. "
                                "Не сообщай о результате без реальных операций. Вызови инструменты (read_file, "
                                "write_file, edit_file, run_command...) или честно скажи, что не можешь выполнить."
                            ),
                        })
                        continue
                    ok = False
                    stop_reason = "задача не подтверждена действиями инструментов"
                    final_text = visible + (
                        "\n\nНе подтверждено: ни одна операция инструментов не выполнена успешно, "
                        "результат не проверен на диске."
                    )
                    break
                if ctx.changed or ctx.tests_ran:
                    ok_v, issues, vinfo = self._verify_changes() if self.verify else (True, [], {})
                    verification_info = vinfo
                    verification_issues = issues
                    if not ok_v and verify_attempts < 2:
                        verify_attempts += 1
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({
                            "role": "user",
                            "content": (
                                "Финальная проверка результата не пройдена:\n- " + "\n- ".join(issues) +
                                "\nИсправь проблемы инструментами и проверь снова. Не сообщай об успехе, пока проверка не пройдёт."
                            ),
                        })
                        continue
                    if not ok_v:
                        verified = False
                        final_text = visible + "\n\n✗ Проверка не пройдена: " + "; ".join(issues[:4])
                        ok = False
                        stop_reason = "проверка результата не пройдена"
                        break
                    verified = True
                    note = self._verification_note(vinfo)
                    final_text = (visible + "\n\n" + note) if visible else note
                    ok = True
                    break
                final_text = visible
                ok = True
                break
            if self._stopped and stop_reason:
                summary = self._progress_summary()
                note = f"Работа остановлена: {stop_reason}."
                if summary:
                    note += " Что сделано: " + summary + ". Что осталось: завершить задачу и проверить результат."
                if "остановлено пользователем" in stop_reason:
                    if self._all_visible.strip():
                        self._emit(("delta", "\n\n*Остановлено пользователем.*\n"))
                    final_text = final_text or self._visible(self._all_visible)
                else:
                    if final_text.strip():
                        final_text = final_text.rstrip() + "\n\n" + note
                    else:
                        final_text = note
                    self._emit(("delta", f"\n\n*{note}*\n"))
            elif not ok and stop_reason and not final_text.strip():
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
            final_text = self._visible(self._all_visible)
        return {
            "text": final_text,
            "steps": steps,
            "stopped": self._stopped,
            "ok": bool(ok and not self._stopped),
            "stop_reason": stop_reason,
            "verified": bool(verified),
            "verification": verification_info,
            "verification_issues": verification_issues,
            "log": list(self.exec_log),
            "tools": len(self.exec_log),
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
