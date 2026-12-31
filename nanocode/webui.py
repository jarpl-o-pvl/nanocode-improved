"""NanoCode web interface server (standard library only).

Serves the SPA in ``nanocode/web`` and exposes the existing NanoCode core:
free AI pool and streaming, file builder blocks, chat history stored in
``data_dir()/chats.json``, project workspace selection and real system info.
"""

from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import APP_NAME, __version__
from .ai import AIError, build_pool, provider_label, route_from_spec, stream_chat
from .builder import apply_blocks, build_system_prompt, describe_result, parse_blocks
from .config import Config, load_config, save_config
from .files import Workspace, WorkspaceError
from .modes import MODE_ORDER, MODES, detect_mode, mode_params, mode_prompt, mode_title
from .tui import SYSTEM_PROMPT, collect_system, estimate_tokens, load_chats, save_chats
from .utils import short
from .websearch import SearchError, search_web_checked

WEB_DIR = Path(__file__).resolve().parent / "web"

TOOLS: list[dict[str, str]] = [
    {"name": "Обзор файлов", "desc": "Просмотр папок на диске и выбор папки проекта", "status": "ready"},
    {"name": "Системный монитор", "desc": "Реальные показатели CPU, RAM и диска в реальном времени", "status": "ready"},
    {"name": "Чтение и анализ кода", "desc": "read_file частями, read_many, tree, glob, grep, symbols, project_map", "status": "ready"},
    {"name": "Файлы через ИИ", "desc": "write_file, edit_file, insert_lines, delete_lines, rename, copy, mkdir, delete + diff и резервные копии", "status": "ready"},
    {"name": "Терминал", "desc": "run_command, start_process, list_processes, stop_process; опасные команды — с подтверждением", "status": "ready"},
    {"name": "Тесты и проверка", "desc": "run_tests (отчёт и процент успешных), code_check, security_scan, дубликаты, циклы импортов", "status": "ready"},
    {"name": "Git и GitHub", "desc": "status, diff, log, commit, ветки, слияние, revert, PR, issues, push", "status": "ready"},
    {"name": "Субагенты", "desc": "Отдельные агенты (разработчик, тестировщик, аудитор, архитектор…) с реальными инструментами", "status": "ready"},
    {"name": "Память и навыки", "desc": "NANOCODE.md, история задач, Skills из проекта и GitHub", "status": "ready"},
    {"name": "MCP, хуки, плагины", "desc": "MCP-серверы (stdio и HTTP), события PreToolUse/PostToolUse/PostEdit, свои инструменты", "status": "ready"},
    {"name": "Веб и браузер", "desc": "web_search, web_fetch, браузер Playwright: клики, формы, скриншоты", "status": "ready"},
    {"name": "Контрольные точки", "desc": "Снимки проекта и откат изменений задачи (/checkpoint, /diff)", "status": "ready"},
    {"name": "История чатов", "desc": "Сохранение и загрузка переписки в chats.json", "status": "ready"},
]


class WebState:
    """Shared state for the web server threads."""

    def __init__(self, cfg: Config, workspace: str | None = None) -> None:
        self.cfg = cfg
        self.lock = threading.RLock()
        root = workspace or cfg.last_project or os.getcwd()
        if not os.path.isdir(root):
            root = os.getcwd()
        self.workspace = Workspace(root)
        self.chats, current = load_chats()
        self.current_id: str | None = None
        for chat in self.chats:
            if chat.get("id") == current:
                self.current_id = chat["id"]
        if self.current_id is None and self.chats:
            self.current_id = self.chats[-1]["id"]
        if self.current_id is None:
            self._new_chat()
            self._save()
        self.pool = None
        self.pool_error: str | None = None
        self.pool_state = "loading"
        self.gens: dict[str, dict[str, Any]] = {}
        self.active_chats: set[str] = set()
        self.ai_mode = self.cfg.ai_mode if self.cfg.ai_mode in MODES else "faster"
        self.changed_files: set[str] = set()
        self.context_window: int | None = None
        self._ctx_model: str | None = None
        self.current_gen: dict[str, Any] | None = None
        self.last_perf: dict[str, Any] = {"tokens_per_sec": None, "elapsed": None, "ops": 0}
        threading.Thread(target=self._discover_pool, daemon=True).start()

    # ------------------------------------------------------------ chats
    def _new_chat(self, title: str = "Новый чат") -> dict:
        cid = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:3]}"
        chat = {"id": cid, "title": title, "messages": [], "updated": time.time()}
        self.chats.append(chat)
        self.current_id = cid
        return chat

    @property
    def chat(self) -> dict:
        for c in self.chats:
            if c["id"] == self.current_id:
                return c
        if not self.chats:
            return self._new_chat()
        self.current_id = self.chats[-1]["id"]
        return self.chats[-1]

    def _save(self) -> None:
        with self.lock:
            self.chat["updated"] = time.time()
            if self.chat.get("title") in (None, "", "Новый чат"):
                for m in self.chat["messages"]:
                    if m.get("role") == "user" and m.get("content"):
                        self.chat["title"] = m["content"].strip().splitlines()[0][:60]
                        break
            save_chats(self.chats, self.current_id)

    # ------------------------------------------------------------- pool
    def _discover_pool(self) -> None:
        try:
            pool = build_pool(self.cfg)
            with self.lock:
                self.pool = pool
                self.pool_error = None
                self.pool_state = "online"
        except AIError as exc:
            with self.lock:
                self.pool_error = str(exc)
                self.pool_state = "offline"

    def refresh_pool(self) -> None:
        with self.lock:
            self.pool_state = "loading"
            self.pool_error = None
        threading.Thread(target=self._discover_pool, daemon=True).start()

    def model_routes(self) -> list[dict[str, str]]:
        seen: set[str] = set()
        routes: list[dict[str, str]] = []
        pool = self.pool
        bindings: list[Any] = []
        if pool is not None:
            bindings += [w.route for w in pool.workers]
            bindings += [route for route, _provider in pool.fallback]
        for route in bindings:
            if route.id in seen:
                continue
            seen.add(route.id)
            routes.append(
                {
                    "spec": route.id,
                    "provider": route.provider,
                    "provider_label": provider_label(route.provider),
                    "model": route.model,
                }
            )
        selected = self.cfg.selected_model
        if selected and selected not in seen:
            route = route_from_spec(self.cfg, selected)
            routes.insert(
                0,
                {
                    "spec": selected,
                    "provider": route.provider,
                    "provider_label": provider_label(route.provider),
                    "model": route.model,
                },
            )
        return routes

    def active_model(self) -> dict[str, str]:
        spec = self.cfg.selected_model
        if spec:
            route = route_from_spec(self.cfg, spec)
            return {
                "mode": "manual",
                "spec": spec,
                "provider": route.provider,
                "provider_label": provider_label(route.provider),
                "model": route.model,
            }
        with self.lock:
            pool = self.pool
            state = self.pool_state
        if pool is not None:
            route = pool.workers[0].route
            return {
                "mode": "auto",
                "spec": route.id,
                "provider": route.provider,
                "provider_label": provider_label(route.provider),
                "model": route.model,
            }
        return {
            "mode": "auto",
            "spec": "",
            "provider": "",
            "provider_label": "N/A" if state != "loading" else "Проверка…",
            "model": "N/A" if state != "loading" else "Проверка…",
        }

    # ------------------------------------------------------ panel / stats
    def set_mode(self, mode: str) -> bool:
        if mode not in MODES:
            return False
        with self.lock:
            self.ai_mode = mode
            self.cfg.ai_mode = mode
        try:
            save_config(self.cfg)
        except Exception:
            pass
        return True

    def project_stats(self) -> tuple[int, int]:
        """Real file count of the workspace and files changed by the AI."""
        root = self.workspace.root
        count = 0
        skip = {".git", "node_modules", "__pycache__", ".venv", "venv"}
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith(".")]
                count += len(filenames)
                if count >= 5000:
                    break
        except OSError:
            pass
        with self.lock:
            changed = len(self.changed_files)
        return count, changed

    def tokens_used(self) -> int:
        """Estimate of the tokens in the current dialog (1 token ~ 4 chars)."""
        with self.lock:
            messages = list(self.chat["messages"])
        total = 0
        for m in messages:
            total += estimate_tokens(m.get("content", ""))
        return total

    def _ensure_context_window(self, model: dict) -> None:
        model_id = str(model.get("model") or "")
        if not model_id or model_id in ("N/A", "Проверка…") or "/" not in model_id:
            return
        if self._ctx_model == model_id:
            return
        self._ctx_model = model_id
        threading.Thread(target=self._fetch_context_window, args=(model_id,), daemon=True).start()

    def _fetch_context_window(self, model_id: str) -> None:
        """Ask the OpenRouter model list for the real context length."""
        try:
            url = self.cfg.openrouter_base.rstrip("/") + "/models"
            req = urllib.request.Request(
                url, headers={"User-Agent": f"{APP_NAME}/{__version__}", "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read(3_000_000).decode("utf-8", "replace"))
            for item in data.get("data", []):
                if isinstance(item, dict) and item.get("id") == model_id:
                    ctx = item.get("context_length")
                    if isinstance(ctx, (int, float)) and ctx > 0:
                        with self.lock:
                            self.context_window = int(ctx)
                        break
        except Exception:
            pass

    def panel_payload(self, info: dict) -> dict:
        self._ensure_context_window(self.active_model())
        with self.lock:
            model = self.active_model()
            state = self.pool_state
            mode = self.ai_mode
            ctx = self.context_window
            gen = dict(self.current_gen) if self.current_gen else None
            last = dict(self.last_perf)
            used = self.tokens_used()
            changed = len(self.changed_files)
        files_count, changed = self.project_stats()
        if gen:
            elapsed = max(0.0, time.perf_counter() - float(gen.get("started", time.perf_counter())))
            tokens = int(gen.get("tokens", 0))
            tps = round(tokens / elapsed, 1) if elapsed >= 0.8 and tokens > 0 else None
            ops = int(gen.get("ops", 0))
            active = True
        else:
            elapsed = last.get("elapsed")
            tps = last.get("tokens_per_sec")
            ops = int(last.get("ops", 0) or 0)
            active = False
        tokens_left = max(0, ctx - used) if ctx else None
        percent = min(100, round(used / ctx * 100)) if ctx else None
        return {
            "model": {
                **model,
                "mode": mode,
                "mode_title": mode_title(mode),
                "status": state,
                "generating": active,
            },
            "tokens": {
                "used": used,
                "context": ctx,
                "left": tokens_left,
                "percent": percent,
                "estimated": True,
            },
            "performance": {
                "tokens_per_sec": tps,
                "elapsed": round(elapsed, 1) if elapsed is not None else None,
                "ops": ops,
                "active": active,
            },
            "project": {
                "name": self.workspace.root.name or str(self.workspace.root),
                "path": str(self.workspace.root),
                "files": files_count,
                "changed": changed,
            },
            "modes": [
                {"key": key, "title": MODES[key]["title"], "icon": MODES[key]["icon"], "tagline": MODES[key]["tagline"]}
                for key in MODE_ORDER
            ],
        }

    # ------------------------------------------------------------ state
    def snapshot(self) -> dict:
        with self.lock:
            chat = self.chat
            messages = [
                {
                    "role": m.get("role"),
                    "content": m.get("content", ""),
                    "time": m.get("time"),
                    **({"stopped": True} if m.get("stopped") else {}),
                }
                for m in chat["messages"]
                if m.get("role") in ("user", "assistant")
            ]
            return {
                "project": str(self.workspace.root),
                "home": str(Path.home()),
                "version": __version__,
                "chat": {"id": chat["id"], "title": chat.get("title", ""), "messages": messages},
                "model": self.active_model(),
                "pool": {
                    "state": self.pool_state,
                    "error": self.pool_error,
                    "models_count": len(self.model_routes()),
                    "tools_count": len(TOOLS),
                    "notes": list(self.pool.discovery_notes) if self.pool else [],
                },
                "generating": bool(self.active_chats),
                "mode": self.ai_mode,
            }

    def system_payload(self) -> dict:
        info = collect_system(str(self.workspace.root))
        with self.lock:
            model = self.active_model()
            state = self.pool_state
        return {
            "info": info,
            "tools_count": len(TOOLS),
            "models_count": len(self.model_routes()),
            "model": model,
            "pool_state": state,
            "panel": self.panel_payload(info),
        }

    # ------------------------------------------------------- generation
    def generate(self, chat_id: str | None, text: str, gen_id: str | None, emit) -> None:
        """Run one chat turn and push SSE events through ``emit``.

        Every Thinking branch comes from a real step: opening the workspace,
        studying the project tree, resolving the model route, streaming the
        answer, writing files (with real per-file events), reading files back
        and checking the result on disk.
        """
        gen_id = gen_id or uuid.uuid4().hex
        started = time.perf_counter()
        with self.lock:
            chat = self.chat
            if chat_id and chat_id != chat["id"]:
                for item in self.chats:
                    if item.get("id") == chat_id:
                        chat = item
                        break
            if chat["id"] in self.active_chats:
                emit({"type": "error", "message": "Генерация уже идёт. Дождитесь ответа или нажмите «Остановить»."})
                return
            cancel = threading.Event()
            gen = {
                "cancel": cancel,
                "resp": None,
                "chat_id": chat["id"],
                "gen_id": gen_id,
                "started": started,
                "tokens": 0,
                "ops": 0,
            }
            self.gens[gen_id] = gen
            self.active_chats.add(chat["id"])
            self.current_gen = {"started": started, "tokens": 0, "ops": 0}
            user_msg = {"role": "user", "content": text, "time": time.time()}
            chat["messages"].append(user_msg)
            assistant = {"role": "assistant", "content": "", "time": time.time()}
            chat["messages"].append(assistant)
            self.current_id = chat["id"]
        self._save()

        branches: list[dict[str, str]] = []
        emit_lock = threading.Lock()

        def safe_emit(event: dict) -> None:
            with emit_lock:
                try:
                    emit(event)
                except Exception:
                    pass

        def done_ops() -> int:
            return sum(1 for b in branches if b["status"] in ("done", "error", "stopped"))

        def push_stats() -> None:
            elapsed = time.perf_counter() - started
            tps = round(gen["tokens"] / elapsed, 1) if elapsed >= 0.8 and gen["tokens"] else None
            with self.lock:
                if self.current_gen is not None:
                    self.current_gen["ops"] = done_ops()
                self.last_perf = {"tokens_per_sec": tps, "elapsed": round(elapsed, 1), "ops": done_ops()}
            safe_emit(
                {
                    "type": "stats",
                    "tokens": gen["tokens"],
                    "tokens_per_sec": tps,
                    "elapsed": round(elapsed, 1),
                    "ops": done_ops(),
                    "active": True,
                }
            )

        def phase(bid: str, title: str, status: str) -> None:
            for b in branches:
                if b["id"] == bid:
                    b["title"] = title
                    b["status"] = status
                    break
            else:
                branches.append({"id": bid, "title": title, "status": status})
            safe_emit({"type": "phase", "branches": [dict(b) for b in branches]})
            push_stats()

        def notice(message: str) -> None:
            safe_emit({"type": "notice", "text": message})

        completed = False
        stopped = False
        summary = ""
        error_text: str | None = None
        route = None
        applied_total: dict[str, Any] = {"files": [], "deleted": [], "errors": [], "reads": []}
        try:
            # 1. Real workspace check: the working directory must exist.
            phase("dir", "Открываю рабочую директорию", "active")
            root = self.workspace.root
            if not root.is_dir():
                raise AIError(f"Рабочая папка не найдена: {root}")
            phase("dir", "Открыл рабочую директорию", "done")

            # 2. Real request analysis: clean text and prepare the turn.
            phase("analysis", "Анализирую запрос", "active")
            question = (text or "").strip()
            if not question:
                raise AIError("Пустой запрос.")
            recommended = detect_mode(question)
            if recommended and recommended != self.ai_mode:
                self.set_mode(recommended)
                safe_emit(
                    {
                        "type": "mode",
                        "mode": recommended,
                        "title": mode_title(recommended),
                        "icon": MODES[recommended]["icon"],
                    }
                )
                notice(f"Режим переключён: {mode_title(recommended)}")
            mode_key = self.ai_mode
            phase("analysis", "Проанализировал запрос", "done")

            # 3. Real context study: read workspace tree and chat history.
            phase("context", "Изучаю структуру проекта", "active")
            try:
                tree_files = self.workspace.list_tree(max_depth=2)
            except Exception:
                tree_files = []
            messages: list[dict[str, str]] = [
                {
                    "role": "system",
                    "content": build_system_prompt(
                        self.workspace, SYSTEM_PROMPT + "\n" + mode_prompt(mode_key)
                    ),
                }
            ]
            with self.lock:
                history = [m for m in chat["messages"][:-1]]
            for m in history:
                if m.get("error"):
                    continue
                if m.get("role") in ("user", "assistant") and m.get("content"):
                    messages.append({"role": m["role"], "content": m["content"]})
            phase("context", f"Изучил структуру проекта · файлов: {len(tree_files)}", "done")

            # Optional real web search with the /search command.
            search_query = question[8:].strip() if question.lower().startswith("/search ") else ""
            if search_query:
                phase("search", "Ищу в интернете", "active")
                try:
                    results = search_web_checked(
                        search_query,
                        max_results=10,
                        provider=self.cfg.search_provider,
                        timeout=self.cfg.search_timeout,
                    )
                    if results:
                        ctx = "\n".join(
                            f"- {r['title']}: {r['snippet']} ({r['url']})" for r in results
                        )
                        messages.append({"role": "system", "content": "Результаты веб-поиска:\n" + ctx})
                        notice(f"Найдено источников: {len(results)}")
                        phase("search", f"Нашёл источники: {len(results)}", "done")
                    else:
                        messages.append({"role": "system", "content": "Веб-поиск не дал результатов."})
                        phase("search", "Веб-поиск не дал результатов", "done")
                except SearchError as exc:
                    messages.append(
                        {"role": "system", "content": f"Веб-поиск недоступен: {exc}. Скажи пользователю об ошибке."}
                    )
                    phase("search", f"Поиск недоступен: {short(str(exc), 40)}", "error")
                    notice(f"Поиск недоступен: {exc}")

            if cancel.is_set():
                stopped = True
                phase("generate", "Генерация остановлена", "stopped")
                with self.lock:
                    assistant["stopped"] = True
                completed = True
                raise StopIteration

            # 4. Real planning: resolve the model route.
            phase("plan", "Планирую решение", "active")
            if not self.cfg.selected_model:
                deadline = time.time() + 8.0
                while time.time() < deadline and not cancel.is_set():
                    with self.lock:
                        if self.pool is not None or self.pool_state == "offline":
                            break
                    time.sleep(0.1)
                with self.lock:
                    pool = self.pool
                    pool_error = self.pool_error
                if pool is None:
                    raise AIError(
                        pool_error
                        or "Нет доступных моделей ИИ. Проверьте сеть или выберите модель в панели Models."
                    )
                route = pool.workers[0].route
            else:
                route = route_from_spec(self.cfg, self.cfg.selected_model)
            phase("plan", "Подготовил план решения", "done")
            safe_emit({"type": "route", "provider": provider_label(route.provider), "model": route.model})

            # 5. Real generation with streaming, up to three file rounds.
            temperature, max_tokens = mode_params(mode_key)
            active_branch = "generate"
            phase(active_branch, "Генерирую ответ", "active")
            accum = {"text": ""}
            full_so_far = ""
            last_stats = [time.perf_counter()]

            def on_delta(chunk: str) -> None:
                accum["text"] += chunk
                with self.lock:
                    assistant["content"] = full_so_far + accum["text"]
                full_chars = len(full_so_far) + len(accum["text"])
                tokens = max(0, full_chars // 4)
                gen["tokens"] = tokens
                with self.lock:
                    if self.current_gen is not None:
                        self.current_gen["tokens"] = tokens
                safe_emit({"type": "delta", "text": chunk})
                now = time.perf_counter()
                if now - last_stats[0] >= 0.35:
                    last_stats[0] = now
                    push_stats()

            def on_resp(resp) -> None:
                gen["resp"] = resp

            for round_no in range(3):
                accum["text"] = ""
                text_part, stopped = stream_chat(
                    self.cfg,
                    route,
                    messages,
                    on_delta,
                    cancel,
                    on_response=on_resp,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    on_wait=lambda sec: notice(f"Лимит бесплатного ИИ: жду {int(sec)} с…"),
                    on_notice=notice,
                )
                full_so_far += text_part
                tokens = max(gen["tokens"], len(text_part) // 4)
                gen["tokens"] = tokens
                with self.lock:
                    assistant["content"] = full_so_far
                    if self.current_gen is not None:
                        self.current_gen["tokens"] = tokens
                if stopped or cancel.is_set():
                    break
                phase(active_branch, "Сгенерировал ответ" if round_no == 0 else "Доработал ответ", "done")

                # 6. Real file actions from FILE / DELETE / READ blocks.
                blocks = ("=== FILE:" in text_part) or ("=== DELETE:" in text_part)
                parsed = parse_blocks(text_part)
                block_paths = list(dict.fromkeys(
                    path for kind, path, _ in parsed if kind in ("file", "file64") and path
                ))
                delete_paths = list(dict.fromkeys(
                    path for kind, path, _ in parsed if kind == "delete" and path
                ))
                if blocks or block_paths or delete_paths:
                    phase("apply", "Применяю изменения файлов", "active")
                file_items: list[dict[str, Any]] = [
                    {"path": path, "status": "pending", "error": ""} for path in block_paths
                ]
                files_lock = threading.Lock()
                files_done_flag = {"done": False}

                def emit_files() -> None:
                    if not file_items and not delete_paths:
                        return
                    safe_emit(
                        {
                            "type": "files",
                            "files": [dict(item) for item in file_items],
                            "deletes": list(delete_paths),
                            "done": files_done_flag["done"],
                        }
                    )

                def on_file_event(kind: str, path: str, message: str) -> None:
                    with files_lock:
                        for item in file_items:
                            if item["path"] == path:
                                if kind == "start":
                                    item["status"] = "active"
                                elif kind == "done":
                                    item["status"] = "done"
                                elif kind == "error":
                                    item["status"] = "error"
                                    item["error"] = message
                                break
                        emit_files()
                    if kind == "done":
                        with self.lock:
                            self.changed_files.add(path)
                    elif kind == "error":
                        notice(f"Ошибка файла {path}: {message}")

                if file_items or delete_paths:
                    emit_files()
                applied = apply_blocks(
                    self.workspace, text_part, on_event=on_file_event if block_paths else None
                )
                files = applied["files"]
                deleted = applied["deleted"]
                errors = applied["errors"]
                reads = applied["reads"]
                with self.lock:
                    for path in files:
                        self.changed_files.add(path)
                    for path in deleted:
                        self.changed_files.discard(path)
                for key in ("files", "deleted", "errors", "reads"):
                    applied_total[key].extend(applied[key])
                if file_items or delete_paths:
                    files_done_flag["done"] = True
                    for item in file_items:
                        if item["status"] in ("pending", "active"):
                            # apply_blocks cancelled the write: mark it honestly.
                            if errors:
                                item["status"] = "error"
                                item["error"] = errors[0]
                            else:
                                item["status"] = "done"
                    with files_lock:
                        emit_files()
                    if errors:
                        phase("apply", f"Изменения файлов: ошибок {len(errors)}", "error")
                    else:
                        parts = []
                        if files:
                            parts.append(f"создано {len(files)}")
                        if deleted:
                            parts.append(f"удалено {len(deleted)}")
                        phase("apply", "Файлы обновлены" + (f" · {', '.join(parts)}" if parts else ""), "done")
                    summary = describe_result({"files": files, "deleted": deleted, "errors": errors}) or summary
                    if summary:
                        notice(summary)
                if not reads or round_no >= 2:
                    break
                # AI asked to read files: real second round.
                phase("read", "Читаю файлы проекта", "active")
                phase("read", f"Прочитал файлов: {len(reads)}", "done")
                messages.append({"role": "assistant", "content": text_part})
                contents = "\n\n".join(f"=== {item['path']} ===\n{item['content']}" for item in reads)
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Содержимое запрошенных файлов:\n"
                            + contents
                            + "\nТеперь верни изменённые файлы блоками === FILE: путь ===."
                        ),
                    }
                )
                full_so_far += "\n\n"
                with self.lock:
                    assistant["content"] = full_so_far
                safe_emit({"type": "delta", "text": "\n\n"})
                active_branch = f"generate-{round_no + 2}"
                phase(active_branch, "Дорабатываю результат", "active")

            if stopped or cancel.is_set():
                stopped = True
                phase(active_branch, "Генерация остановлена", "stopped")
                phase("finish", "Остановлено пользователем", "stopped")
                with self.lock:
                    assistant["content"] = full_so_far
                    assistant["stopped"] = True
            else:
                # 7. Real result check: files exist on disk, answer is not empty.
                phase("verify", "Проверяю результат", "active")
                created = list(dict.fromkeys(applied_total["files"]))
                if created:
                    missing = []
                    for rel in created:
                        try:
                            ok = self.workspace.resolve(rel).is_file()
                        except Exception:
                            ok = False
                        if not ok:
                            missing.append(rel)
                    if missing:
                        phase("verify", f"Проверил результат · нет файлов: {len(missing)}", "error")
                    else:
                        phase("verify", f"Проверил результат · файлов на диске: {len(created)}", "done")
                else:
                    has_text = bool((full_so_far or "").strip())
                    phase("verify", "Проверил результат" if has_text else "Пустой ответ", "done" if has_text else "error")
                phase("finish", "Задача завершена", "done")
            completed = True
        except StopIteration:
            pass
        except AIError as exc:
            error_text = str(exc)
        except Exception as exc:  # keep the chat usable after a crash
            error_text = f"Непредвиденная ошибка: {short(exc, 160)}"
        finally:
            elapsed = time.perf_counter() - started
            with self.lock:
                self.active_chats.discard(gen["chat_id"])
                self.gens.pop(gen_id, None)
                self.current_gen = None
                if error_text:
                    for b in branches:
                        if b["status"] == "active":
                            b["status"] = "error"
                    branches.append(
                        {"id": "error", "title": f"Ошибка: {short(error_text, 60)}", "status": "error"}
                    )
                elif not stopped:
                    for b in branches:
                        if b["status"] == "active":
                            b["status"] = "done"
                self.last_perf = {
                    "tokens_per_sec": round(gen["tokens"] / elapsed, 1) if elapsed >= 0.8 and gen["tokens"] else None,
                    "elapsed": round(elapsed, 1),
                    "ops": done_ops(),
                }
                if not completed and assistant["content"] == "":
                    # Keep the history clean when nothing was generated.
                    try:
                        chat["messages"].remove(assistant)
                    except ValueError:
                        pass
            self._save()

        if error_text:
            safe_emit({"type": "phase", "branches": [dict(b) for b in branches]})
            safe_emit(
                {
                    "type": "done",
                    "ok": False,
                    "chat_id": gen["chat_id"],
                    "stopped": stopped,
                    "error": error_text,
                    "stats": dict(self.last_perf),
                }
            )
            return
        safe_emit({"type": "phase", "branches": [dict(b) for b in branches]})
        safe_emit(
            {
                "type": "done",
                "ok": True,
                "chat_id": gen["chat_id"],
                "stopped": stopped,
                "summary": summary,
                "content": assistant["content"],
                "stats": dict(self.last_perf),
                "route": {
                    "provider": provider_label(route.provider),
                    "model": route.model,
                },
            }
        )

    def stop(self, gen_id: str | None) -> bool:
        with self.lock:
            if gen_id:
                targets = [self.gens[gen_id]] if gen_id in self.gens else []
            else:
                targets = list(self.gens.values())
        for gen in targets:
            gen["cancel"].set()
            resp = gen.get("resp")
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
        return bool(targets)


class WebHandler(BaseHTTPRequestHandler):
    server_version = f"NanoCode/{__version__}"
    protocol_version = "HTTP/1.1"

    @property
    def state(self) -> WebState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
        if os.environ.get("NANOCODE_WEB_LOG"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------ helpers
    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > 2_000_000:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------- routes
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        try:
            if route == "/api/state":
                self._json(self.state.snapshot())
                return
            if route == "/api/system":
                self._json(self.state.system_payload())
                return
            if route == "/api/models":
                if query.get("refresh"):
                    self.state.refresh_pool()
                with self.state.lock:
                    pool = self.state.pool
                    state = self.state.pool_state
                    error = self.state.pool_error
                    notes = list(pool.discovery_notes) if pool else []
                    routes = self.state.model_routes()
                    active = self.state.active_model()
                self._json(
                    {
                        "state": state,
                        "error": error,
                        "notes": notes,
                        "routes": routes,
                        "active": active,
                        "selected": self.state.cfg.selected_model,
                    }
                )
                return
            if route == "/api/tools":
                self._json({"tools": TOOLS, "count": len(TOOLS)})
                return
            if route == "/api/browse":
                self._browse((query.get("path") or [""])[0])
                return
            self._static(route)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            try:
                self._error(f"Ошибка сервера: {short(exc, 160)}", 500)
            except Exception:
                pass

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            if route == "/api/chat":
                data = self._read_json()
                self._chat(data)
                return
            if route == "/api/stop":
                data = self._read_json()
                stopped = self.state.stop(data.get("gen_id"))
                self._json({"ok": True, "stopped": stopped})
                return
            if route == "/api/model":
                data = self._read_json()
                spec = str(data.get("spec") or "").strip()
                if spec and spec != "auto":
                    route_obj = route_from_spec(self.state.cfg, spec)
                    if not route_obj.model:
                        self._error("Неверная модель.")
                        return
                    self.state.cfg.selected_model = spec
                else:
                    self.state.cfg.selected_model = ""
                try:
                    save_config(self.state.cfg)
                except Exception as exc:
                    self._error(f"Не удалось сохранить настройки: {short(exc, 120)}")
                    return
                self._json({"ok": True, "model": self.state.active_model()})
                return
            if route == "/api/mode":
                data = self._read_json()
                mode = str(data.get("mode") or "").strip().lower()
                if not self.state.set_mode(mode):
                    self._error("Неизвестный режим.")
                    return
                self._json(
                    {
                        "ok": True,
                        "mode": mode,
                        "title": mode_title(mode),
                        "icon": MODES[mode]["icon"],
                        "panel": self.state.panel_payload(collect_system(str(self.state.workspace.root))),
                    }
                )
                return
            if route == "/api/project":
                data = self._read_json()
                path = str(data.get("path") or "").strip()
                if not path:
                    self._error("Укажите путь к папке.")
                    return
                try:
                    ws = Workspace(path)
                except WorkspaceError as exc:
                    self._error(str(exc))
                    return
                self.state.workspace = ws
                self.state.cfg.last_project = str(ws.root)
                try:
                    save_config(self.state.cfg)
                except Exception:
                    pass
                self._json({"ok": True, "project": str(ws.root), "system": self.state.system_payload()})
                return
            self._error("Неизвестный запрос.", 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            try:
                self._error(f"Ошибка сервера: {short(exc, 160)}", 500)
            except Exception:
                pass

    # -------------------------------------------------------------- chat
    def _chat(self, data: dict) -> None:
        text = str(data.get("text") or "").strip()
        chat_id = data.get("chat_id")
        gen_id = str(data.get("gen_id") or uuid.uuid4().hex)
        if not text:
            self._error("Пустое сообщение.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(event: dict) -> None:
            payload = "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            try:
                self.wfile.write(payload.encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.state.stop(gen_id)

        emit({"type": "start", "gen_id": gen_id, "message": {"role": "assistant", "time": time.time()}})
        self.state.generate(
            chat_id if isinstance(chat_id, str) else None,
            text,
            gen_id,
            emit,
        )

    # ------------------------------------------------------------ browse
    def _browse(self, raw_path: str) -> None:
        target = raw_path.strip() or str(self.state.workspace.root)
        if target in ("~", "~/") or target.startswith("~/"):
            target = os.path.expanduser(target)
        try:
            path = Path(target).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            self._error(f"Неверный путь: {short(exc, 120)}")
            return
        if not path.is_dir():
            self._error("Папка не найдена.")
            return
        dirs: list[dict[str, str]] = []
        files: list[dict[str, str]] = []
        try:
            entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            self._error(f"Нет доступа к папке: {short(exc, 120)}", 403)
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    dirs.append({"name": entry.name, "path": str(entry)})
                else:
                    files.append({"name": entry.name})
            except OSError:
                continue
        parent = str(path.parent) if path.parent != path else ""
        self._json(
            {
                "path": str(path),
                "parent": parent,
                "dirs": dirs[:400],
                "files": files[:60],
            }
        )

    # ------------------------------------------------------------ static
    def _static(self, route: str) -> None:
        rel = route.lstrip("/") or "index.html"
        if rel.startswith("api/"):
            self._error("Неизвестный запрос.", 404)
            return
        try:
            target = (WEB_DIR / rel).resolve()
            target.relative_to(WEB_DIR)
        except (ValueError, OSError):
            self._error("Файл не найден.", 404)
            return
        if not target.is_file():
            self._error("Файл не найден.", 404)
            return
        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix in (".html", ".css", ".js") and ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)


class NanoWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: WebState) -> None:
        self.state = state
        super().__init__(address, WebHandler)


def make_server(
    cfg: Config | None = None,
    workspace: str | None = None,
    host: str = "127.0.0.1",
    port: int = 3000,
) -> NanoWebServer:
    state = WebState(cfg or load_config(), workspace)
    return NanoWebServer((host, port), state)


def run_web(
    cfg: Config | None = None,
    workspace: str | None = None,
    host: str = "127.0.0.1",
    port: int = 3000,
) -> int:
    try:
        server = make_server(cfg, workspace, host, port)
    except OSError as exc:
        print(f"Не удалось запустить сервер на {host}:{port}: {exc}")
        return 1
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    print(f"NanoCode UI: http://{shown_host}:{port}")
    print(f"Папка проекта: {server.state.workspace.root}")
    print("Остановить сервер: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()
    return 0


__all__ = ["NanoWebServer", "TOOLS", "WebHandler", "WebState", "make_server", "run_web"]
