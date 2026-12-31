"""NanoCode full-screen terminal UI (curses, standard library only).

Two vertical panes: a 75% chat area with a large multiline input panel and a
25% live system/model sidebar. Everything shown is real data or N/A.
"""

from __future__ import annotations

import curses
import json
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

from . import APP_NAME, __version__
from .ai import AIError, AIPool, build_pool, provider_label, route_from_spec, stream_chat
from .builder import (
    StreamFileFilter,
    apply_blocks,
    build_system_prompt,
    describe_result,
    edit_file_content,
    generate_file_content,
    parse_blocks,
)
from .config import THEME_NAMES, Config, data_dir, load_config, save_config
from .download import DownloadError, download_file, human_size
from .modes import (
    MODE_ORDER,
    MODES,
    WHAT_TO_DO_OPTIONS,
    detect_mode,
    looks_like_install,
    mode_label,
    mode_params,
    mode_prompt,
    mode_title,
)
from .files import Workspace, WorkspaceError
from .github import GitHubClient, GitHubError, collect_workspace_files
from .installer import Installer
from .mascot import CAT_FRAMES, CAT_STATES
from .websearch import SearchError, search_web_checked
from .ui import system_status
from .utils import short, shell_for_command

GREETINGS = (
    "Привет! Что создадим сегодня?",
    "Рад видеть. С чего начнём?",
    "Готов помочь. Опишите задачу.",
    "Здравствуйте! Чем займёмся?",
    "На связи. Какую задачу решаем?",
    "Снова вместе. Что будем делать?",
    "Приветствую. Расскажите, что нужно.",
    "Добро пожаловать. Начнём работу?",
    "NanoCode на месте. Ваш ход.",
    "Что исследуем сегодня?",
    "Жду задачу. Можно писать код.",
    "Отличный день для новых идей.",
    "Помогу с кодом, файлами и поиском.",
    "Готов к работе. Слушаю вас.",
    "Расскажите о проекте — начнём.",
    "Есть вопрос? Разберёмся вместе.",
    "Чем могу быть полезен?",
    "Новый день, новые задачи. Поехали.",
    "Ваш терминальный помощник готов.",
    "Опишите цель — найду путь.",
    "С удовольствием помогу. Что дальше?",
    "Здесь и готов помочь.",
    "Начнём с малого? Или сразу к делу?",
    "Интересно, что вы придумали.",
    "Тихо, быстро, по делу.",
    "Покажите задачу — покажу решение.",
    "Сегодня свернём горы?",
    "Слушаю внимательно.",
    "Готов писать, искать и проверять.",
    "Продолжим с того места, где остановились.",
    "Рад вашему возвращению.",
    "Новая сессия — чистый лист.",
    "Что обсудим?",
    "Помогу разобраться с кодом.",
    "Всё под контролем. Что нужно?",
    "На старте. Дайте направление.",
    "Есть идея? Воплотим.",
    "Работаем. Я рядом.",
    "Привет! Начнём продуктивно.",
    "Задача есть? Приступаем.",
    "Удобного дня. Чем займёмся?",
    "Я готов, а вы?",
    "Сфокусируемся на главном.",
    "Диалог открыт. Пишите.",
    "Помощь на расстоянии вытянутой руки.",
    "Что-то новое или знакомое?",
    "Приветствую в рабочем пространстве.",
)

SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

THEMES = {
    "nano": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "accent": curses.COLOR_CYAN,
        "dim": curses.COLOR_BLUE,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_MAGENTA,
    },
    "light": {
        "bg": curses.COLOR_WHITE,
        "fg": curses.COLOR_BLACK,
        "accent": curses.COLOR_BLUE,
        "dim": curses.COLOR_MAGENTA,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_MAGENTA,
    },
    "amber": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "accent": curses.COLOR_YELLOW,
        "dim": curses.COLOR_RED,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_MAGENTA,
    },
    "ocean": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_CYAN,
        "accent": curses.COLOR_CYAN,
        "dim": curses.COLOR_BLUE,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_WHITE,
    },
    "matrix": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_GREEN,
        "accent": curses.COLOR_GREEN,
        "dim": curses.COLOR_GREEN,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_CYAN,
    },
    "sunset": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "accent": curses.COLOR_MAGENTA,
        "dim": curses.COLOR_RED,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_YELLOW,
    },
    "violet": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_MAGENTA,
        "accent": curses.COLOR_MAGENTA,
        "dim": curses.COLOR_BLUE,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_CYAN,
    },
    "nord": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "accent": curses.COLOR_BLUE,
        "dim": curses.COLOR_CYAN,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_MAGENTA,
    },
    "crimson": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_RED,
        "accent": curses.COLOR_RED,
        "dim": curses.COLOR_MAGENTA,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_MAGENTA,
    },
    "mono": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_WHITE,
        "accent": curses.COLOR_WHITE,
        "dim": curses.COLOR_WHITE,
        "ok": curses.COLOR_WHITE,
        "warn": curses.COLOR_WHITE,
        "err": curses.COLOR_WHITE,
        "special": curses.COLOR_WHITE,
    },
    "solar": {
        "bg": curses.COLOR_BLACK,
        "fg": curses.COLOR_YELLOW,
        "accent": curses.COLOR_YELLOW,
        "dim": curses.COLOR_GREEN,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_CYAN,
    },
    "paper": {
        "bg": curses.COLOR_WHITE,
        "fg": curses.COLOR_BLACK,
        "accent": curses.COLOR_MAGENTA,
        "dim": curses.COLOR_BLUE,
        "ok": curses.COLOR_GREEN,
        "warn": curses.COLOR_YELLOW,
        "err": curses.COLOR_RED,
        "special": curses.COLOR_RED,
    },
}

THEME_ORDER = list(THEME_NAMES)
THEME_LABELS = {
    "nano": "Nano — чёрный фон, циановый акцент",
    "light": "Light — светлая тема",
    "amber": "Amber — чёрный фон, янтарный текст",
    "ocean": "Ocean — океан, циан и синий",
    "matrix": "Matrix — зелёный терминал",
    "sunset": "Sunset — закат, розовый и жёлтый",
    "violet": "Violet — фиолетовый неон",
    "nord": "Nord — сдержанный синий",
    "crimson": "Crimson — тёмно-красный",
    "mono": "Mono — монохромный",
    "solar": "Solar — солнечный жёлтый",
    "paper": "Paper — светлая бумага",
}

SYSTEM_PROMPT = """
Ты — NanoCode, ИИ-помощник и разработчик в терминале.
Отвечай на языке пользователя, кратко и по делу. Используй Markdown и блоки кода ```.
У тебя есть доступ к папке проекта: можно читать, создавать, изменять и удалять файлы.
Правила работы с файлами и инструментами описаны ниже. Если пользователь просит создать игру,
сайт, скрипт или программу обычными словами — создай все нужные файлы сам.
Ты автономный агент: инструменты вызываются строкой @@TOOL {"name":"имя","args":{...}}
(или блоками === FILE: путь === ... === END FILE ===). Реально читай файлы, запускай команды,
тестируй, исправляй ошибки и проверяй результат. Не утверждай, что выполнил действие, если его не было.
Команды пользователя: /tools, /read, /ls, /find, /build, /create, /edit, /mv, /rm, /run, /test,
/search, /pkg, /gh, /skills, /mcp, /hooks, /memory, /checkpoint, /diff.
"""

DANGEROUS = (
    "rm -rf /", "rm -rf /*", "mkfs", "dd if=", "dd of=/dev", "shutdown", "reboot",
    "poweroff", "halt", ":(){", "> /dev/sd", "chmod -R 777 /", "mv / ",
)

_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+_.-]{0,40}$")
_PIP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,79}$")
_NPM_RE = re.compile(r"^(@[a-z0-9][a-z0-9._-]{0,40}/)?[a-z0-9][a-z0-9._-]{0,79}$")

GITHUB_HELP = """**GitHub-команды**

- `/gh token` — сохранить токен GitHub (ввод скрыт)
- `/gh status` — проверить токен и аккаунт
- `/gh repos` — список репозиториев
- `/gh branches <репо>` · `/gh commits <репо> [ветка]` — ветки и коммиты
- `/gh get <репо> <файл>` — прочитать файл из репозитория
- `/gh push <репо> <сообщение>` — закоммитить файлы папки проекта одним коммитом
- `/gh branch <репо> <имя> [от]` — создать ветку
- `/gh pr <репо> <заголовок> <ветка>` — создать pull request
- `/gh create-repo <имя> [private]` — создать репозиторий
"""


EMPTY_CHAT_HINT = "Новый чат. Напишите задачу словами или введите /help — там команды, клавиши и режимы."

COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "справка: команды, клавиши, режимы"),
    ("/new", "новый чат"),
    ("/chats", "история чатов"),
    ("/rename", "переименовать чат"),
    ("/del", "удалить чат"),
    ("/clear", "очистить историю чата"),
    ("/model", "выбрать модель и провайдера"),
    ("/settings", "настройки"),
    ("/mode", "режим ИИ: faster, planner, worker, downloader"),
    ("/themes", "выбрать тему интерфейса"),
    ("/search", "веб-поиск с источниками"),
    ("/build", "создать или изменить проект через ИИ"),
    ("/ls", "файлы проекта"),
    ("/tree", "дерево файлов проекта"),
    ("/read", "прочитать файл"),
    ("/find", "найти текст в файлах"),
    ("/create", "создать файл через ИИ"),
    ("/edit", "изменить файл через ИИ"),
    ("/mkdir", "создать папку"),
    ("/mv", "переименовать файл"),
    ("/rm", "удалить файл"),
    ("/run", "выполнить команду Linux"),
    ("/test", "запустить тесты проекта"),
    ("/pkg", "скачать и установить пакет"),
    ("/download", "скачать файл по ссылке"),
    ("/dl", "то же, что /download"),
    ("/gh", "GitHub: token, status, repos, push, branch, pr"),
    ("/copy", "скопировать последний блок кода"),
    ("/files", "список файлов проекта"),
    ("/status", "модель и подключение"),
    ("/tools", "инструменты агента: файлы, терминал, git, тесты, сеть"),
    ("/skills", "навыки (Skills): список; /skills <имя> — показать"),
    ("/mcp", "MCP-серверы и их инструменты"),
    ("/hooks", "хуки автоматизации"),
    ("/memory", "память проекта NANOCODE.md; /memory add <текст>"),
    ("/checkpoint", "контрольные точки; /checkpoint rollback <id>"),
    ("/diff", "изменения файлов (git diff)"),
    ("/exit", "выйти из NanoCode"),
)

MODE_ARG_SUGGESTIONS = ("faster", "planner", "worker", "downloader")

HELP_TABS = ("Команды", "Клавиши", "Режимы")


def command_suggestions(text: str) -> list[tuple[str, str]]:
    """Return (insert, hint) pairs for the command being typed."""
    raw = (text or "").lstrip()
    if not raw.startswith("/") or "\n" in raw:
        return []
    if " " in raw:
        cmd, _sep, arg = raw.partition(" ")
        if cmd == "/mode":
            word = arg.strip().lower()
            out = []
            for name in MODE_ARG_SUGGESTIONS:
                if name.startswith(word) and name != word:
                    out.append((f"/mode {name}", mode_label(name)))
            return out
        return []
    low = raw.lower()
    return [(name, hint) for name, hint in COMMANDS if name.startswith(low) and name != low]


def help_content(tab: int) -> list[str]:
    """Lines for one /help tab: commands, keys or work modes."""
    if tab == 0:
        lines = [f"{name:<11} — {hint}" for name, hint in COMMANDS]
        lines += ["", "Команды с <...> принимают аргумент.", "Файлы проекта: ИИ работает только внутри выбранной папки."]
        return lines
    if tab == 1:
        return [
            "Enter        отправить сообщение",
            "Shift+Enter  новая строка",
            "Tab          чат/ввод; в подсказке команд — подставить",
            "↑ / ↓        история ввода (в однострочном поле)",
            "PgUp PgDn    прокрутка чата (вне ввода)",
            "Home / End   начало и конец списка чата",
            "Ctrl+C       остановить операцию / выход",
            "Ctrl+Y       копировать последний блок кода",
            "Ctrl+B       скрыть или показать боковую панель",
            "Ctrl+N       новый чат",
            "Ctrl+F       настройки",
            "F1           эта справка",
            "F5           STOP генерации",
            "F10          выход",
            "Клик по ответу — скопировать текст ответа",
            "Клик по полосе прокрутки — перейти к месту",
            "Колесо мыши — прокрутка чата и списков",
        ]
    if tab == 2:
        lines: list[str] = []
        for key in MODE_ORDER:
            info = MODES[key]
            lines.append(f"{info['icon']} {info['title']} — {info['tagline']}")
            for extra in info["lines"]:
                lines.append("   " + extra)
            lines.append("")
        lines.append("Режим меняется командой /mode или сам под задачу.")
        return lines
    return []


def greeting_for_now(now: float | None = None) -> str:
    """Pick one greeting per hour; stable within the hour and the dialog."""
    tm = time.localtime(now)
    key = (tm.tm_year, tm.tm_yday, tm.tm_hour)
    rng = random.Random(hash(key) & 0xFFFFFFFF)
    return rng.choice(GREETINGS)


def display_width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def cell_slice(text: str, start: int, width: int) -> str:
    """Return the part of text that fits into [start, start+width) cells."""
    if width <= 0:
        return ""
    out: list[str] = []
    pos = 0
    used = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if pos + w <= start:
            pos += w
            continue
        if used + w > width:
            break
        out.append(ch)
        pos += w
        used += w
    return "".join(out)


def wrap_line(text: str, width: int) -> list[str]:
    """Wrap one logical line to display width, keeping words when possible."""
    if width <= 0:
        return [""]
    if not text:
        return [""]
    result: list[str] = []
    for raw in text.split("\n"):
        if raw == "":
            result.append("")
            continue
        line = ""
        used = 0
        for word in re.split(r"(\s+)", raw):
            if not word:
                continue
            ww = display_width(word)
            if used + ww <= width:
                line += word
                used += ww
                continue
            if word.isspace():
                if line:
                    result.append(line)
                    line = ""
                    used = 0
                continue
            if used > 0:
                result.append(line)
                line = ""
                used = 0
            for ch in word:
                cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
                if used + cw > width and line:
                    result.append(line)
                    line = ""
                    used = 0
                line += ch
                used += cw
        result.append(line)
    return result


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def collect_system(workspace: str | None = None) -> dict:
    """Collect detailed real system info. Missing data is 'N/A'."""
    info: dict = {
        "os": "N/A", "host": "N/A", "kernel": "N/A",
        "ram_used": "N/A", "ram_free": "N/A", "ram_total": "N/A", "ram_percent": "N/A",
        "ram_used_raw": 0.0, "ram_total_raw": 0.0,
        "cpu_name": "N/A", "cpu_percent": "N/A", "cpu_load": "N/A",
        "cpu_cores": "N/A", "cpu_threads": "N/A", "cpu_freq": "N/A",
        "gpu_name": "N/A", "gpu_util": "N/A", "gpu_vram": "N/A", "gpu_temp": "N/A",
        "disk_used": "N/A", "disk_free": "N/A", "disk_total": "N/A", "disk_percent": "N/A",
        "disk_mount": "N/A", "files_count": 0,
    }
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    info["os"] = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    try:
        import platform
        info["host"] = platform.node() or "N/A"
        info["kernel"] = platform.release() or "N/A"
    except Exception:
        pass
    try:
        mem: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    mem[parts[0][:-1]] = int(parts[1])
        total = mem.get("MemTotal", 0) * 1024
        avail = mem.get("MemAvailable", mem.get("MemFree", 0)) * 1024
        used = max(0, total - avail)
        if total > 0:
            info["ram_total_raw"] = total
            info["ram_used_raw"] = used
            info["ram_total"] = format_bytes(total)
            info["ram_used"] = format_bytes(used)
            info["ram_free"] = format_bytes(avail)
            info["ram_percent"] = f"{used / total * 100:.0f}%"
    except (OSError, ValueError):
        pass
    try:
        name = "N/A"
        cores = 0
        freq = "N/A"
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("processor"):
                        cores += 1
                    elif line.startswith("model name") and name == "N/A":
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("cpu MHz") and freq == "N/A":
                        try:
                            mhz = float(line.split(":", 1)[1].strip())
                            freq = f"{mhz:.0f} MHz"
                        except ValueError:
                            pass
        except OSError:
            pass
        info["cpu_name"] = name
        info["cpu_threads"] = str(cores) if cores else "N/A"
        physical = set()
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as fh:
                core_id = None
                phys_id = None
                for line in fh:
                    if line.startswith("core id"):
                        core_id = line.split(":", 1)[1].strip()
                    elif line.startswith("physical id"):
                        phys_id = line.split(":", 1)[1].strip()
                    elif line.startswith("processor") and core_id is not None:
                        physical.add((phys_id, core_id))
                        core_id = None
        except OSError:
            pass
        info["cpu_cores"] = str(len(physical)) if physical else (str(cores) if cores else "N/A")
        info["cpu_freq"] = freq
        try:
            load1, _l5, _l15 = os.getloadavg()
            n = cores or 1
            info["cpu_load"] = f"{load1:.2f}"
            info["cpu_percent"] = f"{min(100.0, load1 / n * 100):.0f}%"
        except (OSError, AttributeError):
            pass
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0 and out.stdout.strip():
            first = [x.strip() for x in out.stdout.strip().splitlines()[0].split(",")]
            if len(first) >= 5:
                info["gpu_name"] = first[0] or "N/A"
                info["gpu_util"] = f"{first[1]}%" if first[1] != "[N/A]" else "N/A"
                info["gpu_vram"] = f"{first[2]} / {first[3]} MB" if first[3] != "[N/A]" else "N/A"
                info["gpu_temp"] = f"{first[4]}°C" if first[4] != "[N/A]" else "N/A"
    except Exception:
        pass
    try:
        target = workspace if workspace and os.path.isdir(workspace) else os.getcwd()
        usage = shutil.disk_usage(target)
        info["disk_used"] = format_bytes(usage.used)
        info["disk_free"] = format_bytes(usage.free)
        info["disk_total"] = format_bytes(usage.total)
        info["disk_percent"] = f"{usage.used / usage.total * 100:.0f}%" if usage.total else "N/A"
        info["disk_mount"] = target
    except OSError:
        pass
    try:
        target = workspace if workspace and os.path.isdir(workspace) else os.getcwd()
        count = 0
        skip = {".git", "node_modules", "__pycache__", ".venv", "venv"}
        for _dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith(".")]
            count += len(filenames)
            if count >= 5000:
                break
        info["files_count"] = count
    except OSError:
        pass
    return info


def load_chats() -> tuple[list[dict], str | None]:
    path = data_dir() / "chats.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        chats = data.get("chats") if isinstance(data, dict) else None
        current = data.get("current") if isinstance(data, dict) else None
        if isinstance(chats, list):
            valid = [c for c in chats if isinstance(c, dict) and isinstance(c.get("messages"), list)]
            return valid, current if isinstance(current, str) else None
    except (OSError, ValueError, TypeError):
        pass
    return [], None


def save_chats(chats: list[dict], current: str | None) -> None:
    path = data_dir() / "chats.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"chats": chats, "current": current}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def list_mounts() -> list[tuple[str, str]]:
    """Return (mount point, label) pairs for root, home, disks and USB drives."""
    seen: dict[str, str] = {}
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mount, fstype = parts[0], parts[1], parts[2]
                if fstype in ("proc", "sysfs", "tmpfs", "devpts", "cgroup", "cgroup2", "overlay",
                              "debugfs", "securityfs", "pstore", "efivarfs", "autofs", "mqueue",
                              "hugetlbfs", "bpf", "tracefs", "configfs", "fusectl", "nsfs", "ramfs"):
                    continue
                if not dev.startswith("/dev/"):
                    continue
                if mount.startswith(("/snap/", "/sys/", "/proc/", "/run/lock", "/run/user")):
                    continue
                seen[mount] = dev
    except OSError:
        pass
    if "/" not in seen:
        seen["/"] = "/"
    if not any(m == os.path.expanduser("~") for m in seen) and os.path.isdir(os.path.expanduser("~")):
        seen[os.path.expanduser("~")] = "home"
    # sort: /, home, /mnt and /media and /run/media next
    def rank(m: str) -> tuple[int, str]:
        if m == "/":
            return (0, m)
        if m == os.path.expanduser("~"):
            return (1, m)
        if m.startswith(("/mnt", "/media", "/run/media", "/storage")):
            return (2, m)
        return (3, m)
    return [(m, seen[m]) for m in sorted(seen, key=rank)]


def copy_text(text: str) -> bool:
    """Copy text to the system clipboard. Falls back to OSC 52."""
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"],
                ["pbcopy"], ["termux-clipboard-set"]):
        if shutil.which(cmd[0]):
            try:
                proc = subprocess.run(cmd, input=text.encode("utf-8"), timeout=3, capture_output=True)
                if proc.returncode == 0:
                    return True
            except Exception:
                continue
    try:
        import base64
        payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
        sys.stdout.write(f"\033]52;c;{payload}\a")
        sys.stdout.flush()
        return True
    except Exception:
        return False


def extract_code_blocks(markdown: str) -> list[str]:
    blocks = re.findall(r"```[^\n]*\n(.*?)```", markdown, re.S)
    return [b.rstrip("\n") for b in blocks]


class Editor:
    """Multiline text buffer with cursor."""

    def __init__(self) -> None:
        self.lines: list[str] = [""]
        self.row = 0
        self.col = 0
        self.scroll = 0

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def clear(self) -> None:
        self.lines = [""]
        self.row = 0
        self.col = 0
        self.scroll = 0

    def set_text(self, text: str) -> None:
        self.lines = text.split("\n") or [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[-1])

    def insert(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not text:
            return
        for i, part in enumerate(text.split("\n")):
            if i > 0:
                self._newline()
            if part:
                line = self.lines[self.row]
                self.lines[self.row] = line[: self.col] + part + line[self.col :]
                self.col += len(part)

    def _newline(self) -> None:
        line = self.lines[self.row]
        head, tail = line[: self.col], line[self.col :]
        self.lines[self.row] = head
        self.lines.insert(self.row + 1, tail)
        self.row += 1
        self.col = 0

    def backspace(self) -> None:
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[: self.col - 1] + line[self.col :]
            self.col -= 1
        elif self.row > 0:
            prev = self.lines[self.row - 1]
            self.col = len(prev)
            self.lines[self.row - 1] = prev + self.lines[self.row]
            del self.lines[self.row]
            self.row -= 1

    def delete(self) -> None:
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
        elif self.row < len(self.lines) - 1:
            self.lines[self.row] = line + self.lines[self.row + 1]
            del self.lines[self.row + 1]

    def left(self) -> None:
        if self.col > 0:
            self.col -= 1
        elif self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])

    def right(self) -> None:
        if self.col < len(self.lines[self.row]):
            self.col += 1
        elif self.row < len(self.lines) - 1:
            self.row += 1
            self.col = 0

    def up(self) -> None:
        if self.row > 0:
            self.row -= 1
            self.col = min(self.col, len(self.lines[self.row]))

    def down(self) -> None:
        if self.row < len(self.lines) - 1:
            self.row += 1
            self.col = min(self.col, len(self.lines[self.row]))

    def home(self) -> None:
        self.col = 0

    def end(self) -> None:
        self.col = len(self.lines[self.row])


class NanoTUI:
    def __init__(self, cfg: Config, workspace: str | None = None, *, classic_pool: AIPool | None = None) -> None:
        self.cfg = cfg
        self.workspace = Workspace(workspace or os.getcwd())
        self.explicit_ws = workspace is not None
        self.pool: AIPool | None = classic_pool
        self.workspace_ready = self.explicit_ws
        self.greeting = greeting_for_now()
        self.chats, current = load_chats()
        self.current_id: str | None = None
        for chat in self.chats:
            if chat.get("id") == current:
                self.current_id = chat["id"]
        if self.chats and self.current_id is None:
            self.current_id = self.chats[-1]["id"]
        if self.current_id is None:
            self._new_chat()
        self.editor = Editor()
        self.focus = "input"
        self.mode = "Чат"
        self.ai_mode = self.cfg.ai_mode if self.cfg.ai_mode in MODES else "faster"
        self._turn_files = False
        self._last_files: dict | None = None
        self.allow_dangerous = False
        self.agent_max_steps = 0    # 0 = без лимита шагов
        self.agent_max_seconds = 0  # 0 = без лимита времени
        self._mode_switch: str | None = None
        self._modal_clicks: list[tuple[int, int, int, int, str]] = []
        self.chat_scroll = 0
        self.chat_auto = True
        self.log_collapsed = True
        self.log_errors_only = False
        self.sidebar_visible = True
        self._unseen = False
        self._chatbar: tuple[int, int, int, int] | None = None
        self._display_spans: list[tuple[int, int, int]] = []
        self.ac_items: list[tuple[str, str]] = []
        self.ac_index = 0
        self.ac_muted = ""
        self.ac_text = ""
        self.input_history: list[str] = self._load_history()
        self.hist_index: int | None = None
        self.hist_draft = ""
        self.ops: list[dict] = []
        self.current_op: int | None = None
        self.busy = False
        self.busy_start = 0.0
        self.searching = False
        self.cancel: threading.Event | None = None
        self.active_resp = None
        self.q: queue.Queue = queue.Queue()
        self.sysinfo = collect_system(str(self.workspace.root))
        self.sys_time = 0.0
        self._stream_chars = 0
        self._perf_tps: float | None = None
        self._last_elapsed: float | None = None
        self._changed_files: set[str] = set()
        self._cat_override: str | None = None
        self._cat_until = 0.0
        self._intro_active = False
        self._intro_start = 0.0
        self._intro_text = ""
        self._outro_active = False
        self._outro_start = 0.0
        self.pool_state = "Проверка…" if self.pool is None else "● Online"
        self.context_window: int | None = None
        self.model_provider = "N/A"
        self.model_name = "N/A"
        self.modal: dict | None = None
        self.clickables: list[tuple[int, int, int, int, str]] = []
        self.dirty_chat = True
        self._display: list[tuple[str, str]] = []
        self._frame = 0
        self._status_msg = ""
        self._status_until = 0.0
        self._last_code = ""
        self._paste = False
        self._paste_buf = ""
        self.stdscr = None
        self._pairs: dict[str, int] = {}

    # ----------------------------------------------------------- chat store
    def _new_chat(self, title: str = "Новый чат") -> None:
        cid = f"{int(time.time() * 1000)}-{random.randint(100, 999)}"
        self.chats.append({"id": cid, "title": title, "messages": [], "updated": time.time()})
        self.current_id = cid
        self.chat_scroll = 0
        self.chat_auto = True
        self.dirty_chat = True
        # New-chat mascot intro animation (does not change the mascot sprite).
        hour = time.localtime().tm_hour
        if hour < 12:
            self._intro_text = "Доброе утро"
        elif hour < 18:
            self._intro_text = "Уже день?"
        else:
            self._intro_text = "Доброй ночи"
        self._intro_active = True
        self._intro_start = time.time()
        self._outro_active = False

    @property
    def chat(self) -> dict:
        for c in self.chats:
            if c["id"] == self.current_id:
                return c
        self._new_chat()
        return self.chats[-1]

    def _save(self) -> None:
        self.chat["updated"] = time.time()
        if self.chat["title"] == "Новый чат":
            for m in self.chat["messages"]:
                if m.get("role") == "user" and m.get("content"):
                    self.chat["title"] = m["content"].strip().splitlines()[0][:40]
                    break
        save_chats(self.chats, self.current_id)

    def _add_message(self, role: str, content: str, *, save: bool = True) -> dict:
        msg = {"role": role, "content": content, "time": time.time()}
        self.chat["messages"].append(msg)
        self.dirty_chat = True
        self._note_new_content()
        if save:
            self._save()
        return msg

    # -------------------------------------------------------------- log/ops
    def _op(self, text: str, *, kind: str = "", icon: str = "") -> int:
        self.ops.append({
            "text": text, "status": "●", "start": time.perf_counter(),
            "elapsed": None, "kind": kind, "icon": icon,
        })
        idx = len(self.ops) - 1
        self.current_op = idx
        return idx

    def _op_done(self, idx: int | None, status: str = "✓", text: str | None = None) -> None:
        if idx is None or not (0 <= idx < len(self.ops)):
            return
        op = self.ops[idx]
        op["status"] = status
        op["elapsed"] = time.perf_counter() - op["start"]
        if text is not None:
            op["text"] = text
        if self.current_op == idx:
            self.current_op = None

    def _op_fail(self, idx: int | None) -> None:
        """Close an operation that is still marked as running."""
        if idx is None or not (0 <= idx < len(self.ops)):
            return
        op = self.ops[idx]
        if op["status"] in ("●",) + SPINNER:
            self._op_done(idx, "✕", f"{op['text']} — ошибка")

    def _busy_ops(self) -> int:
        return sum(1 for o in self.ops if o["status"] in ("●",) + SPINNER)

    # ------------------------------------------------------------- system
    def _start_background(self) -> None:
        threading.Thread(target=self._pool_worker, daemon=True).start()
        threading.Thread(target=self._stats_worker, daemon=True).start()

    def _stats_worker(self) -> None:
        while True:
            try:
                self.q.put(("stats", collect_system(str(self.workspace.root))))
            except Exception:
                pass
            time.sleep(3.0)

    def _pool_worker(self) -> None:
        try:
            pool = self.pool or build_pool(self.cfg)
            self.q.put(("pool", pool))
        except AIError:
            self.q.put(("pool", None))

    def _pool_model(self) -> None:
        if self.cfg.selected_model:
            route = route_from_spec(self.cfg, self.cfg.selected_model)
            self.model_provider = provider_label(route.provider)
            self.model_name = route.model
            return
        if self.pool is not None:
            w = self.pool.workers[0]
            self.model_provider = provider_label(w.route.provider)
            self.model_name = w.route.model
        elif self.pool_state in ("Проверка…",):
            self.model_name = "N/A"
            self.model_provider = "N/A"

    def _fetch_context_window(self) -> None:
        """Ask OpenRouter for the real context length of the active model."""
        model = self.model_name
        if not model or model == "N/A" or "openrouter" not in self.cfg.openrouter_base and self.model_provider != "OpenRouter":
            return
        try:
            req = urllib.request.Request(
                f"{self.cfg.openrouter_base}/models",
                headers={"User-Agent": f"{APP_NAME}/{__version__}", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read(3_000_000).decode("utf-8", "replace"))
            for item in data.get("data", []):
                if isinstance(item, dict) and item.get("id") == model:
                    ctx = item.get("context_length")
                    if isinstance(ctx, (int, float)) and ctx > 0:
                        self.context_window = int(ctx)
                        break
        except Exception:
            pass

    def _tokens_used(self) -> int:
        total = 0
        for m in self.chat["messages"]:
            total += estimate_tokens(m.get("content", ""))
        total += estimate_tokens(self.editor.text)
        return total

    def _set_status(self, msg: str, seconds: float = 5.0) -> None:
        self._status_msg = msg
        self._status_until = time.time() + seconds

    # ---------------------------------------------------- input history / autocomplete
    def _history_path(self) -> Path:
        return data_dir() / "tui_history.json"

    def _load_history(self) -> list[str]:
        try:
            data = json.loads(self._history_path().read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data if str(x).strip()][-200:]
        except Exception:
            pass
        return []

    def _save_history(self) -> None:
        try:
            path = self._history_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.input_history[-200:], ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _remember_history(self, text: str) -> None:
        text = text.strip()
        if text:
            if not self.input_history or self.input_history[-1] != text:
                self.input_history.append(text)
                del self.input_history[:-200]
                self._save_history()
        self.hist_index = None
        self.hist_draft = ""

    def _history_move(self, step: int) -> bool:
        """Move through sent messages. False means the editor should move instead."""
        history = getattr(self, "input_history", [])
        if not history:
            return False
        if self.hist_index is None:
            if step > 0:
                return False
            self.hist_draft = self.editor.text
            idx = len(history) - 1
        else:
            idx = self.hist_index + step
        if idx >= len(history):
            self.hist_index = None
            self.editor.set_text(self.hist_draft)
            return True
        idx = max(0, idx)
        self.hist_index = idx
        self.editor.set_text(history[idx])
        return True

    def _refresh_autocomplete(self) -> None:
        text = self.editor.text
        muted = getattr(self, "ac_muted", "")
        if self.focus != "input" or muted == text:
            items: list[tuple[str, str]] = []
        else:
            items = command_suggestions(text)
        if text != getattr(self, "ac_text", ""):
            self.ac_index = 0
            self.ac_text = text
        self.ac_items = items
        if items:
            self.ac_index = max(0, min(self.ac_index, len(items) - 1))
        else:
            self.ac_index = 0

    def _accept_autocomplete(self, idx: int | None = None) -> bool:
        self._refresh_autocomplete()
        items = getattr(self, "ac_items", [])
        if not items:
            return False
        i = self.ac_index if idx is None else idx
        i = max(0, min(i, len(items) - 1))
        insert = items[i][0]
        self.editor.set_text(insert if insert.endswith(" ") else insert + " ")
        self.ac_items = []
        self.ac_index = 0
        self.ac_muted = ""
        self.hist_index = None
        return True

    def _follow_bottom(self) -> None:
        self.chat_scroll = 0
        self.chat_auto = True
        self._unseen = False

    def _note_new_content(self) -> None:
        self.chat_auto = getattr(self, "chat_auto", True)
        if self.chat_auto:
            self.chat_scroll = 0
        else:
            self._unseen = True

    def _header_greeting(self) -> str:
        if not self.chat["messages"]:
            return EMPTY_CHAT_HINT
        return self.greeting

    # ------------------------------------------------------------- actions
    def send(self) -> None:
        text = self.editor.text.strip()
        if not text or self.busy:
            return
        self.editor.clear()
        self.ac_items = []
        self.ac_index = 0
        self.ac_muted = ""
        self._remember_history(text)
        if text.startswith("/"):
            self._command(text)
            return
        if looks_like_install(text) and self.ai_mode != "downloader":
            self.modal = {"type": "whattodo", "question": text, "index": 0}
            return
        if getattr(self, "_intro_active", False):
            self._intro_active = False
            self._outro_active = True
            self._outro_start = time.time()
        self._follow_bottom()
        self._add_message("user", text)
        self._answer(text)

    def _set_ai_mode(self, key: str, *, announce: bool = True) -> None:
        if key not in MODES:
            return
        self.ai_mode = key
        self.cfg.ai_mode = key
        try:
            save_config(self.cfg)
        except Exception:
            pass
        if announce:
            info = MODES[key]
            self._set_status(f"Режим: {info['icon']} {info['title']} — {info['tagline']}", 6)

    def _open_modes(self, *, startup: bool = False) -> None:
        idx = MODE_ORDER.index(self.ai_mode) if self.ai_mode in MODE_ORDER else 0
        self.modal = {"type": "modes", "index": idx, "startup": startup}

    def _open_themes(self) -> None:
        idx = THEME_ORDER.index(self.cfg.ui_theme) if self.cfg.ui_theme in THEME_ORDER else 0
        self.modal = {"type": "themes", "index": idx}

    def _open_help(self) -> None:
        self.modal = {"type": "help", "tab": 0, "query": "", "scroll": 0}

    def _help_lines(self) -> list[str]:
        modal = self.modal or {}
        tab = modal.get("tab", 0) % len(HELP_TABS)
        lines = help_content(tab)
        query = (modal.get("query") or "").strip().lower()
        if query:
            lines = [line for line in lines if query in line.lower()]
        return lines

    def _copy_message(self, index: int) -> None:
        messages = self.chat["messages"]
        if not (0 <= index < len(messages)):
            return
        msg = messages[index]
        if msg.get("role") == "files":
            text = "\n".join(str(item.get("path", "")) for item in msg.get("files") or [])
            label = "Список файлов скопирован"
        else:
            text = msg.get("content", "")
            label = "Ответ скопирован" if msg.get("role") == "assistant" else "Сообщение скопировано"
        if not text.strip():
            return
        ok = copy_text(text)
        self._set_status(label if ok else "Не удалось скопировать")

    def _toggle_log(self) -> None:
        has_errors = any(op["status"] == "✕" for op in self.ops)
        if self.log_collapsed:
            self.log_collapsed = False
            self.log_errors_only = has_errors
        else:
            self.log_collapsed = True
            self.log_errors_only = False

    def _chatbar_click(self, y: int) -> None:
        info = getattr(self, "_chatbar", None)
        if not info:
            return
        top, height, _total, max_scroll = info
        if max_scroll <= 0 or height <= 1:
            return
        ratio = min(1.0, max(0.0, (y - top) / (height - 1)))
        self.chat_scroll = int(round((1.0 - ratio) * max_scroll))
        if self.chat_scroll <= 0:
            self._follow_bottom()
        else:
            self.chat_auto = False

    def _whattodo_choose(self, choice: str) -> None:
        modal = self.modal or {}
        question = modal.get("question", "")
        self.modal = None
        if choice == "cancel" or not question:
            self._set_status("Отменено")
            return
        if choice == "download":
            self._set_ai_mode("downloader")
        self._add_message("user", question)
        self._answer(question)

    def _answer(self, question: str, *, web: bool = False) -> None:
        if self.busy:
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        self._turn_files = False
        self._last_files = None
        self._mode_switch = None
        self._stream_chars = 0
        self._perf_tps = None
        self._cat_override = None
        # Pick the best mode automatically for big projects, plans and installs.
        recommended = detect_mode(question)
        if recommended and recommended != self.ai_mode:
            self.ai_mode = recommended
            self.cfg.ai_mode = recommended
            try:
                save_config(self.cfg)
            except Exception:
                pass
            self._mode_switch = mode_title(recommended)
        # A new request starts a fresh execution log, so old failed steps
        # cannot stay in the "running" state forever.
        self.ops = []
        self.current_op = None
        op_analysis = self._op("Анализ запроса")
        assistant = self._add_message("assistant", "", save=False)
        threading.Thread(target=self._answer_worker, args=(question, web, op_analysis, assistant), daemon=True).start()

    def _legacy_answer_worker(self, question: str, web: bool, op_analysis: int, assistant: dict) -> None:
        q = self.q
        cancel = self.cancel
        assert cancel is not None
        op_gen: int | None = None
        try:
            self._op_done(op_analysis, "✓", "Анализ запроса")
            messages = [
                {
                    "role": "system",
                    "content": build_system_prompt(
                        self.workspace,
                        SYSTEM_PROMPT + "\n" + mode_prompt(getattr(self, "ai_mode", "faster")),
                    ),
                }
            ]
            for m in self.chat["messages"][:-1]:
                if m.get("error"):
                    continue
                if m.get("role") in ("user", "assistant") and m.get("content"):
                    messages.append({"role": m["role"], "content": m["content"]})
            # web search step
            needs = web or self.mode == "Поиск"
            if needs:
                op = self._op("Поиск в интернете")
                q.put(("op_live", op, f"Поиск: {question[:60]}"))
                try:
                    results = search_web_checked(
                        question, max_results=10, provider=self.cfg.search_provider,
                        timeout=self.cfg.search_timeout,
                    )
                    self._op_done(op, "✓", f"Найдено источников: {len(results)}")
                    if results:
                        ctx = "\n".join(f"- {r['title']}: {r['snippet']} ({r['url']})" for r in results)
                        messages.append({"role": "system", "content": "Результаты веб-поиска:\n" + ctx})
                        lines = [f"Найдено источников: {len(results)}"]
                        lines += [f"{i}. {r['title']}\n   {r['url']}" for i, r in enumerate(results, 1)]
                        q.put(("search_note", "\n".join(lines)))
                    else:
                        messages.append({"role": "system", "content": "Веб-поиск не дал результатов."})
                except SearchError as exc:
                    self._op_done(op, "✕", f"Поиск: {exc}")
                    q.put(("search_error", str(exc)))
                    messages.append({"role": "system", "content": f"Веб-поиск недоступен: {exc}. Скажи пользователю об ошибке."})
            if cancel.is_set():
                q.put(("done", assistant, "", True))
                return
            op_gen = self._op("Генерация ответа")
            gen_idx = op_gen
            q.put(("op_live", gen_idx, "Генерация ответа"))
            # resolve pool for auto mode
            if not self.cfg.selected_model:
                deadline = time.time() + 6.0
                while self.pool is None and time.time() < deadline and not cancel.is_set():
                    time.sleep(0.1)
                if self.pool is None:
                    raise AIError("Нет доступных моделей ИИ. Проверьте сеть или задайте модель в настройках.")
            route = self._resolve_route()
            if route is None:
                raise AIError("Модель не выбрана и пул моделей недоступен.")
            temperature, max_tokens = mode_params(getattr(self, "ai_mode", "faster"))

            def on_resp(resp):
                self.active_resp = resp

            full_text = ""
            visible_text = ""
            stopped = False
            files: list[str] = []
            deleted: list[str] = []
            errors: list[str] = []
            from .agent import AgentStreamFilter, _CODE_REQUEST_RE

            hide_code = not bool(_CODE_REQUEST_RE.search(question or ""))
            for round_no in range(3):
                stream_filter = StreamFileFilter()
                hide_tool_calls = AgentStreamFilter(hide_code=hide_code)

                def on_delta(chunk: str) -> None:
                    visible = stream_filter.feed(chunk)
                    if visible:
                        visible = hide_tool_calls.feed(visible)
                    if visible:
                        q.put(("delta", assistant, visible))

                text, stopped = stream_chat(
                    self.cfg, route, messages, on_delta, cancel,
                    on_response=on_resp, max_tokens=max_tokens, temperature=temperature,
                    on_wait=lambda sec: q.put(("wait", f"Лимит бесплатного ИИ: жду {int(sec)} с…")),
                    on_notice=lambda text: q.put(("notice", text)),
                )
                tail = stream_filter.flush()
                if tail:
                    tail = hide_tool_calls.feed(tail)
                tail = (tail or "") + hide_tool_calls.flush()
                if tail:
                    q.put(("delta", assistant, tail))
                full_text += text
                visible_text += (tail or "")
                block_paths = list(dict.fromkeys(
                    path for kind, path, _ in parse_blocks(text)
                    if kind in ("file", "file64") and path
                ))
                if block_paths:
                    q.put(("files_begin", block_paths))
                    def on_file_event(kind: str, path: str, message: str) -> None:
                        if kind == "done":
                            q.put(("file_created", path))
                        elif kind == "error":
                            q.put(("file_error", path, message))
                    applied = apply_blocks(self.workspace, text, on_event=on_file_event)
                    q.put(("files_end", applied["files"], applied["errors"]))
                else:
                    applied = apply_blocks(self.workspace, text)
                files.extend(applied["files"])
                deleted.extend(applied["deleted"])
                errors.extend(applied["errors"])
                if stopped or cancel.is_set():
                    break
                if not applied["reads"] or round_no >= 2:
                    break
                messages.append({"role": "assistant", "content": text})
                contents = "\n\n".join(
                    f"=== {item['path']} ===\n{item['content']}" for item in applied["reads"]
                )
                messages.append({
                    "role": "user",
                    "content": (
                        "Содержимое запрошенных файлов:\n" + contents +
                        "\nТеперь верни изменённые файлы блоками === FILE: путь ===."
                    ),
                })
                q.put(("delta", assistant, "\n\n"))
                full_text += "\n\n"
            if files or deleted:
                try:
                    q.put(("stats", collect_system(str(self.workspace.root))))
                except Exception:
                    pass
            if not stopped:
                self._op_done(op_gen, "✓", "Генерация ответа")
            else:
                self._op_done(op_gen, "✕", "Генерация остановлена")
            q.put(("done", assistant, full_text, stopped))
        except AIError as exc:
            self._op_fail(op_gen)
            q.put(("error", assistant, str(exc)))
        except Exception as exc:  # never leave the chat busy after a crash
            self._op_fail(op_gen)
            q.put(("error", assistant, f"Непредвиденная ошибка: {short(exc, 160)}"))

    def _finalize_files_card(self) -> None:
        """Close the open file card when the agent run ends."""
        msg = getattr(self, "_last_files", None)
        if msg is None or msg.get("done"):
            return
        msg["done"] = True
        for item in msg.get("files") or []:
            item["done"] = True
        items = msg.get("files") or []
        has_created = any((item.get("action") or "created") in ("created", "renamed") for item in items)
        has_edited = any(item.get("action") == "edited" for item in items)
        has_deleted = any(item.get("action") == "deleted" for item in items)
        if has_deleted and not has_created:
            msg["title"] = "Files deleted" if has_edited is False and all(item.get("action") == "deleted" for item in items) else "Files changed"
        else:
            msg["title"] = "Files changed" if has_edited and not has_created else "Files created"
        self._last_files = None
        self._turn_files = True
        self.dirty_chat = True

    def _answer_worker(self, question: str, web: bool, op_analysis: int, assistant: dict) -> None:
        """Autonomous agent run: real tools, live Thinking tree, stop by cancel."""
        q = self.q
        cancel = self.cancel
        assert cancel is not None
        op_gen: int | None = None
        try:
            self._op_done(op_analysis, "✓", "Анализ запроса")
            history = []
            for m in self.chat["messages"][:-1]:
                if m.get("error"):
                    continue
                if m.get("role") in ("user", "assistant") and m.get("content"):
                    history.append({"role": m["role"], "content": m["content"]})
            web_context = ""
            if web or self.mode == "Поиск":
                op = self._op("Поиск в интернете", kind="web", icon="⊕")
                q.put(("op_live", op, f"Поиск: {question[:60]}"))
                try:
                    results = search_web_checked(
                        question, max_results=10, provider=self.cfg.search_provider,
                        timeout=self.cfg.search_timeout,
                    )
                    self._op_done(op, "✓", f"Поиск в интернете: источников {len(results)}")
                    if results:
                        ctx = "\n".join(f"- {r['title']}: {r['snippet']} ({r['url']})" for r in results)
                        web_context = "Результаты веб-поиска:\n" + ctx
                        lines = [f"Найдено источников: {len(results)}"]
                        lines += [f"{i}. {r['title']}\n   {r['url']}" for i, r in enumerate(results, 1)]
                        q.put(("search_note", "\n".join(lines)))
                    else:
                        web_context = "Веб-поиск не дал результатов."
                except SearchError as exc:
                    self._op_done(op, "✕", f"Поиск в интернете — {short(str(exc), 60)}")
                    web_context = f"Веб-поиск недоступен: {exc}."
            if cancel.is_set():
                self._finalize_files_card()
                q.put(("done", assistant, "", True))
                return
            if not self.cfg.selected_model:
                deadline = time.time() + 6.0
                while self.pool is None and time.time() < deadline and not cancel.is_set():
                    time.sleep(0.1)
                if self.pool is None:
                    raise AIError("Нет доступных моделей ИИ. Проверьте сеть или задайте модель в настройках.")

            from .agent import AgentRunner

            rid_map: dict[str, int] = {}
            lock = threading.Lock()

            def approve(cmd: str, reason: str) -> bool:
                req = {"event": threading.Event(), "result": False}
                q.put(("ask_confirm", cmd, reason, req))
                while not req["event"].wait(0.2):
                    if cancel.is_set():
                        return False
                return bool(req["result"])

            def emit(event) -> None:
                kind = event[0]
                if kind == "op":
                    _, rid, okind, icon, text = event
                    with lock:
                        idx = self._op(text, kind=okind, icon=icon)
                        rid_map[rid] = idx
                elif kind == "op_done":
                    _, rid, ok, text, reason = event[:5]
                    with lock:
                        idx = rid_map.pop(rid, None)
                    label = text or ""
                    if not ok and reason:
                        label = f"{label} — {reason}" if label else reason
                    self._op_done(idx, "✓" if ok else "✕", label or None)
                    if idx is not None and len(event) > 5 and event[5] is not None:
                        self.ops[idx]["elapsed"] = float(event[5])
                elif kind == "delta":
                    q.put(("delta", assistant, event[1]))
                elif kind == "file":
                    q.put(("file_new", event[1], event[2] if len(event) > 2 else "created"))
                elif kind == "file_done":
                    err = event[2] if len(event) > 2 else ""
                    if err:
                        q.put(("file_error", event[1], err))
                    else:
                        q.put(("file_created", event[1]))
                elif kind == "status":
                    q.put(("notice", event[1]))

            runner = AgentRunner(
                self.cfg, self.pool, self.workspace,
                ai_mode=getattr(self, "ai_mode", "faster"), history=history,
                cancel=cancel, emit=emit, approve=approve,
                allow_dangerous=bool(getattr(self, "allow_dangerous", False)),
                web_context=web_context,
                max_steps=int(getattr(self, "agent_max_steps", 0)),
                max_seconds=int(getattr(self, "agent_max_seconds", 0)),
            )
            result = runner.run(question)
            if self.busy_start:
                self._last_elapsed = time.perf_counter() - self.busy_start
            self._finalize_files_card()
            q.put(("done", assistant, result.get("text") or "", bool(result.get("stopped"))))
        except AIError as exc:
            self._op_fail(op_gen)
            self._finalize_files_card()
            q.put(("error", assistant, str(exc)))
        except Exception as exc:  # never leave the chat busy after a crash
            self._op_fail(op_gen)
            self._finalize_files_card()
            q.put(("error", assistant, f"Непредвиденная ошибка: {short(exc, 160)}"))

    @staticmethod
    def _compact_block_notes(text: str) -> str:
        """Hide FILE/DELETE/READ marker lines from the visible answer."""
        lines: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("===") and stripped.endswith("==="):
                head = stripped.strip("=").split(":", 1)[0].strip().upper()
                if head in ("FILE", "FILE64", "FILEBASE64", "END FILE", "DELETE", "READ"):
                    continue
            lines.append(line)
        cleaned = "\n".join(lines)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()

    def _resolve_route(self):
        spec = self.cfg.selected_model
        if spec:
            return route_from_spec(self.cfg, spec)
        if self.pool is not None:
            return self.pool.workers[0].route
        return None

    def stop_generation(self) -> None:
        if not self.busy:
            return
        if self.cancel is not None:
            self.cancel.set()
        resp = self.active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        self._set_status("Генерация остановлена")

    # ----------------------------------------------------------- commands
    def _command(self, text: str) -> None:
        parts = text.strip().split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("/exit", "/quit"):
            raise SystemExit(0)
        if cmd == "/help":
            self._open_help()
            return
        if cmd == "/new":
            self._new_chat()
            self._save()
            self._set_status("Новый чат создан")
            return
        if cmd == "/chats":
            self._open_chats()
            return
        if cmd == "/rename":
            if arg:
                self.chat["title"] = arg[:60]
                self._save()
                self._set_status("Чат переименован")
            else:
                self._open_prompt("Переименовать чат", self.chat["title"], "rename_chat")
            return
        if cmd == "/del":
            if len(self.chats) <= 1:
                self._new_chat()
            self.chats = [c for c in self.chats if c["id"] != self.current_id]
            self.current_id = None
            if self.chats:
                self.current_id = self.chats[-1]["id"]
            else:
                self._new_chat()
            self._save()
            self.chat_scroll = 0
            self.dirty_chat = True
            self._set_status("Чат удалён")
            return
        if cmd == "/clear":
            self.chat["messages"] = []
            self.dirty_chat = True
            self._save()
            self._set_status("История чата очищена")
            return
        if cmd == "/settings":
            self._open_settings()
            return
        if cmd == "/model":
            self._open_models()
            return
        if cmd == "/mode":
            if arg.lower() in MODES:
                self._set_ai_mode(arg.lower())
            else:
                self._open_modes()
            return
        if cmd == "/themes":
            self._open_themes()
            return
        if cmd in ("/status", "/status sidebar"):
            self._open_details("model")
            return
        if cmd == "/search":
            if not arg:
                self._set_status("Использование: /search <запрос>")
                return
            self._start_search(arg)
            return
        if cmd == "/ls":
            self._cmd_ls(arg)
            return
        if cmd == "/read":
            self._cmd_read(arg)
            return
        if cmd == "/find":
            self._cmd_find(arg)
            return
        if cmd == "/create":
            self._cmd_create(arg)
            return
        if cmd == "/edit":
            self._cmd_edit(arg)
            return
        if cmd == "/mv":
            self._cmd_mv(arg)
            return
        if cmd == "/rm":
            self._cmd_rm(arg)
            return
        if cmd == "/run":
            self._cmd_run(arg)
            return
        if cmd == "/test":
            self._cmd_test(arg)
            return
        if cmd == "/copy":
            if self._last_code:
                ok = copy_text(self._last_code)
                self._set_status("Код скопирован" if ok else "Не удалось скопировать")
            else:
                self._set_status("В чате нет блока кода")
            return
        if cmd == "/files":
            self._open_files()
            return
        if cmd == "/build":
            if not arg:
                self._set_status("Использование: /build <что создать обычными словами>")
                return
            self._add_message("user", arg)
            self._answer(arg)
            return
        if cmd == "/tree":
            self._cmd_tree(arg)
            return
        if cmd == "/mkdir":
            self._cmd_mkdir(arg)
            return
        if cmd == "/pkg":
            self._cmd_pkg(arg)
            return
        if cmd in ("/download", "/dl"):
            self._cmd_download(arg)
            return
        if cmd in ("/gh", "/github"):
            self._cmd_github(arg)
            return
        if cmd == "/tools":
            from .tools import build_registry
            reg = build_registry(include_subagents=True, include_plugins=True)
            lines = [f"  {spec.icon} {spec.name}{(' ' + spec.args_example) if spec.args_example else ''} — {spec.description}" for spec in reg.specs()]
            self._add_message("assistant", f"Инструменты агента ({len(lines)}):\n```\n" + "\n".join(lines) + "\n```")
            return
        if cmd == "/skills":
            from .skills import list_skills, get_skill
            if arg:
                content = get_skill(arg, self.workspace.root)
                if content is None:
                    self._add_message("assistant", f"Навык «{arg}» не найден.")
                else:
                    self._add_message("assistant", f"Навык «{arg}»:\n```\n" + content[:6000] + "\n```")
                return
            skills = list_skills(self.workspace.root)
            if not skills:
                self._add_message("assistant", "Навыков нет. Создать: `nanocode skill add <имя>`, установить: `nanocode skill install <url GitHub>`.")
                return
            lines = [f"  {s['name']} [{s['scope']}]: {s['description']}" for s in skills]
            self._add_message("assistant", "Навыки (/skills <имя> — показать):\n```\n" + "\n".join(lines) + "\n```")
            return
        if cmd == "/mcp":
            from .mcp import list_servers
            servers_cfg = list_servers()
            if not servers_cfg:
                self._add_message("assistant", "MCP-серверы не настроены. Добавить: `nanocode mcp add <имя> <команда> [аргументы]` или `nanocode mcp add <имя> --url <URL>`. Инструменты появятся у агента автоматически.")
                return
            lines = []
            for s in servers_cfg:
                if isinstance(s, dict):
                    what = s.get("url") or (str(s.get("command") or "") + " " + " ".join(str(a) for a in (s.get("args") or []))).strip()
                    lines.append(f"  {s.get('name')}: {what} (удалить: nanocode mcp remove {s.get('name')})")
            self._add_message("assistant", "MCP-серверы:\n```\n" + "\n".join(lines) + "\n```")
            return
        if cmd == "/hooks":
            from .hooks import load_hooks, EVENTS
            data = load_hooks()
            lines = []
            for event in EVENTS:
                for i, entry in enumerate(data.get(event) or []):
                    if isinstance(entry, dict) and entry.get("command"):
                        lines.append(f"  {event}[{i}]: {entry['command']}")
            text = "\n".join(lines) if lines else 'Хуки не настроены. Добавить: `nanocode hooks add <событие> "<команда>"`.'
            self._add_message("assistant", "Хуки (события: " + ", ".join(EVENTS) + "):\n```\n" + text + "\n```")
            return
        if cmd == "/memory":
            from .memory import load_memory, append_memory
            low = arg.lower()
            if low.startswith(("add ", "добавь ")):
                text = arg.split(" ", 1)[1].strip()
                try:
                    target = append_memory(self.workspace.root, text)
                    self._add_message("assistant", f"Записано в память проекта: `{target.name}`")
                except Exception as exc:
                    self._add_message("assistant", f"Ошибка: {exc}")
                return
            text = load_memory(self.workspace.root).strip()
            if not text:
                self._add_message("assistant", "Память проекта пуста. Добавить: `/memory add <текст>` (файл NANOCODE.md).")
                return
            self._add_message("assistant", "Память проекта:\n```\n" + text[:6000] + "\n```")
            return
        if cmd == "/checkpoint":
            from .tools import list_checkpoints
            parts = arg.split(maxsplit=1)
            if parts and parts[0].lower() in ("rollback", "откат") and len(parts) > 1:
                cid = parts[1].strip()
                self.modal = {"type": "confirm", "title": "Откатить изменения?", "text": f"Контрольная точка: {cid}\nФайлы будут восстановлены из снимка.",
                              "action": "rollback", "arg": cid}
                return
            rows = list_checkpoints(self.workspace.root)
            if not rows:
                self._add_message("assistant", "Контрольных точек нет. Агент создаёт их сам перед изменениями и командой checkpoint.")
                return
            lines = [f"  {m.get('id')} · {m.get('created_at', '')} · {m.get('label', '')} · файлов {len(m.get('files') or {})}" for m in rows[-25:]]
            self._add_message("assistant", "Контрольные точки (откат: `/checkpoint rollback <id>`):\n```\n" + "\n".join(lines) + "\n```")
            return
        if cmd == "/diff":
            try:
                proc = subprocess.run(["git", "diff", "HEAD", "--stat"], cwd=str(self.workspace.root), capture_output=True, text=True, timeout=15)
                out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            except Exception as exc:  # noqa: BLE001
                out = str(exc)
            self._add_message("assistant", "Изменения (git diff --stat):\n```\n" + (out or "Изменений нет или папка не git-репозиторий.") + "\n```")
            return
        self._set_status(f"Неизвестная команда {cmd}. Введите /help")

    def _cmd_ls(self, arg: str) -> None:
        try:
            dirs, files = self.workspace.list_dir(arg or ".")
        except WorkspaceError as exc:
            self._add_message("assistant", f"Ошибка: {exc}")
            return
        lines = [f"Папка: {self.workspace.root if not arg else arg}"]
        lines += [f"  {d}/" for d in dirs]
        lines += [f"  {f}" for f in files]
        self._add_message("assistant", "```\n" + "\n".join(lines) + "\n```")

    def _cmd_read(self, arg: str) -> None:
        if not arg:
            self._set_status("Использование: /read <файл>")
            return
        try:
            content = self.workspace.read_text(arg)
        except WorkspaceError as exc:
            self._add_message("assistant", f"Ошибка: {exc}")
            return
        ext = Path(arg).suffix.lstrip(".") or "text"
        snippet = content[:12000]
        self._add_message("assistant", f"Файл `{arg}`:\n```{ext}\n{snippet}\n```")
        self._last_code = snippet

    def _cmd_find(self, arg: str) -> None:
        if not arg:
            self._set_status("Использование: /find <текст>")
            return
        hits = self.workspace.find_text(arg)
        if not hits:
            self._add_message("assistant", f"Совпадений не найдено: `{arg}`")
            return
        self._add_message("assistant", f"Найдено совпадений: {len(hits)}\n```\n" + "\n".join(hits) + "\n```")

    def _cmd_mv(self, arg: str) -> None:
        parts = arg.split()
        if len(parts) != 2:
            self._set_status("Использование: /mv <файл> <новое_имя>")
            return
        try:
            path = self.workspace.rename(parts[0], parts[1])
        except WorkspaceError as exc:
            self._add_message("assistant", f"Ошибка: {exc}")
            return
        self._add_message("assistant", f"Файл переименован: `{parts[0]}` → `{parts[1]}`")

    def _cmd_rm(self, arg: str) -> None:
        if not arg:
            self._set_status("Использование: /rm <файл>")
            return
        if not self.workspace.resolve(arg).exists():
            self._add_message("assistant", f"Ошибка: файл не найден: {arg}")
            return
        self.modal = {"type": "confirm", "title": "Удалить файл?", "text": f"Файл: {arg}\nДействие нельзя отменить.",
                      "action": "rm", "arg": arg}
        self._set_status("Нужно подтверждение")

    def _rollback_worker(self, cid: str) -> None:
        from .tools import rollback_checkpoint
        try:
            result = rollback_checkpoint(self.workspace.root, cid)
            self.q.put(("files_note", result))
        except Exception as exc:  # noqa: BLE001
            self.q.put(("files_note", f"Ошибка отката: {exc}"))

    def _exec_rm(self, arg: str) -> None:
        try:
            self.workspace.delete(arg)
            self._add_message("assistant", f"Файл удалён: `{arg}`")
        except WorkspaceError as exc:
            self._add_message("assistant", f"Ошибка: {exc}")

    def _cmd_run(self, arg: str) -> None:
        if not arg:
            self._set_status("Использование: /run <команда>")
            return
        lowered = arg.lower()
        if any(bad in lowered for bad in DANGEROUS):
            self.modal = {"type": "confirm", "title": "Опасная команда", "text": f"Команда: {arg}\nОна может повредить систему. Выполнить?",
                          "action": "run", "arg": arg}
            return
        if "sudo" in lowered.split():
            self.modal = {"type": "confirm", "title": "Команда с sudo", "text": f"Команда: {arg}\nЗапустить с правами администратора?",
                          "action": "run", "arg": arg}
            return
        self._run_command(arg)

    def _run_command(self, cmd: str) -> None:
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        op = self._op(f"$ {cmd[:60]}")
        threading.Thread(target=self._run_worker, args=(cmd, op), daemon=True).start()

    def _run_worker(self, cmd: str, op: int) -> None:
        q = self.q
        cancel = self.cancel
        assert cancel is not None
        proc = None
        try:
            proc = subprocess.Popen(
                shell_for_command(cmd),
                cwd=str(self.workspace.root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, start_new_session=True,
            )
            q.put(("op_live", op, f"$ {cmd[:60]}"))
            out_chunks: list[str] = []
            deadline = time.time() + 120
            while True:
                if cancel.is_set():
                    self._kill(proc)
                    break
                try:
                    line = proc.stdout.readline() if proc.stdout else ""
                except Exception:
                    line = ""
                if line:
                    out_chunks.append(line)
                if proc.poll() is not None:
                    if proc.stdout:
                        rest = proc.stdout.read()
                        if rest:
                            out_chunks.append(rest)
                    break
                if time.time() > deadline:
                    self._kill(proc)
                    out_chunks.append("\n[таймаут 120 с]")
                    break
                if not line:
                    time.sleep(0.05)
            code = proc.poll()
            output = "".join(out_chunks).strip()
            if len(output) > 12000:
                output = output[:12000] + "\n… (обрезано)"
            if cancel.is_set() and code not in (0,):
                self._op_done(op, "✕", f"$ {cmd[:60]} — остановлено")
            elif code == 0:
                self._op_done(op, "✓", f"$ {cmd[:60]}")
            else:
                self._op_done(op, "✕", f"$ {cmd[:60]} — код {code}")
            block = f"```\n$ {cmd}\n{output or '(нет вывода)'}\n```"
            q.put(("tool_message", block, code))
        except Exception as exc:
            self._op_done(op, "✕", f"$ {cmd[:60]} — ошибка")
            q.put(("tool_message", f"Ошибка выполнения: {exc}", 1))

    @staticmethod
    def _kill(proc) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass

    def _cmd_test(self, arg: str) -> None:
        if shutil.which("pytest") and (self.workspace.root / "pytest.ini").exists() or (self.workspace.root / "tests").is_dir():
            cmd = "python3 -m pytest -q" if shutil.which("pytest") else "python3 -m unittest discover -s tests -t . -v"
            if arg:
                cmd += " " + arg
        else:
            cmd = "python3 -m unittest discover -s tests -t . -v"
        self._run_command(cmd)

    def _cmd_create(self, arg: str) -> None:
        parts = arg.split(maxsplit=1)
        if len(parts) < 2:
            self._set_status("Использование: /create <файл> <описание>")
            return
        relative, desc = parts
        self._ai_file_action("create", relative, desc)

    def _cmd_edit(self, arg: str) -> None:
        parts = arg.split(maxsplit=1)
        if len(parts) < 2:
            self._set_status("Использование: /edit <файл> <инструкция>")
            return
        relative, instruction = parts
        self._ai_file_action("edit", relative, instruction)

    def _ai_file_action(self, mode: str, relative: str, instruction: str) -> None:
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        show = "генерация ИИ" if mode == "create" else "изменение ИИ"
        op = self._op(f"Файл {relative}: {show}")
        threading.Thread(
            target=self._file_worker, args=(mode, relative, instruction, op), daemon=True
        ).start()

    def _file_worker(self, mode: str, relative: str, instruction: str, op: int) -> None:
        q = self.q
        try:
            if self.pool is None:
                raise AIError("Модель недоступна. Проверьте сеть или настройки.")
            if mode == "edit":
                text, route = edit_file_content(self.pool, self.workspace, relative, instruction)
            else:
                text, route = generate_file_content(self.pool, self.workspace, relative, instruction)
            if not text.strip():
                raise AIError("ИИ вернул пустой файл.")
            self.workspace.write_text(relative, text)
            self._op_done(op, "✓", f"Файл {relative}: сохранён")
            q.put(("files_begin", [relative]))
            q.put(("file_created", relative))
            q.put(("files_end", [relative], []))
        except (AIError, WorkspaceError, OSError) as exc:
            self._op_done(op, "✕", f"Файл {relative}: ошибка")
            q.put(("tool_message", f"Ошибка: {exc}", 1))

    def _cmd_tree(self, arg: str) -> None:
        depth = 4
        if arg.strip().isdigit():
            depth = max(1, min(8, int(arg.strip())))
        names = self.workspace.list_tree(max_depth=depth)
        lines = [f"Папка: {self.workspace.root}", f"Файлов: {len(names)}"]
        lines += [f"  {name}" for name in names[:300]]
        self._add_message("assistant", "```\n" + "\n".join(lines) + "\n```")

    def _cmd_mkdir(self, arg: str) -> None:
        if not arg.strip():
            self._set_status("Использование: /mkdir <папка>")
            return
        try:
            path = self.workspace.mkdir(arg.strip())
        except WorkspaceError as exc:
            self._add_message("assistant", f"Ошибка: {exc}")
            return
        self._add_message("assistant", f"Папка создана: `{path}`")

    def _cmd_pkg(self, arg: str) -> None:
        if not arg.strip():
            self._set_status("Использование: /pkg <имя> · /pkg pip <пакет> · /pkg npm <пакет>")
            return
        parts = arg.split(maxsplit=1)
        kind = "system"
        name = arg.strip()
        if parts[0].lower() in ("pip", "pypi") and len(parts) == 2:
            kind, name = "pip", parts[1].strip()
        elif parts[0].lower() == "npm" and len(parts) == 2:
            kind, name = "npm", parts[1].strip()
        if kind == "system":
            if not _PKG_RE.fullmatch(name):
                self._add_message("assistant", "Ошибка: недопустимое имя пакета.")
                return
            self.modal = {
                "type": "confirm",
                "title": "Установить пакет?",
                "text": f"Пакет: {name}\nМенеджер определится сам: pacman, pkg (Termux), apt, dnf и другие.",
                "action": "pkg",
                "arg": name,
            }
            self._set_status("Нужно подтверждение")
            return
        self._pkg_run(kind, name)

    def _pkg_run(self, kind: str, name: str) -> None:
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        if kind == "pip" and not _PIP_RE.fullmatch(name):
            self._add_message("assistant", "Ошибка: недопустимое имя пакета pip.")
            return
        if kind == "npm" and not _NPM_RE.fullmatch(name):
            self._add_message("assistant", "Ошибка: недопустимое имя пакета npm.")
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        op = self._op(f"Установка пакета {name}")
        threading.Thread(target=self._pkg_worker, args=(kind, name, op), daemon=True).start()

    def _pkg_worker(self, kind: str, name: str, op: int) -> None:
        q = self.q
        try:
            if kind == "system":
                result = Installer().install_generic(name)
                if result.ok:
                    self._op_done(op, "✓", f"Пакет {name}: установлен")
                    q.put(("tool_message", f"Пакет установлен: `{name}`\n{result.message}", 0))
                else:
                    self._op_done(op, "✕", f"Пакет {name}: ошибка")
                    q.put(("tool_message", f"Не удалось установить `{name}`: {result.message}", 1))
                return
            if kind == "pip":
                argv = [sys.executable, "-m", "pip", "install", name]
                if "com.termux" not in sys.prefix:
                    argv.insert(4, "--user")
            else:
                if not shutil.which("npm"):
                    raise RuntimeError("npm не найден. Установите Node.js (Termux: pkg install nodejs).")
                argv = ["npm", "install", "-g", name]
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=300, cwd=str(self.workspace.root)
            )
            output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            block = f"```\n$ {' '.join(argv)}\n{(output or '(нет вывода)')[-1200:]}\n```"
            if proc.returncode == 0:
                self._op_done(op, "✓", f"Пакет {name}: установлен")
                q.put(("tool_message", block, 0))
            else:
                self._op_done(op, "✕", f"Пакет {name}: код {proc.returncode}")
                q.put(("tool_message", f"Ошибка установки `{name}` (код {proc.returncode}).\n{block}", 1))
        except Exception as exc:
            self._op_done(op, "✕", f"Пакет {name}: ошибка")
            q.put(("tool_message", f"Ошибка: {exc}", 1))

    def _cmd_download(self, arg: str) -> None:
        parts = arg.split(maxsplit=1)
        if not parts or not parts[0].startswith(("http://", "https://")):
            self._set_status("Использование: /download <ссылка> [файл или папка]")
            return
        url = parts[0]
        dest = parts[1].strip() if len(parts) > 1 else ""
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        op = self._op(f"Скачивание {short(url, 60)}")
        threading.Thread(target=self._download_worker, args=(url, dest, op), daemon=True).start()

    def _download_worker(self, url: str, dest: str, op: int) -> None:
        q = self.q
        last = [0.0]

        def on_progress(done: int, total: int | None) -> None:
            now = time.monotonic()
            if now - last[0] < 0.2 and done != total:
                return
            last[0] = now
            if total:
                text = f"Скачивание: {done * 100 // total}% · {human_size(done)} из {human_size(total)}"
            else:
                text = f"Скачивание: {human_size(done)}"
            q.put(("op_live", op, text))

        try:
            target, size = download_file(url, self.workspace, dest, progress=on_progress)
            rel = target.relative_to(self.workspace.root)
            self._op_done(op, "✓", f"Скачано: {rel}")
            q.put(("tool_message", f"Файл скачан: `{rel}` ({human_size(size)})\n\nСсылка: {url}", 0))
        except DownloadError as exc:
            self._op_fail(op)
            q.put(("tool_message", f"Не удалось скачать файл: {exc}", 1))
        except Exception as exc:
            self._op_fail(op)
            q.put(("tool_message", f"Ошибка загрузки: {short(exc, 160)}", 1))

    def _gh_client(self) -> GitHubClient:
        if not self.cfg.github_token:
            raise GitHubError("Токен GitHub не задан. Введите /gh token")
        return GitHubClient(self.cfg.github_token)

    def _gh_repo_arg(self, text: str) -> tuple[str, str]:
        tokens = text.split()
        if tokens and "/" in tokens[0]:
            return tokens[0], (tokens[1] if len(tokens) > 1 else "")
        if self.cfg.github_repo:
            return self.cfg.github_repo, (tokens[0] if tokens else "")
        raise GitHubError("Укажите репозиторий: владелец/репо")

    def _cmd_github(self, arg: str) -> None:
        parts = arg.strip().split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        if action in ("", "help"):
            self._add_message("assistant", GITHUB_HELP)
            return
        if action == "token":
            if rest:
                self.cfg.github_token = rest.strip()
                try:
                    save_config(self.cfg)
                except Exception as exc:
                    self._add_message("assistant", f"Ошибка: {exc}")
                    return
                self._add_message("assistant", "Токен GitHub сохранён (права 600).")
            else:
                self._open_prompt("Токен GitHub (ввод скрыт)", "", "github_token", secret=True)
            return
        if action == "push":
            self._gh_push(rest)
            return
        self._start_gh_worker(action, rest)

    def _gh_push(self, rest: str) -> None:
        tokens = rest.split(maxsplit=1)
        if not tokens:
            self._set_status("Использование: /gh push <владелец/репо> <сообщение коммита>")
            return
        if "/" in tokens[0]:
            repo = tokens[0]
            message = tokens[1].strip() if len(tokens) > 1 else ""
        else:
            repo = self.cfg.github_repo
            message = rest.strip()
        if not repo:
            self._add_message("assistant", "Укажите репозиторий: /gh push владелец/репо <сообщение коммита>")
            return
        if not message:
            self._set_status("Укажите сообщение коммита")
            return
        files = collect_workspace_files(self.workspace)
        if not files:
            self._add_message("assistant", "В папке нет текстовых файлов для коммита.")
            return
        self.modal = {
            "type": "confirm",
            "title": "Коммит в GitHub",
            "text": f"Репозиторий: {repo}\nФайлов: {len(files)}\nСообщение: {message[:60]}",
            "action": "gh_push",
            "arg": f"{repo}\t{message}",
        }
        self._set_status("Нужно подтверждение")

    def _start_gh_worker(self, action: str, rest: str) -> None:
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        self.busy = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        op = self._op(f"GitHub: {action}")
        threading.Thread(target=self._github_worker, args=(action, rest, op), daemon=True).start()

    def _github_worker(self, action: str, rest: str, op: int) -> None:
        q = self.q
        try:
            client = self._gh_client()
            if action == "status":
                user = client.whoami()
                text = f"GitHub: {user['login']}" + (f" ({user['name']})" if user["name"] else "")
                if user.get("html_url"):
                    text += f"\n{user['html_url']} · публичных репозиториев: {user['public_repos']}"
            elif action == "repos":
                repos = client.list_repos(limit=30)
                if not repos:
                    text = "Репозиториев не найдено."
                else:
                    lines = []
                    for repo in repos:
                        mark = "🔒" if repo["private"] else "  "
                        line = f"{mark} {repo['full_name']} [{repo['default_branch']}]"
                        if repo["description"]:
                            line += f" — {repo['description'][:60]}"
                        lines.append(line)
                    text = "Репозитории GitHub:\n" + "\n".join(lines)
            elif action == "branches":
                repo, _extra = self._gh_repo_arg(rest)
                text = f"Ветки {repo}:\n" + "\n".join("  " + b for b in client.list_branches(repo))
            elif action == "commits":
                repo, branch = self._gh_repo_arg(rest)
                commits = client.list_commits(repo, branch=branch or None, per_page=10)
                head = f"Коммиты {repo}" + (f" [{branch}]" if branch else "") + ":"
                if commits:
                    text = head + "\n" + "\n".join(
                        f"  {c['sha'][:7]} {c['date'][:10]} {c['author']}: {c['message']}" for c in commits
                    )
                else:
                    text = head + "\n  (коммитов нет)"
            elif action == "get":
                parts = rest.split(maxsplit=1)
                if len(parts) < 2:
                    raise GitHubError("Использование: /gh get <репо> <путь>")
                repo, _extra = self._gh_repo_arg(parts[0])
                path = parts[1].strip()
                content = client.get_file(repo, path)
                self._op_done(op, "✓", f"GitHub: {action}")
                q.put(("tool_message", f"`{path}` из {repo}:\n```\n{content[:6000]}\n```", 0))
                return
            elif action == "push":
                fixed = rest.split("\t", 1)
                repo = fixed[0]
                message = fixed[1] if len(fixed) > 1 else "Update from NanoCode"
                files = collect_workspace_files(self.workspace)
                result = client.push_files(repo, files, message or "Update from NanoCode")
                text = (
                    f"Коммит {str(result.get('commit') or '')[:7]} в {result.get('branch')} ({repo})\n"
                    f"Файлов: {len(result.get('files', []))}"
                )
                if result.get("url"):
                    text += f"\n{result['url']}"
            elif action == "branch":
                tokens = rest.split()
                repo, _extra = self._gh_repo_arg(tokens[0] if tokens else "")
                if len(tokens) < 2:
                    raise GitHubError("Использование: /gh branch <репо> <имя> [от]")
                src = tokens[2] if len(tokens) > 2 else None
                res = client.create_branch(repo, tokens[1], from_branch=src)
                text = f"Ветка создана: {res['branch']} от {res['from']} ({res['sha'][:7]})"
            elif action == "pr":
                parts = rest.split(maxsplit=2)
                repo, _extra = self._gh_repo_arg(parts[0] if parts else "")
                if len(parts) < 3:
                    raise GitHubError("Использование: /gh pr <репо> <заголовок> <ветка>")
                res = client.create_pr(repo, parts[1], parts[2].split()[0])
                text = f"Pull request #{res['number']} создан: {res['url']}"
            elif action == "create-repo":
                tokens = rest.split()
                if not tokens:
                    raise GitHubError("Использование: /gh create-repo <имя> [private]")
                res = client.create_repo(tokens[0], private="private" in rest.lower())
                if not self.cfg.github_repo:
                    self.cfg.github_repo = res["full_name"]
                    save_config(self.cfg)
                text = f"Репозиторий создан: {res['full_name']} ({res['html_url']})"
            else:
                raise GitHubError("Неизвестное действие. Введите /gh для справки.")
            self._op_done(op, "✓", f"GitHub: {action}")
            q.put(("tool_message", text, 0))
        except (GitHubError, WorkspaceError, OSError) as exc:
            self._op_done(op, "✕", f"GitHub: {action} — ошибка")
            q.put(("tool_message", f"Ошибка GitHub: {exc}", 1))

    def _start_search(self, query: str) -> None:
        if self.busy:
            self._set_status("Дождитесь завершения текущей операции")
            return
        self.busy = True
        self.searching = True
        self.busy_start = time.perf_counter()
        self.cancel = threading.Event()
        op = self._op(f"Поиск в интернете: {query[:50]}")
        threading.Thread(target=self._search_worker, args=(query, op), daemon=True).start()

    def _search_worker(self, query: str, op: int) -> None:
        q = self.q
        try:
            results = search_web_checked(query, max_results=10, provider=self.cfg.search_provider,
                                         timeout=self.cfg.search_timeout)
            self._op_done(op, "✓", f"Поиск: {query[:40]} — источников {len(results)}")
            if not results:
                q.put(("search_done", f"Поиск «{query}» не дал результатов.", 0))
                return
            lines = [f"Поиск: «{query}»", f"Найдено источников: {len(results)}"]
            for i, r in enumerate(results, 1):
                lines.append(f"{i}. {r['title']}\n   {r['url']}\n   {r['snippet'][:240]}")
            q.put(("search_done", "\n".join(lines), 0))
        except SearchError as exc:
            self._op_done(op, "✕", f"Поиск: {exc}")
            q.put(("search_done", f"Ошибка поиска: {exc}", 1))

    # ------------------------------------------------------------- modals
    def _open_details(self, key: str) -> None:
        self.modal = {"type": "details", "key": key, "scroll": 0}

    def _open_settings(self) -> None:
        self.modal = {"type": "settings", "index": 0}

    def _open_models(self) -> None:
        if self.modal and self.modal.get("type") == "models" and self.modal.get("loaded"):
            return
        self.modal = {"type": "models", "index": 0, "items": [("auto", "Авто: бесплатный пул моделей")], "loaded": False}
        threading.Thread(target=self._models_worker, daemon=True).start()

    def _models_worker(self) -> None:
        items: list[tuple[str, str]] = [("auto", "Авто: бесплатный пул моделей")]
        notes: list[str] = []
        try:
            from .ai import OpenRouterProvider, OllamaProvider
            if self.cfg.openrouter_api_key:
                prov = OpenRouterProvider(self.cfg.openrouter_base, self.cfg.openrouter_api_key, timeout=10)
                for m in prov.list_free_models()[:40]:
                    items.append((m, f"OpenRouter · {m}"))
            else:
                notes.append("OpenRouter: ключ не задан")
        except Exception as exc:
            notes.append(f"OpenRouter: {str(exc)[:80]}")
        try:
            from .ai import OllamaProvider
            for m in OllamaProvider(self.cfg.ollama_base, timeout=2).list_models():
                items.append((f"ollama:{m}", f"Ollama · {m}"))
        except Exception:
            notes.append("Ollama: не запущен")
        try:
            from .ai import EXTRA_PROVIDER_SPECS, OpenAICompatProvider
            for name, cls, key_field, base_field, default_base, default_models in EXTRA_PROVIDER_SPECS:
                key = getattr(self.cfg, key_field, None)
                if not key:
                    continue
                prov = cls(getattr(self.cfg, base_field, default_base), key, timeout=8)
                models = []
                try:
                    models = prov.list_models()
                except Exception:
                    models = []
                if not models:
                    models = list(default_models)
                for m in models[:20]:
                    items.append((f"{name}:{m}", f"{getattr(prov, 'label', name)} · {m}"))
            del OpenAICompatProvider
        except Exception:
            pass
        try:
            from .ai import keyless_model_items
            for model, label in keyless_model_items():
                items.append((f"keyless:{model}", f"{label} · {model} (без ключа)"))
        except Exception:
            pass
        items.append(("pollinations:openai-fast", "Pollinations · openai-fast (без ключа)"))
        self.q.put(("models", items, notes))

    def _open_chats(self) -> None:
        self.modal = {"type": "chats", "index": 0}

    def _open_files(self) -> None:
        self.modal = {"type": "files", "path": self.workspace.root, "index": 0, "hidden": False, "entries": None,
                      "scroll": 0, "pick_file": True}

    def _open_prompt(self, title: str, value: str, action: str, *, secret: bool = False) -> None:
        self.modal = {"type": "prompt", "title": title, "value": value, "action": action, "secret": secret}

    # ------------------------------------------------------------- main loop
    def run(self) -> int:
        os.environ.setdefault("ESCDELAY", "25")
        try:
            curses.wrapper(self._main)
            return 0
        except SystemExit as exc:
            return int(exc.code or 0)

    def _main(self, stdscr) -> None:
        self.stdscr = stdscr
        curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.nodelay(True)
        stdscr.timeout(60)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except curses.error:
            pass
        try:
            curses.start_color()
            curses.use_default_colors()
        except curses.error:
            pass
        self._apply_theme()
        # enable bracketed paste
        self._raw_write("\033[?2004h")
        try:
            if self.workspace_ready:
                self._open_modes(startup=True)
            else:
                last = self.cfg.last_project
                self.modal = {"type": "picker", "path": Path(last) if last and os.path.isdir(last) else Path(os.getcwd()),
                              "index": 0, "hidden": False, "entries": None, "scroll": 0,
                              "offer_last": last if last and os.path.isdir(last) else None,
                              "startup": True, "after": "modes"}
            self._start_background()
            while True:
                self._drain()
                self._render()
                try:
                    ch = stdscr.get_wch()
                except curses.error:
                    ch = None
                except KeyboardInterrupt:
                    if self.busy:
                        self.stop_generation()
                        continue
                    break
                if ch is None:
                    continue
                self._handle_key(ch)
        finally:
            self._raw_write("\033[?2004l\033[?25h")
            if self.busy:
                self.stop_generation()
            self._save()

    def _raw_write(self, text: str) -> None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:
            pass

    def _drain(self) -> None:
        while True:
            try:
                event = self.q.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            if kind == "delta":
                _k, msg, chunk = event
                msg["content"] += chunk
                self._stream_chars += len(chunk)
                self.dirty_chat = True
                self._note_new_content()
            elif kind == "done":
                _k, msg, text, stopped = event
                self._finalize_files_card()
                if text and not msg["content"]:
                    msg["content"] = text
                if stopped and msg["content"]:
                    msg["content"] = msg["content"].rstrip() + "\n\n*Генерация остановлена.*"
                if not msg["content"] and not self._turn_files:
                    msg["content"] = "*(пустой ответ)*"
                if msg["content"] and not self._turn_files:
                    msg["content"] = self._compact_block_notes(msg["content"])
                self._last_code = ""
                blocks = extract_code_blocks(msg["content"])
                if blocks:
                    self._last_code = blocks[-1]
                total = time.perf_counter() - self.busy_start
                self._last_elapsed = total
                if self._stream_chars:
                    self._perf_tps = max(1, self._stream_chars // 4) / max(0.2, total)
                self.busy = False
                self.busy_start = 0.0
                self.active_resp = None
                self._cat_override = "success" if not stopped else None
                self._cat_until = time.time() + 2.0
                self._note_new_content()
                self._set_status(f"Готово за {total:.1f} с · /copy копирует последний код", 6)
                self._save()
            elif kind == "error":
                _k, msg, err = event
                self._finalize_files_card()
                # Keep the error visible in the chat, not only in the status line.
                if msg["content"]:
                    msg["content"] = (msg["content"] + f"\n\n**Ошибка:** {err}").strip()
                else:
                    msg["content"] = f"**Ошибка:** {err}"
                msg["error"] = True
                self.dirty_chat = True
                if self.busy_start:
                    self._last_elapsed = time.perf_counter() - self.busy_start
                self.busy = False
                self.busy_start = 0.0
                self.active_resp = None
                self._cat_override = "error"
                self._cat_until = time.time() + 2.5
                self._save()
                self._set_status(f"Ошибка: {err}"[:120], 12)
            elif kind == "wait":
                self._set_status(event[1], 95)
            elif kind == "notice":
                self._set_status(event[1], 12)
            elif kind == "files_note":
                self._add_message("assistant", event[1])
                self._set_status(event[1].splitlines()[0], 6)
            elif kind == "file_new":
                path = event[1]
                action = event[2] if len(event) > 2 else "created"
                msg = getattr(self, "_last_files", None)
                if msg is None or msg.get("done"):
                    msg = {
                        "role": "files",
                        "title": "Creating files" if action == "created" else "Changing files",
                        "files": [],
                        "done": False,
                        "errors": [],
                        "time": time.time(),
                    }
                    self.chat["messages"].append(msg)
                    self._last_files = msg
                existing = next((item for item in msg["files"] if item.get("path") == path), None)
                if existing is None:
                    msg["files"].append({"path": path, "done": False, "error": "", "action": action})
                else:
                    # The same path changed again (e.g. created then deleted):
                    # show the latest real action, not the old one.
                    existing["action"] = action
                    existing["done"] = False
                    existing["error"] = ""
                    if action == "deleted":
                        msg["title"] = "Changing files"
                        msg["done"] = False
                self._turn_files = True
                self._changed_files.add(path)
                self.dirty_chat = True
                self._note_new_content()
            elif kind == "ask_confirm":
                _, cmd, reason, req = event
                self.modal = {
                    "type": "confirm",
                    "title": "Подтвердить действие ИИ?",
                    "text": f"{reason}:\n{cmd}",
                    "action": "agent_confirm",
                    "arg": req,
                }
                self._set_status("Агент ждёт подтверждения действия", 30)
            elif kind == "files_begin":
                paths = list(event[1])
                msg = {
                    "role": "files",
                    "title": "Creating files",
                    "files": [{"path": path, "done": False, "error": ""} for path in paths],
                    "done": False,
                    "errors": [],
                    "time": time.time(),
                }
                self.chat["messages"].append(msg)
                self._last_files = msg
                self._turn_files = True
                for item in msg["files"]:
                    self._changed_files.add(item["path"])
                self.dirty_chat = True
                self._note_new_content()
            elif kind == "file_created":
                msg = self._last_files
                if msg is not None:
                    for item in msg["files"]:
                        if item["path"] == event[1] and not item["done"]:
                            item["done"] = True
                            break
                    self.dirty_chat = True
            elif kind == "file_error":
                msg = self._last_files
                if msg is not None:
                    for item in msg["files"]:
                        if item["path"] == event[1] and not item["done"]:
                            item["done"] = True
                            item["error"] = event[2]
                            break
                    msg["errors"].append(event[2])
                    self.dirty_chat = True
            elif kind == "files_end":
                msg = self._last_files
                if msg is not None:
                    for item in msg["files"]:
                        item["done"] = True
                    msg["done"] = True
                    msg["title"] = "Files created"
                    for item in msg["files"]:
                        if not item.get("error"):
                            self._changed_files.add(item["path"])
                    self._last_files = None
                    self.dirty_chat = True
                    count = len(msg["files"])
                    self._set_status(f"Создание файлов завершено: {count}", 6)
                    self._save()
            elif kind == "search_note":
                self._add_message("assistant", event[1], save=False)
            elif kind == "tool_message":
                self._add_message("assistant", event[1])
                if self.busy_start:
                    self._last_elapsed = time.perf_counter() - self.busy_start
                    self._cat_override = "success" if len(event) < 3 or event[2] == 0 else "error"
                    self._cat_until = time.time() + 2.0
                self.busy = False
                self.busy_start = 0.0
            elif kind == "search_done":
                self._add_message("assistant", event[1])
                if self.busy_start:
                    self._last_elapsed = time.perf_counter() - self.busy_start
                self.busy = False
                self.searching = False
                self.busy_start = 0.0
            elif kind == "stats":
                self.sysinfo = event[1]
            elif kind == "pool":
                self.pool = event[1]
                if self.pool is not None:
                    self.pool_state = "● Online"
                else:
                    self.pool_state = "○ Offline"
                    self._set_status("Нет доступных ИИ-моделей. Проверьте сеть или /model", 8)
                self._pool_model()
                if self.pool is not None:
                    self._fetch_context_window()
            elif kind == "models":
                if self.modal and self.modal.get("type") == "models":
                    self.modal["items"] = event[1]
                    self.modal["notes"] = event[2]
                    self.modal["loaded"] = True
            elif kind == "op_live":
                self._set_status(event[2], 20)

    # ------------------------------------------------------------- keyboard
    def _handle_key(self, ch) -> None:
        if self.modal is not None:
            self._modal_key(ch)
            return
        self._pool_model()
        if isinstance(ch, int):
            if ch == curses.KEY_RESIZE:
                return
            if ch == curses.KEY_MOUSE:
                self._mouse()
                return
            if ch == curses.KEY_UP:
                if self.focus == "chat":
                    self.chat_scroll += 1
                    self.chat_auto = False
                else:
                    self._refresh_autocomplete()
                    if self.ac_items:
                        self.ac_index = (self.ac_index - 1) % len(self.ac_items)
                    elif self.editor.row == 0 and self._history_move(-1):
                        pass
                    else:
                        self.editor.up()
                return
            if ch == curses.KEY_DOWN:
                if self.focus == "chat":
                    self.chat_scroll = max(0, self.chat_scroll - 1)
                    if self.chat_scroll == 0:
                        self._follow_bottom()
                    else:
                        self.chat_auto = False
                else:
                    self._refresh_autocomplete()
                    if self.ac_items:
                        self.ac_index = (self.ac_index + 1) % len(self.ac_items)
                    elif self.editor.row == len(self.editor.lines) - 1 and self._history_move(1):
                        pass
                    else:
                        self.editor.down()
                return
            if ch in (curses.KEY_LEFT, curses.KEY_RIGHT):
                if self.focus == "input":
                    self.editor.left() if ch == curses.KEY_LEFT else self.editor.right()
                return
            if ch == curses.KEY_HOME:
                if self.focus == "chat":
                    self.chat_scroll += 1000
                    self.chat_auto = False
                else:
                    self.editor.home()
                return
            if ch == curses.KEY_END:
                if self.focus == "chat":
                    self._follow_bottom()
                else:
                    self.editor.end()
                return
            if ch == curses.KEY_PPAGE:
                self.chat_scroll += 10
                self.chat_auto = False
                return
            if ch == curses.KEY_NPAGE:
                self.chat_scroll = max(0, self.chat_scroll - 10)
                if self.chat_scroll == 0:
                    self._follow_bottom()
                else:
                    self.chat_auto = False
                return
            if ch == curses.KEY_BACKSPACE:
                self.editor.backspace()
                return
            if ch == curses.KEY_DC:
                self.editor.delete()
                return
            if ch == curses.KEY_F1:
                self._open_help()
                return
            if ch == curses.KEY_F5:
                if self.busy:
                    self.stop_generation()
                return
            if ch == curses.KEY_F10:
                raise SystemExit(0)
            return
        # string key
        if self._paste:
            self._paste_key(ch)
            return
        if ch == "\x1b":
            self._escape_sequence()
            return
        if ch in ("\r", "\n"):
            if self.focus == "input":
                self._refresh_autocomplete()
                if self.ac_items:
                    typed = self.editor.text.strip()
                    picked = self.ac_items[self.ac_index][0].strip()
                    if typed != picked:
                        self._accept_autocomplete()
                        return
            self.send()
            return
        if ch == "\x02":  # Ctrl+B sidebar
            self.sidebar_visible = not self.sidebar_visible
            return
        if ch == "\x03":  # Ctrl+C
            if self.busy:
                self.stop_generation()
            else:
                raise KeyboardInterrupt
            return
        if ch == "\x04":  # Ctrl+D
            raise SystemExit(0)
        if ch == "\t":
            self._refresh_autocomplete()
            if self.focus == "input" and self.ac_items:
                self._accept_autocomplete()
            else:
                self.focus = "chat" if self.focus == "input" else "input"
            return
        if ch == "\x7f" or ch == "\b":
            self.editor.backspace()
            return
        if ch == "\x15":  # Ctrl+U clear line
            self.editor.clear()
            return
        if ch == "\x19":  # Ctrl+Y copy last code
            self._command("/copy")
            return
        if ch == "\x08":
            self.editor.backspace()
            return
        if ch == "\x06":  # Ctrl+F settings
            self._open_settings()
            return
        if ch == "\x0e":  # Ctrl+N new chat
            self._command("/new")
            return
        if ch == "\x13":  # Ctrl+S search
            self._open_settings()
            return
        if ch >= " ":
            self.editor.insert(ch)
            self.focus = "input"

    def _escape_sequence(self) -> None:
        """Read what follows ESC: recognize paste and Shift+Enter sequences."""
        if self.focus == "input" and getattr(self, "ac_items", []):
            # Esc hides the command suggestion popup first.
            self.ac_muted = self.editor.text
            self.ac_items = []
            self.ac_index = 0
            return
        stdscr = self.stdscr
        seq = ""
        stdscr.timeout(15)
        try:
            while len(seq) < 40:
                try:
                    c = stdscr.get_wch()
                except curses.error:
                    break
                if isinstance(c, int):
                    if c == curses.KEY_RESIZE:
                        continue
                    break
                seq += c
                if seq == "[200~":
                    self._paste = True
                    self._paste_buf = ""
                    return
                if seq.startswith("[200~"):
                    self._paste = True
                    self._paste_buf = seq[len("[200~"):]
                    return
                if seq in ("[13;2u", "[27;2;13~", "\r", "\n"):
                    self.editor.insert("\n")
                    return
                if len(seq) == 1 and seq not in ("[", "O"):
                    # Alt+Enter etc.
                    if seq in ("\r", "\n"):
                        self.editor.insert("\n")
                    return
                if seq.startswith("[") and seq[-1].isalpha() or seq.endswith("~"):
                    return
        finally:
            stdscr.timeout(60)

    def _paste_key(self, ch) -> None:
        # terminal sends ESC[201~ to end paste
        self._paste_buf += ch
        if "[201~" in self._paste_buf:
            data, _sep, rest = self._paste_buf.partition("[201~")
            data = data.replace("\x1b", "")
            self.editor.insert(data)
            self._paste = False
            self._paste_buf = ""
            if rest:
                self.editor.insert(rest.replace("\x1b", ""))
        elif len(self._paste_buf) > 100000:
            self.editor.insert(self._paste_buf.replace("\x1b", ""))
            self._paste = False
            self._paste_buf = ""

    def _mouse(self) -> None:
        try:
            _id, x, y, _z, bstate = curses.getmouse()
        except curses.error:
            return
        if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
            if self.modal and self.modal.get("type") in ("details", "models", "chats", "settings", "files", "picker", "help", "mounts"):
                self.modal["scroll"] = max(0, self.modal.get("scroll", 0) - 2)
                if "index" in self.modal:
                    self.modal["index"] = max(0, self.modal["index"] - 2)
            else:
                self.chat_scroll += 3
                self.chat_auto = False
            return
        if bstate & getattr(curses, "BUTTON5_PRESSED", 0):
            if self.modal and self.modal.get("type") in ("details", "models", "chats", "settings", "files", "picker", "help", "mounts"):
                self.modal["scroll"] = self.modal.get("scroll", 0) + 2
                if "index" in self.modal:
                    self.modal["index"] = self.modal["index"] + 2
            else:
                self.chat_scroll = max(0, self.chat_scroll - 3)
                if self.chat_scroll == 0:
                    self._follow_bottom()
                else:
                    self.chat_auto = False
            return
        if not (bstate & getattr(curses, "BUTTON1_PRESSED", 0) or bstate & getattr(curses, "BUTTON1_CLICKED", 0)):
            return
        if self.modal is not None:
            self._modal_click(x, y)
            return
        for y0, y1, x0, x1, action in self.clickables:
            if y0 <= y <= y1 and x0 <= x <= x1:
                if action == "stop":
                    self.stop_generation()
                elif action == "send":
                    self.send()
                elif action == "files":
                    self._open_files()
                elif action == "model":
                    self._open_models()
                elif action == "mode":
                    self._open_modes()
                elif action == "log":
                    self._toggle_log()
                elif action == "chatbar":
                    self._chatbar_click(y)
                elif action == "newmsgs":
                    self._follow_bottom()
                elif action.startswith("copy:"):
                    self._copy_message(int(action.split(":", 1)[1]))
                elif action.startswith("ac:"):
                    self._accept_autocomplete(int(action.split(":", 1)[1]))
                elif action.startswith("detail:"):
                    self._open_details(action.split(":", 1)[1])
                elif action == "input":
                    self.focus = "input"
                return
        self.focus = "input"

    def _modal_click(self, x: int, y: int) -> None:
        for y0, y1, x0, x1, action in getattr(self, "_modal_clicks", []):
            if y0 <= y <= y1 and x0 <= x <= x1:
                if action == "close":
                    self.modal = None
                elif action.startswith("helptab:"):
                    if self.modal is not None and self.modal.get("type") == "help":
                        self.modal["tab"] = int(action.split(":", 1)[1]) % len(HELP_TABS)
                        self.modal["scroll"] = 0
                elif action.startswith("pick:"):
                    idx = int(action.split(":", 1)[1])
                    if self.modal is not None:
                        self.modal["index"] = idx
                        self._modal_key("\r")
                return

    # ---------------------------------------------------------------- modal
    def _modal_key(self, ch) -> None:
        modal = self.modal
        assert modal is not None
        mtype = modal["type"]
        if mtype == "help":
            self._help_key(ch)
            return
        if mtype == "details":
            if ch in ("\x1b", "q", "Q", "\r", "\n"):
                self.modal = None
            elif isinstance(ch, int) and ch in (curses.KEY_UP, curses.KEY_DOWN):
                modal["scroll"] = max(0, modal.get("scroll", 0) + (-1 if ch == curses.KEY_UP else 1))
            elif isinstance(ch, int) and ch == curses.KEY_MOUSE:
                self._mouse_modal_simple()
            return
        if mtype == "confirm":
            if isinstance(ch, str) and ch.lower() in ("y", "д"):
                action = modal["action"]
                arg = modal["arg"]
                self.modal = None
                if action == "rm":
                    self._exec_rm(arg)
                elif action == "run":
                    self._run_command(arg)
                elif action == "pkg":
                    self._pkg_run("system", arg)
                elif action == "gh_push":
                    self._start_gh_worker("push", arg)
                elif action == "agent_confirm" and isinstance(arg, dict):
                    arg["result"] = True
                    arg["event"].set()
                elif action == "rollback":
                    threading.Thread(target=self._rollback_worker, args=(arg,), daemon=True).start()
            elif isinstance(ch, str) and ch in ("\x1b", "q", "n", "н", "\r", "\n"):
                action = modal.get("action")
                arg = modal.get("arg")
                self.modal = None
                if action == "agent_confirm" and isinstance(arg, dict):
                    arg["result"] = False
                    arg["event"].set()
                self._set_status("Отменено")
            elif isinstance(ch, int) and ch == curses.KEY_MOUSE:
                self._mouse_modal_simple()
            return
        if mtype == "prompt":
            if ch == "\x1b":
                self.modal = None
                return
            if isinstance(ch, str) and ch in ("\r", "\n"):
                value = modal["value"].strip()
                action = modal["action"]
                self.modal = None
                if action == "rename_chat" and value:
                    self.chat["title"] = value[:60]
                    self._save()
                elif action == "api_url" and value:
                    self.cfg.openrouter_base = value.rstrip("/")
                    save_config(self.cfg)
                elif action == "api_key" and value:
                    self.cfg.openrouter_api_key = value
                    save_config(self.cfg)
                    self._set_status("Ключ сохранён (права 600)")
                elif action == "github_token" and value:
                    self.cfg.github_token = value
                    save_config(self.cfg)
                    self._set_status("Токен GitHub сохранён (права 600)")
                elif action == "new_title" and value:
                    self._new_chat(value[:60])
                    self._save()
                return
            if isinstance(ch, int):
                if ch == curses.KEY_BACKSPACE:
                    modal["value"] = modal["value"][:-1]
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if isinstance(ch, str):
                if ch in ("\x7f", "\b"):
                    modal["value"] = modal["value"][:-1]
                elif ch == "\x15":
                    modal["value"] = ""
                elif ch >= " ":
                    modal["value"] += ch
            return
        if mtype == "settings":
            items = self._settings_items()
            n = len(items)
            if isinstance(ch, int):
                if ch == curses.KEY_UP:
                    modal["index"] = (modal["index"] - 1) % n
                elif ch == curses.KEY_DOWN:
                    modal["index"] = (modal["index"] + 1) % n
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if ch in ("\x1b", "q"):
                self.modal = None
            elif ch in ("\r", "\n"):
                self._settings_activate()
            return
        if mtype in ("models", "chats"):
            items = self._modal_list(mtype)
            n = len(items)
            if isinstance(ch, int):
                if ch == curses.KEY_UP:
                    modal["index"] = max(0, modal.get("index", 0) - 1)
                    self._ensure_visible(mtype, len(items))
                elif ch == curses.KEY_DOWN:
                    modal["index"] = min(max(0, n - 1), modal.get("index", 0) + 1)
                    self._ensure_visible(mtype, len(items))
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if ch in ("\x1b", "q"):
                self.modal = None
            elif ch in ("\r", "\n") and items:
                idx = min(modal.get("index", 0), n - 1)
                if mtype == "models":
                    value = modal["items"][idx][0]
                    self.cfg.selected_model = "" if value == "auto" else value
                    save_config(self.cfg)
                    self._pool_model()
                    self.context_window = None
                    self.modal = None
                    self._set_status(f"Модель: {self.model_name}")
                    threading.Thread(target=self._fetch_context_window, daemon=True).start()
                else:
                    self.current_id = items[idx]["id"]
                    self.chat_scroll = 0
                    self.chat_auto = True
                    self.dirty_chat = True
                    self.modal = None
                    self._save()
            elif ch == "\x0e":  # Ctrl+N
                self.modal = None
                self._open_prompt("Название нового чата", "", "new_title")
            elif ch == "d" and mtype == "chats" and items:
                idx = min(modal.get("index", 0), n - 1)
                cid = items[idx]["id"]
                if len(self.chats) > 1:
                    self.chats = [c for c in self.chats if c["id"] != cid]
                    if self.current_id == cid:
                        self.current_id = self.chats[-1]["id"]
                    modal["index"] = min(modal.get("index", 0), len(self.chats) - 1)
                    self.dirty_chat = True
                    self._save()
            return
        if mtype == "modes":
            if isinstance(ch, int):
                if ch in (curses.KEY_UP, curses.KEY_DOWN):
                    step = -1 if ch == curses.KEY_UP else 1
                    modal["index"] = (modal.get("index", 0) + step) % len(MODE_ORDER)
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if ch == "\x1b":
                self.modal = None
                self._set_status(f"Режим: {mode_label(self.ai_mode)}")
            elif ch in ("\r", "\n"):
                idx = modal.get("index", 0) % len(MODE_ORDER)
                self.modal = None
                self._set_ai_mode(MODE_ORDER[idx])
            return
        if mtype == "themes":
            if isinstance(ch, int):
                if ch in (curses.KEY_UP, curses.KEY_DOWN):
                    step = -1 if ch == curses.KEY_UP else 1
                    modal["index"] = (modal.get("index", 0) + step) % len(THEME_ORDER)
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if ch == "\x1b":
                self.modal = None
            elif ch in ("\r", "\n"):
                idx = modal.get("index", 0) % len(THEME_ORDER)
                self.cfg.ui_theme = THEME_ORDER[idx]
                self.modal = None
                self._apply_theme()
                try:
                    save_config(self.cfg)
                except Exception:
                    pass
                self._set_status(f"Тема: {THEME_LABELS.get(self.cfg.ui_theme, self.cfg.ui_theme)}")
            return
        if mtype == "whattodo":
            if isinstance(ch, int):
                if ch in (curses.KEY_UP, curses.KEY_DOWN):
                    step = -1 if ch == curses.KEY_UP else 1
                    modal["index"] = (modal.get("index", 0) + step) % len(WHAT_TO_DO_OPTIONS)
                elif ch == curses.KEY_MOUSE:
                    self._handle_mouse_modal(ch)
                return
            if ch == "\x1b":
                self.modal = None
                self._set_status("Отменено")
            elif ch in ("\r", "\n"):
                idx = modal.get("index", 0) % len(WHAT_TO_DO_OPTIONS)
                self._whattodo_choose(WHAT_TO_DO_OPTIONS[idx][0])
            return
        if mtype in ("files", "picker"):
            self._picker_key(ch)
            return

    def _help_key(self, ch) -> None:
        modal = self.modal
        assert modal is not None
        if isinstance(ch, int):
            if ch == curses.KEY_UP:
                modal["scroll"] = max(0, modal.get("scroll", 0) - 1)
            elif ch == curses.KEY_DOWN:
                modal["scroll"] = modal.get("scroll", 0) + 1
            elif ch == curses.KEY_PPAGE:
                modal["scroll"] = max(0, modal.get("scroll", 0) - 8)
            elif ch == curses.KEY_NPAGE:
                modal["scroll"] = modal.get("scroll", 0) + 8
            elif ch == curses.KEY_LEFT:
                modal["tab"] = (modal.get("tab", 0) - 1) % len(HELP_TABS)
                modal["scroll"] = 0
            elif ch == curses.KEY_RIGHT:
                modal["tab"] = (modal.get("tab", 0) + 1) % len(HELP_TABS)
                modal["scroll"] = 0
            elif ch == curses.KEY_BACKSPACE:
                modal["query"] = modal.get("query", "")[:-1]
                modal["scroll"] = 0
            elif ch == curses.KEY_MOUSE:
                self._handle_mouse_modal(ch)
            return
        if ch == "\x1b":
            self.modal = None
        elif ch == "\t":
            modal["tab"] = (modal.get("tab", 0) + 1) % len(HELP_TABS)
            modal["scroll"] = 0
        elif ch in ("\x7f", "\b"):
            modal["query"] = modal.get("query", "")[:-1]
            modal["scroll"] = 0
        elif ch == "\x15":
            modal["query"] = ""
            modal["scroll"] = 0
        elif ch >= " ":
            modal["query"] = modal.get("query", "") + ch
            modal["scroll"] = 0

    def _handle_mouse_modal(self, ch) -> None:
        if ch == curses.KEY_MOUSE:
            self._mouse_modal_simple()

    def _mouse_modal_simple(self) -> None:
        try:
            _id, x, y, _z, bstate = curses.getmouse()
        except curses.error:
            return
        if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
            if "scroll" in self.modal:
                self.modal["scroll"] = max(0, self.modal["scroll"] - 2)
            if "index" in self.modal and self.modal["type"] not in ("prompt",):
                self.modal["index"] = max(0, self.modal["index"] - 2)
            return
        if bstate & getattr(curses, "BUTTON5_PRESSED", 0):
            if "scroll" in self.modal:
                self.modal["scroll"] += 2
            if "index" in self.modal and self.modal["type"] not in ("prompt",):
                self.modal["index"] += 2
            return
        if self.modal and self.modal.get("type") == "picker":
            self._picker_click(x, y)
            return
        if self.modal and self.modal.get("type") == "confirm":
            arg = self.modal.get("arg")
            if self.modal.get("action") == "agent_confirm" and isinstance(arg, dict):
                arg["result"] = False
                arg["event"].set()
            self.modal = None
            return
        for y0, y1, x0, x1, action in getattr(self, "_modal_clicks", []):
            if y0 <= y <= y1 and x0 <= x <= x1:
                if action == "close":
                    self.modal = None
                elif action.startswith("helptab:"):
                    if self.modal is not None and self.modal.get("type") == "help":
                        self.modal["tab"] = int(action.split(":", 1)[1]) % len(HELP_TABS)
                        self.modal["scroll"] = 0
                elif action.startswith("pick:"):
                    idx = int(action.split(":", 1)[1]) if ":" in action else 0
                    self.modal["index"] = idx
                    self._modal_key("\r")
                return

    def _ensure_visible(self, mtype: str, total: int) -> None:
        modal = self.modal
        idx = modal.get("index", 0)
        h = max(3, self._h - 8)
        scroll = modal.get("scroll", 0)
        if idx < scroll:
            modal["scroll"] = idx
        elif idx >= scroll + h:
            modal["scroll"] = idx - h + 1

    def _modal_list(self, mtype: str) -> list:
        if mtype == "models":
            return self.modal.get("items", [])
        if mtype == "chats":
            ordered = sorted(self.chats, key=lambda c: c.get("updated", 0), reverse=True)
            return ordered
        return []

    def _settings_items(self) -> list[tuple[str, str]]:
        extra = sum(
            1
            for field in (
                "groq_api_key",
                "gemini_api_key",
                "mistral_api_key",
                "cerebras_api_key",
            )
            if getattr(self.cfg, field, None)
        )
        return [
            ("Тема", self.cfg.ui_theme),
            ("Режим ИИ", mode_label(self.ai_mode)),
            ("Поисковый провайдер", self.cfg.search_provider),
            ("Модель", self.cfg.selected_model or "авто (бесплатный пул)"),
            ("API URL (OpenRouter)", self.cfg.openrouter_base),
            ("API ключ", "задан" if self.cfg.openrouter_api_key else "не задан"),
            ("GitHub токен", "задан" if self.cfg.github_token else "не задан"),
            ("Доп. ИИ", f"{extra} из 4 ключей (nanocode key)"),
            ("История чатов", f"{len(self.chats)} шт."),
            ("Горячие клавиши", "показать"),
            ("Закрыть", ""),
        ]

    def _settings_activate(self) -> None:
        modal = self.modal
        idx = modal.get("index", 0)
        if idx == 0:
            self._open_themes()
        elif idx == 1:
            self._open_modes()
        elif idx == 2:
            order = ["duckduckgo", "wikipedia"]
            self.cfg.search_provider = order[(order.index(self.cfg.search_provider) + 1) % len(order)]
            save_config(self.cfg)
        elif idx == 3:
            self._open_models()
        elif idx == 4:
            self._open_prompt("API URL", self.cfg.openrouter_base, "api_url")
        elif idx == 5:
            self._open_prompt("API ключ (ввод скрыт)", "", "api_key", secret=True)
        elif idx == 6:
            self._open_prompt("Токен GitHub (ввод скрыт)", "", "github_token", secret=True)
        elif idx == 7:
            self.modal = {
                "type": "details",
                "key": "providers",
                "scroll": 0,
            }
        elif idx == 8:
            self._open_chats()
        elif idx == 9:
            self.modal = {"type": "details", "key": "hotkeys", "scroll": 0}
        else:
            self.modal = None

    # ----------------------------------------------------------- file picker
    def _picker_entries(self, modal: dict) -> list[tuple[str, str, str]]:
        """Return list of (kind, label, path-or-name)."""
        path: Path = modal["path"]
        entries: list[tuple[str, str, str]] = []
        if modal["type"] == "picker":
            if modal.get("startup") and modal.get("offer_last") and modal.get("show_last_offer", True):
                entries.append(("last", f"Открыть последний проект: {modal['offer_last']}", modal["offer_last"]))
            entries.append(("select", f"Выбрать эту папку: {path}", str(path)))
            entries.append(("mounts", "Диски и внешние накопители", ""))
            entries.append(("root", "Корень /", "/"))
        else:
            entries.append(("selectfile", "Выбрать файл в этой папке", str(path)))
        if path.parent != path:
            entries.append(("up", ".. (назад)", str(path.parent)))
        try:
            items = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            items = []
        for item in items:
            try:
                if not modal.get("hidden", False) and item.name.startswith("."):
                    continue
                if item.is_dir():
                    entries.append(("dir", item.name + "/", str(item)))
                else:
                    entries.append(("file", item.name, str(item)))
            except OSError:
                continue
        return entries

    def _picker_key(self, ch) -> None:
        modal = self.modal
        assert modal is not None
        if modal.get("entries") is None:
            modal["entries"] = self._picker_entries(modal)
        entries = modal["entries"]
        n = len(entries)
        if isinstance(ch, int):
            if ch == curses.KEY_UP:
                modal["index"] = max(0, modal.get("index", 0) - 1)
            elif ch == curses.KEY_DOWN:
                modal["index"] = min(max(0, n - 1), modal.get("index", 0) + 1)
            elif ch == curses.KEY_RIGHT:
                self._picker_enter(modal, entries, open_dir=True)
            elif ch == curses.KEY_LEFT:
                path: Path = modal["path"]
                if path.parent != path:
                    self._picker_go(modal, path.parent)
            elif ch == curses.KEY_PPAGE:
                modal["index"] = max(0, modal.get("index", 0) - 8)
            elif ch == curses.KEY_NPAGE:
                modal["index"] = min(max(0, n - 1), modal.get("index", 0) + 8)
            elif ch == curses.KEY_MOUSE:
                self._picker_click_dispatch()
            self._picker_scroll_fix(modal, entries)
            return
        if ch == "\x1b":
            if modal["type"] == "picker" and modal.get("startup"):
                self._finish_picker(str(modal["path"]))
            else:
                self.modal = None
            return
        if ch == "\x0c":  # Ctrl+L root
            self._picker_go(modal, Path("/"))
            return
        if ch == "\x08":  # Ctrl+H hidden
            modal["hidden"] = not modal.get("hidden", False)
            modal["entries"] = None
            modal["index"] = 0
            return
        if ch in ("\r", "\n"):
            self._picker_enter(modal, entries, open_dir=False)
            return
        self._picker_scroll_fix(modal, entries)

    def _picker_scroll_fix(self, modal: dict, entries: list) -> None:
        idx = modal.get("index", 0)
        height = max(4, self._h - 10)
        scroll = modal.get("scroll", 0)
        if idx < scroll:
            modal["scroll"] = idx
        elif idx >= scroll + height:
            modal["scroll"] = idx - height + 1

    def _picker_go(self, modal: dict, path: Path) -> None:
        try:
            if not path.is_dir():
                return
        except OSError:
            return
        modal["path"] = path
        modal["index"] = 0
        modal["scroll"] = 0
        modal["entries"] = None

    def _picker_enter(self, modal: dict, entries: list, *, open_dir: bool) -> None:
        if not entries:
            return
        idx = min(modal.get("index", 0), len(entries) - 1)
        kind, _label, value = entries[idx]
        if kind == "mounts":
            modal["type"] = "mounts"
            modal["entries"] = [("mount", f"{m}  ({dev})", m) for m, dev in list_mounts()] or [("mount", "/", "/")]
            modal["mount_saved"] = "picker" if modal["type"] == "mounts" else modal["type"]
            modal["_mount_mode"] = True
            modal["index"] = 0
            modal["scroll"] = 0
            return
        if kind in ("dir", "up", "root", "mount"):
            self._picker_go(modal, Path(value))
            if modal.get("_mount_mode"):
                modal["type"] = "picker"
                modal["_mount_mode"] = False
                modal["entries"] = None
            return
        if kind == "last":
            self._finish_picker(value)
            return
        if kind == "select":
            self._finish_picker(value)
            return
        if kind == "file":
            if modal["type"] == "files":
                self.modal = None
                rel = os.path.relpath(value, str(self.workspace.root))
                self.editor.insert(f"/read {rel} ")
                self._set_status(f"Вставлено: /read {rel}")
                self.focus = "input"
            else:
                # picker at startup: choose parent folder? use containing dir
                self._finish_picker(os.path.dirname(value) or "/")
            return
        if kind == "selectfile":
            if modal["type"] == "files":
                self.modal = None
            else:
                self._finish_picker(value)
            return

    def _finish_picker(self, path: str) -> None:
        try:
            self.workspace = Workspace(path)
        except WorkspaceError:
            return
        self.workspace_ready = True
        self.cfg.last_project = str(self.workspace.root)
        try:
            save_config(self.cfg)
        except Exception:
            pass
        after = self.modal.get("after") if isinstance(self.modal, dict) else None
        self.modal = None
        self.sysinfo = collect_system(str(self.workspace.root))
        self._status_msg = f"Проект: {self.workspace.root}"
        self._status_until = time.time() + 5
        if after == "modes":
            self._open_modes(startup=True)
        if self.pool is None:
            self.pool_state = "Проверка…"
            self._start_background()

    def _picker_click_dispatch(self) -> None:
        try:
            _id, x, y, _z, bstate = curses.getmouse()
        except curses.error:
            return
        modal = self.modal
        if modal is None:
            return
        if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
            modal["scroll"] = max(0, modal.get("scroll", 0) - 2)
            modal["index"] = max(0, modal.get("index", 0) - 2)
            return
        if bstate & getattr(curses, "BUTTON5_PRESSED", 0):
            modal["scroll"] = modal.get("scroll", 0) + 2
            modal["index"] = modal.get("index", 0) + 2
            return
        if not (bstate & getattr(curses, "BUTTON1_PRESSED", 0) or bstate & getattr(curses, "BUTTON1_CLICKED", 0)):
            return
        entries = modal.get("entries") or []
        y0 = modal.get("_list_y0", 4)
        y1 = modal.get("_list_y1", y0)
        if y0 <= y <= y1:
            idx = modal.get("scroll", 0) + (y - y0)
            if 0 <= idx < len(entries):
                modal["index"] = idx
                if modal["type"] in ("picker", "files") and modal.get("_last_click") == (idx, time.time()):
                    self._picker_enter(modal, entries, open_dir=False)
                else:
                    modal["_last_click"] = (idx, time.time())

    def _picker_click(self, x: int, y: int) -> None:
        self._picker_click_dispatch()

    # ---------------------------------------------------------------- theme
    def _apply_theme(self) -> None:
        palette = THEMES.get(self.cfg.ui_theme, THEMES["nano"])
        self._pairs = {}
        try:
            curses.start_color()
            curses.use_default_colors()
            idx = 1
            for name, fg in palette.items():
                curses.init_pair(idx, fg, palette["bg"])
                self._pairs[name] = curses.color_pair(idx)
                idx += 1
            # highlight: accent on fg text
            curses.init_pair(idx, palette["bg"], palette["accent"])
            self._pairs["hl"] = curses.color_pair(idx)
            idx += 1
            curses.init_pair(idx, palette["fg"], palette["bg"])
            self._pairs["plain"] = curses.color_pair(idx)
            idx += 1
            try:
                if curses.COLORS >= 256:
                    curses.init_pair(idx, 208, palette["bg"])
                    self._pairs["cat"] = curses.color_pair(idx)
            except curses.error:
                pass
        except curses.error:
            self._pairs = {}
        if "cat" not in self._pairs:
            self._pairs["cat"] = self._pairs.get("warn", 0) | curses.A_BOLD

    def _attr(self, name: str, extra: int = 0) -> int:
        return self._pairs.get(name, 0) | extra

    # -------------------------------------------------------------- render
    def _put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        stdscr = self.stdscr
        if stdscr is None or y < 0 or x < 0 or not text:
            return
        h, w = stdscr.getmaxyx()
        if y >= h or x >= w:
            return
        avail = w - x
        if y == h - 1:
            avail -= 1
        if avail <= 0:
            return
        clipped = cell_slice(text, 0, min(avail, display_width(text)))
        try:
            stdscr.addstr(y, x, clipped, attr)
        except curses.error:
            pass

    def _render(self) -> None:
        stdscr = self.stdscr
        if stdscr is None:
            return
        h, w = stdscr.getmaxyx()
        self._h, self._w = h, w
        self._frame += 1
        self.clickables = []
        try:
            stdscr.erase()
            stdscr.bkgd(" ", self._attr("plain"))
        except curses.error:
            pass
        self._pool_model()
        if w < 64 or h < 14:
            self._render_compact(h, w)
            self._render_modal(h, w)
            stdscr.refresh()
            return
        self._refresh_autocomplete()
        show_side = getattr(self, "sidebar_visible", True)
        left_w = int(w * 0.75) if show_side else w
        right_w = w - left_w
        self._render_left(h, left_w)
        if show_side:
            self._render_sidebar(h, w, left_w, right_w)
        self._render_modal(h, w)
        # cursor
        try:
            if self.modal is None and self.focus == "input" and not self.busy:
                cy, cx = self._cursor_pos(h, left_w)
                curses.curs_set(1)
                stdscr.move(cy, cx)
            else:
                curses.curs_set(0)
        except curses.error:
            pass
        stdscr.refresh()

    def _render_compact(self, h: int, w: int) -> None:
        stdscr = self.stdscr
        self._put(0, 1, f"◈ NanoCode {__version__}", self._attr("accent", curses.A_BOLD))
        self._put(1, 1, self._header_greeting(), self._attr("dim"))
        chat_h = max(2, h - 7)
        lines = self._chat_display(max(10, w - 2))
        start = max(0, len(lines) - chat_h - self.chat_scroll) if self.chat_auto else max(0, len(lines) - chat_h - self.chat_scroll)
        if self.chat_auto:
            self.chat_scroll = 0
            start = max(0, len(lines) - chat_h)
        for i, (text, style) in enumerate(lines[start:start + chat_h]):
            self._put(2 + i, 1, text, self._style_attr(style))
        # log
        self._put(h - 5, 1, self._log_header(), self._attr("dim"))
        self._render_input(h - 4, 0, w, compact=True, hint_y=h - 6)

    def _render_left(self, h: int, w: int) -> None:
        # header + greeting
        title = f"◈ NanoCode"
        self._put(0, 1, title, self._attr("accent", curses.A_BOLD))
        self._put(0, 1 + display_width(title) + 1, f"v{__version__}", self._attr("dim"))
        chat_title = self.chat.get("title", "")
        t = cell_slice(chat_title, 0, max(1, w - 30))
        self._put(0, max(20, w - display_width(t) - 2), t, self._attr("dim"))
        # greeting (wrapped to max 2 lines); a new chat shows a short hint
        greeting = self._header_greeting()
        glines = wrap_line(greeting, max(10, w - 4))[:2]
        for i, line in enumerate(glines):
            self._put(2 + i, 1, line, self._attr("dim"))
        sep_y = 2 + len(glines)
        self._put(sep_y, 0, "─" * (w - 2), self._attr("dim"))
        # compute input height and log height
        input_lines = max(1, len(self.editor.lines))
        visible_input = min(6, input_lines)
        input_h = visible_input + 3  # top border, text rows, buttons row, bottom border
        log_h = 1 if self.log_collapsed else min(len(self.ops) + 2, 8)
        chat_top = sep_y + 1
        chat_bottom = h - input_h - log_h - 2
        chat_h = max(1, chat_bottom - chat_top)
        lines = self._chat_display(max(10, w - 3))
        if self.chat_auto:
            self.chat_scroll = 0
            max_scroll = max(0, len(lines) - chat_h)
            start = max_scroll
        else:
            max_scroll = max(0, len(lines) - chat_h)
            self.chat_scroll = min(self.chat_scroll, max_scroll)
            start = max(0, max_scroll - self.chat_scroll)
        for i, (text, style) in enumerate(lines[start:start + chat_h]):
            self._put(chat_top + i, 1, text, self._style_attr(style))
        # New-chat mascot intro animation (overlay, does not touch other animations).
        if getattr(self, "_intro_active", False):
            now = time.time()
            elapsed = now - self._intro_start
            duration = 0.9
            t = min(1.0, elapsed / duration)
            ease = 1.0 - (1.0 - t) ** 3
            mascot_w, mascot_h = 16, 7
            center_x = max(1, (w // 2) - (mascot_w // 2))
            start_y = chat_top + chat_h - mascot_h
            end_y = chat_top + max(0, (chat_h - mascot_h) // 2)
            my = int(start_y + (end_y - start_y) * ease)
            if 0 <= my < h:
                self._render_cat(my, center_x)
            # Typing greeting appears after the mascot starts to land.
            text_start = 0.35
            if elapsed >= text_start:
                full = getattr(self, "_intro_text", "")
                chars = min(len(full), int((elapsed - text_start) * 18))
                shown = full[:chars]
                if shown:
                    ty = end_y + mascot_h + 1
                    tx = max(1, (w // 2) - (len(shown) // 2))
                    if 0 <= ty < h:
                        self._put(ty, tx, shown, self._attr("accent", curses.A_BOLD))
        # Outro: mascot jumps back after the first message.
        if getattr(self, "_outro_active", False):
            now = time.time()
            elapsed = now - self._outro_start
            duration = 0.8
            t = min(1.0, elapsed / duration)
            ease = 1.0 - (1.0 - t) ** 3
            mascot_w, mascot_h = 16, 7
            center_x = max(1, (w // 2) - (mascot_w // 2))
            end_x = w - mascot_w - 2
            end_y = h - mascot_h - 4
            start_x = center_x
            start_y = chat_top + max(0, (chat_h - mascot_h) // 2)
            mx = int(start_x + (end_x - start_x) * ease)
            my = int(start_y + (end_y - start_y) * ease)
            if 0 <= my < h and 0 <= mx < w:
                self._render_cat(my, mx)
            if t >= 1.0:
                self._outro_active = False
        # click on a message copies its text
        for s, e, mi in getattr(self, "_display_spans", []):
            if e < start or s >= start + chat_h:
                continue
            y0 = chat_top + max(s, start) - start
            y1 = chat_top + min(e, start + chat_h - 1) - start
            self.clickables.append((y0, y1, 1, w - 3, f"copy:{mi}"))
        self._chatbar = (chat_top, chat_h, len(lines), max_scroll)
        if len(lines) > chat_h:
            # scrollbar: click to jump
            bar_h = max(1, int(chat_h * chat_h / len(lines)))
            bar_pos = chat_top + int((chat_h - bar_h) * (start / max(1, len(lines) - chat_h)))
            for i in range(chat_h):
                ch = "┃" if bar_pos <= chat_top + i < bar_pos + bar_h else "│"
                self._put(chat_top + i, w - 1, ch, self._attr("dim"))
            self.clickables.append((chat_top, chat_top + chat_h - 1, w - 2, w - 1, "chatbar"))
        # new-messages badge while scrolled up
        if getattr(self, "_unseen", False) and not self.chat_auto and chat_bottom >= chat_top:
            badge = " ↓ новое · End "
            bx0 = max(1, w - 2 - display_width(badge))
            self._put(chat_bottom, bx0, badge, self._attr("hl"))
            self.clickables.append((chat_bottom, chat_bottom, bx0, w - 2, "newmsgs"))
        # log block
        log_y = h - input_h - log_h
        self._render_log(log_y, w, log_h)
        # input panel
        self._render_input(log_y + log_h, 0, w, hint_y=log_y - 1)
        self._render_autocomplete(log_y, w)

    def _render_autocomplete(self, bottom_y: int, w: int) -> None:
        items = getattr(self, "ac_items", [])[:8]
        if not items or self.focus != "input" or self.busy:
            return
        box_w = min(w - 4, 64)
        if box_w < 20:
            return
        rows = 8
        top = max(2, bottom_y - rows)
        hint_y = top - 1
        if hint_y >= 2:
            hint = "Tab — подставить · ↑↓ — выбор · Esc — скрыть"
            self._put(hint_y, 1, cell_slice(hint.ljust(box_w), 0, box_w), self._attr("dim"))
        # Fixed-size panel: every row is rewritten each frame, so the screen never keeps stale rows.
        for i in range(bottom_y - top):
            y = top + i
            if i < len(items):
                insert, hint = items[i]
                sel = i == self.ac_index
                attr = self._attr("hl") if sel else self._attr("fg")
                line = f"{'❯' if sel else ' '} {insert:<11} {hint}"
                self._put(y, 1, cell_slice(line.ljust(box_w), 0, box_w), attr)
                self.clickables.append((y, y, 1, box_w, f"ac:{i}"))
            else:
                self._put(y, 1, " " * box_w, self._attr("plain"))

    def _log_header(self) -> str:
        total = len(self.ops)
        active = self._busy_ops()
        errors = sum(1 for op in self.ops if op["status"] == "✕")
        icon = "▸" if self.log_collapsed else "▾"
        if active:
            frame = SPINNER[self._frame % len(SPINNER)]
            status = f"{frame} выполняется ({active})"
        elif self.ops and self.ops[-1]["status"] == "✕":
            status = "есть ошибки" if errors <= 1 else f"есть ошибки ({errors})"
        elif total:
            status = "готово"
        else:
            status = "пусто"
        if getattr(self, "log_errors_only", False) and not self.log_collapsed:
            status += " · только ошибки"
        return f"{icon} EXECUTION LOG · {total} операций · {status}"

    def _render_log(self, y: int, w: int, log_h: int) -> None:
        header = self._log_header()
        self._put(y, 1, cell_slice(header, 0, w - 3), self._attr("accent") if not self.ops or self.log_collapsed else self._attr("fg"))
        self.clickables.append((y, y, 0, w - 1, "log"))
        if self.log_collapsed:
            return
        ops = [op for op in self.ops if op["status"] == "✕"] if getattr(self, "log_errors_only", False) else self.ops
        for i in range(min(log_h - 1, len(ops))):
            op = ops[i]
            status = op["status"]
            if status == "●":
                status = SPINNER[(self._frame + i) % len(SPINNER)]
            elapsed = op.get("elapsed")
            el = f"{elapsed:5.1f}s" if elapsed is not None else ""
            icon = str(op.get("icon") or "")
            shown_text = f"{icon} {op['text']}" if icon else op["text"]
            text = cell_slice(shown_text, 0, max(8, w - 16 - len(el)))
            style = "ok" if op["status"] == "✓" else ("err" if op["status"] == "✕" else "warn")
            self._put(y + 1 + i, 1, f"{status} {text}", self._attr(style))
            self._put(y + 1 + i, max(1, w - len(el) - 3), el, self._attr("dim"))
        if len(ops) > log_h - 1:
            self._put(y + log_h - 1, 1, f"… ещё {len(ops) - (log_h - 1)} операций", self._attr("dim"))

    def _render_input(self, y: int, x: int, w: int, *, compact: bool = False, hint_y: int | None = None) -> None:
        input_lines = max(1, len(self.editor.lines))
        visible = min(6, input_lines) if not compact else min(3, input_lines)
        panel_h = visible + 3
        if y + panel_h > self._h:
            y = max(0, self._h - panel_h)
        # scroll editor view
        if self.editor.row < self.editor.scroll:
            self.editor.scroll = self.editor.row
        elif self.editor.row >= self.editor.scroll + visible:
            self.editor.scroll = self.editor.row - visible + 1
        # border
        border = self._attr("accent" if self.focus == "input" else "dim")
        self._put(y, x, "╭" + "─" * (w - 2) + "╮", border)
        for i in range(visible):
            self._put(y + 1 + i, x, "│", border)
            self._put(y + 1 + i, x + w - 1, "│", border)
        # text rows
        inner_w = w - 4
        placeholder = "Напишите сообщение NanoCode..."
        for i in range(visible):
            row = self.editor.scroll + i
            if row < len(self.editor.lines):
                line = self.editor.lines[row]
                if row == 0 and len(self.editor.lines) == 1 and line == "":
                    self._put(y + 1 + i, x + 2, cell_slice(placeholder, 0, inner_w), self._attr("dim"))
                else:
                    # horizontal scroll to keep cursor visible
                    start_cells = 0
                    if row == self.editor.row and self.focus == "input":
                        before = display_width(line[: self.editor.col])
                        if before > inner_w:
                            start_cells = before - inner_w + 1
                    self._put(y + 1 + i, x + 2, cell_slice(line, start_cells, inner_w), self._attr("fg"))
            else:
                self._put(y + 1 + i, x + 2, " " * inner_w, self._attr("fg"))
        # buttons row
        by = y + 1 + visible
        self._put(by, x, "├" + "─" * (w - 2) + "┤", border)
        buttons = [
            ("files", " Файлы "),
            ("model", " Модель "),
            ("mode", f" {mode_label(self.ai_mode)} "),
        ]
        bx = x + 2
        for action, label in buttons:
            lw = display_width(label)
            if bx + lw >= x + w - 1:
                break
            self._put(by, bx, label, self._attr("accent" if action == "files" else "dim"))
            self.clickables.append((by, by, bx, bx + lw - 1, action))
            bx += lw + 1
        # send + stop on the right
        send_label = " ➤ Отправить "
        stop_label = " ■ STOP "
        send_w = display_width(send_label)
        stop_w = display_width(stop_label)
        sx = x + w - 2 - send_w
        tx = sx - stop_w
        if tx > bx:
            if self.busy:
                # STOP is shown only while a task is running.
                self._put(by, tx, stop_label, self._attr("err", curses.A_BOLD))
                self.clickables.append((by, by, tx, tx + stop_w - 1, "stop"))
            send_attr = self._attr("hl") if not self.busy else self._attr("dim")
            self._put(by, sx, send_label, send_attr)
            self.clickables.append((by, by, sx, sx + send_w - 1, "send"))
        self._put(y + panel_h - 1, x, "╰" + "─" * (w - 2) + "╯", border)
        # click area for focusing input
        self.clickables.append((y, y + panel_h - 1, x, x + w - 1, "input"))
        # status / hint line above the log block
        hint_y = hint_y if hint_y is not None else y - 1
        if hint_y >= 0:
            if self._status_msg and time.time() < self._status_until:
                msg = self._status_msg
                style = "ok" if "Готово" in msg else ("err" if "Ошибка" in msg or "ошибк" in msg.lower() else "dim")
                self._put(hint_y, 1, cell_slice(msg, 0, w - 3), self._attr(style))
            else:
                if self.busy:
                    frame = SPINNER[self._frame % len(SPINNER)]
                    elapsed = time.perf_counter() - self.busy_start
                    live = self.ops[self.current_op]["text"] if self.current_op is not None and self.current_op < len(self.ops) else "Генерация ответа"
                    self._put(hint_y, 1, f"{frame} {live} · {elapsed:.1f} с · STOP или Ctrl+C — остановить", self._attr("warn"))
                else:
                    self._put(hint_y, 1, "Enter — отправить · клик по ответу — копировать · Ctrl+B — панель · /help", self._attr("dim"))

    def _cursor_pos(self, h: int, w: int) -> tuple[int, int]:
        input_lines = max(1, len(self.editor.lines))
        visible = min(6, input_lines)
        panel_y = h - (visible + 3) - (1 if self.log_collapsed else min(len(self.ops) + 2, 8))
        if panel_y < 0:
            panel_y = 0
        row_in_view = self.editor.row - self.editor.scroll
        line = self.editor.lines[self.editor.row]
        col_cells = display_width(line[: self.editor.col])
        inner_w = w - 4
        start_cells = 0
        if col_cells > inner_w:
            start_cells = col_cells - inner_w + 1
        cx = 2 + col_cells - start_cells
        cy = panel_y + 1 + row_in_view
        return min(h - 1, max(0, cy)), min(w - 2, max(0, cx))

    def _style_attr(self, style: str) -> int:
        if style == "user":
            return self._attr("hl")
        if style == "accent":
            return self._attr("accent", curses.A_BOLD)
        if style == "dim":
            return self._attr("dim")
        if style == "code":
            return self._attr("ok")
        if style == "codetitle":
            return self._attr("accent")
        if style == "err":
            return self._attr("err")
        if style == "warn":
            return self._attr("warn")
        if style == "bold":
            return self._attr("fg", curses.A_BOLD)
        if style == "link":
            return self._attr("accent", curses.A_UNDERLINE)
        return self._attr("fg")

    def _chat_display(self, width: int) -> list[tuple[str, str]]:
        if not self.dirty_chat:
            return self._display
        out: list[tuple[str, str]] = []
        spans: list[tuple[int, int, int]] = []
        messages = self.chat["messages"]
        last_assistant = -1
        for _i, _m in enumerate(messages):
            if _m.get("role") == "assistant":
                last_assistant = _i
        for mi, msg in enumerate(messages):
            start_line = len(out)
            role = msg.get("role")
            content = msg.get("content", "")
            stamp = ""
            raw_time = msg.get("time")
            if isinstance(raw_time, (int, float)) and raw_time > 0:
                try:
                    stamp = time.strftime("%H:%M", time.localtime(raw_time))
                except (OverflowError, OSError, ValueError):
                    stamp = ""
            if role == "user":
                for i, line in enumerate(wrap_line(content, max(10, width - 3))):
                    prefix = "❯ " if i == 0 else "  "
                    suffix = f"  {stamp}" if (i == 0 and stamp) else ""
                    out.append((prefix + line + suffix, "user"))
                out.append(("", "fg"))
            elif role == "files":
                out.extend(self._files_lines(msg))
            elif role == "assistant":
                out.append((f"◈ NanoCode · {stamp}" if stamp else "◈ NanoCode", "accent"))
                has_content = bool(content.strip())
                if has_content:
                    out.extend(self._markdown_lines(content, max(10, width - 2)))
                # Live Thinking tree: every AI process (thinking, read, write,
                # command, test, git, github, subagent...) stays visible while
                # the agent is busy, even when text has already streamed.
                if self.busy and mi == last_assistant:
                    out.extend(self._thinking_lines())
                    out.append(("", "fg"))
                elif not has_content:
                    out.append(("  ", "fg"))
                else:
                    out.append(("", "fg"))
                spans.append((start_line, len(out) - 1, mi))
                continue
            else:
                out.extend(wrap_line(content, max(10, width - 2)))
            if len(out) > start_line:
                spans.append((start_line, len(out) - 1, mi))
        self._display = out
        self._display_spans = spans
        # While the agent works, Thinking lines change every frame: keep the
        # chat cache dirty so the spinner and new operations are drawn live.
        self.dirty_chat = bool(self.busy)
        return out

    def _thinking_lines(self) -> list[tuple[str, str]]:
        """Real execution steps from ``self.ops`` (no invented scenario)."""
        out: list[tuple[str, str]] = []
        if self._mode_switch:
            pulse = SPINNER[self._frame % len(SPINNER)]
            out.append((f"  ⟳ Переключаюсь на оптимальный режим работы: {self._mode_switch}… {pulse}", "warn"))
            out.append(("", "fg"))
        out.append(("  ••• Thinking", "accent"))
        out.append(("  │", "dim"))
        rows: list[tuple[str, str]] = []
        for idx, op in enumerate(self.ops):
            status = op.get("status", "●")
            text = str(op.get("text", "")).strip() or "Операция"
            icon = str(op.get("icon") or "").strip()
            prefix = f"{icon} " if icon else ""
            if status == "✓":
                rows.append((f"✓ {prefix}{text}", "ok"))
            elif status == "✕":
                rows.append((f"✕ {prefix}{text}", "err"))
            else:
                frame = SPINNER[(self._frame + idx) % len(SPINNER)]
                dots = "." * (1 + (self._frame // 2 + idx) % 3)
                rows.append((f"{frame} {prefix}{text}{dots}", "warn"))
        if not rows or (self.busy and not any(op.get("status") == "●" for op in self.ops)):
            rows.append(("○ Ожидание...", "dim"))
        for i, (text, style) in enumerate(rows):
            branch = "└─" if i == len(rows) - 1 else "├─"
            out.append((f"  {branch} {text}", style))
        return out

    def _files_lines(self, msg: dict) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        files = msg.get("files") or []
        done_all = bool(msg.get("done"))
        title = msg.get("title") or ("Files created" if done_all else "Creating files")
        icon = "◈" if not done_all else ("✕" if msg.get("errors") else "✓")
        out.append((f"{icon} {title}", "accent" if not done_all else ("err" if msg.get("errors") else "ok")))
        out.append(("  │", "dim"))
        first_pending = next((i for i, f in enumerate(files) if not f.get("done")), None)
        for i, item in enumerate(files):
            last = i == len(files) - 1
            connector = "└─" if (last and (done_all or first_pending is None)) else "├─"
            path = item.get("path", "")
            error = item.get("error") or ""
            if item.get("done"):
                if error:
                    out.append((f"  {connector} ✕ Создаю {path} — {error}", "err"))
                else:
                    out.append((f"  {connector} ✓ Создаю {path}", "ok"))
            elif i == first_pending:
                out.append((f"  {connector} ◈ Создаю {path}...", "warn"))
            else:
                out.append((f"  {connector} ○ Создаю {path}", "dim"))
        if not done_all:
            out.append(("  └─ ○ Ожидание...", "dim"))
        else:
            out.append(("", "fg"))
            if msg.get("errors"):
                for error in msg.get("errors") or []:
                    out.append((f"✕ {error}", "err"))
            else:
                out.append(("✓ Задача завершена", "ok"))
        out.append(("", "fg"))
        return out

    def _markdown_lines(self, content: str, width: int) -> list[tuple[str, str]]:
        lines: list[tuple[str, str]] = []
        in_code = False
        lang = ""
        for raw in content.split("\n"):
            if raw.strip().startswith("```"):
                if not in_code:
                    in_code = True
                    lang = raw.strip()[3:].strip()
                    lines.append((f"╭─ {lang or 'code'}" + "─" * max(0, min(width - 8 - len(lang), 30)), "codetitle"))
                else:
                    in_code = False
                    lines.append(("╰" + "─" * min(width - 2, 30), "dim"))
                continue
            if in_code:
                for part in wrap_line(raw, max(8, width - 4)):
                    lines.append(("│ " + part, "code"))
                continue
            # plain markdown
            text = raw
            if text.startswith("#"):
                text = text.lstrip("#").strip()
                for part in wrap_line(text, width):
                    lines.append(("  " + part, "bold"))
                continue
            text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
            text = re.sub(r"`([^`]+)`", r"\1", text)
            text = re.sub(r"^\s*[-*]\s+", "• ", text)
            for part in wrap_line(text, max(10, width - 2)):
                style = "link" if part.strip().startswith("http") else "fg"
                lines.append(("  " + part, style))
        return lines

    def _cat_state(self) -> str:
        now = time.time()
        if self._cat_override and now < self._cat_until:
            return self._cat_override
        if not self.busy:
            return "idle"
        if self.searching:
            return "searching"
        active = " ".join(
            str(op.get("text", "")).lower()
            for op in self.ops
            if op.get("status") in ("●",) + SPINNER
        )
        if any(word in active for word in ("скач", "установ", "пакет", "загруз", "download")):
            return "downloading"
        last = self.chat["messages"][-1] if self.chat["messages"] else {}
        if "файл" in active or last.get("role") == "files":
            return "creating"
        if self._stream_chars > 0:
            return "coding"
        return "thinking"

    def _render_cat(self, y: int, x: int) -> bool:
        state = self._cat_state()
        spec = CAT_STATES.get(state, CAT_STATES["idle"])
        fps = {"idle": 4, "thinking": 5, "coding": 9, "creating": 6, "searching": 4,
               "downloading": 6, "error": 2, "success": 6}.get(state, 4)
        frame = spec["start"] + int(time.monotonic() * fps) % max(1, spec["count"])
        rows = CAT_FRAMES[frame % len(CAT_FRAMES)]
        attr = self._attr("cat")
        for i, row in enumerate(rows):
            self._put(y + i, x, row, attr)
        return True

    def _render_sidebar(self, h: int, w: int, left_w: int, right_w: int) -> None:
        x0 = left_w
        acc = self._attr("accent")
        dim = self._attr("dim")
        fg = self._attr("fg")
        inner = right_w - 4
        self._put(0, x0, "╭" + "─" * (right_w - 2) + "╮", acc)
        for y in range(1, h - 1):
            self._put(y, x0, "│", acc)
            self._put(y, x0 + right_w - 1, "│", acc)
        self._put(h - 1, x0, "╰" + "─" * (right_w - 2) + "╯", acc)
        self._put(0, x0 + 2, " NanoCode ", self._attr("plain"))
        y = 1
        info = self.sysinfo
        cat_w, cat_h = 16, 7
        show_cat = h >= 36 and right_w >= cat_w + 4
        cat_y = h - 1 - cat_h
        bottom_limit = min(h - 2, cat_y - 1) if show_cat else h - 2

        def section(label: str, detail_key: str, lines: list[tuple[str, str]]) -> None:
            nonlocal y
            if y >= bottom_limit:
                return
            top_y = y
            self._put(y, x0 + 2, label, acc)
            y += 1
            for text, style in lines:
                if y >= bottom_limit:
                    break
                for part in wrap_line(text, max(4, inner))[:2]:
                    if y >= bottom_limit:
                        break
                    attr = {"fg": fg, "dim": dim, "ok": self._attr("ok"), "err": self._attr("err"),
                            "warn": self._attr("warn"), "bar": acc}[style]
                    self._put(y, x0 + 2, part, attr)
                    y += 1
            self.clickables.append((top_y, y - 1, x0 + 1, x0 + right_w - 2, f"detail:{detail_key}"))
            if y < bottom_limit:
                y += 1

        # MODEL
        model = self.model_name or "N/A"
        if self.busy:
            status = f"{SPINNER[self._frame % len(SPINNER)]} Работает"
            st_style = "warn"
        else:
            status = self.pool_state
            st_style = "ok" if "Online" in status else ("err" if "Offline" in status else "warn")
        section("MODEL", "model", [(model, "fg"), (mode_label(self.ai_mode), "fg"), (status, st_style)])

        # TOKENS
        used = self._tokens_used()
        ctx = self.context_window
        if ctx:
            left = max(0, ctx - used)
            pct = min(100, int(used / ctx * 100))
            bar_w = max(4, min(inner - 2, 14))
            filled = int(bar_w * pct / 100)
            section("TOKENS", "tokens", [
                ("█" * filled + "░" * (bar_w - filled), "bar"),
                (f"{pct}% · {used} / {ctx} · {left} left", "fg"),
            ])
        else:
            section("TOKENS", "tokens", [(f"used {used} · окно N/A", "dim")])

        # PERFORMANCE (real: stream speed, task time, completed operations)
        elapsed = (time.perf_counter() - self.busy_start) if self.busy and self.busy_start else self._last_elapsed
        speed = "N/A"
        if self.busy and self._stream_chars and elapsed:
            speed = f"{max(1, self._stream_chars // 4) / max(0.2, elapsed):.1f} т/с"
        elif self._perf_tps:
            speed = f"{self._perf_tps:.1f} т/с"
        ops = sum(1 for op in self.ops if op.get("status") in ("✓", "✕"))
        section("PERFORMANCE", "perf", [
            (f"скорость {speed}", "fg"),
            (f"время {elapsed:.1f} с" if elapsed is not None else "время N/A", "fg"),
            (f"операций {ops}", "fg"),
        ])

        # PROJECT
        files_count = info.get("files_count", "N/A")
        changed = len(self._changed_files)
        project_name = self.workspace.root.name or str(self.workspace.root)
        section("PROJECT", "project", [
            (project_name, "fg"),
            (str(self.workspace.root), "dim"),
            (f"файлов {files_count} · изменено {changed}", "fg"),
        ])

        # SYSTEM
        sys_lines: list[tuple[str, str]] = []
        if info["ram_total"] != "N/A":
            sys_lines.append((f"RAM {info['ram_percent']} · {info['ram_used']} / {info['ram_total']}", "fg"))
        if info["cpu_percent"] != "N/A":
            sys_lines.append((f"CPU {info['cpu_percent']}", "fg"))
        if info["ram_free"] != "N/A":
            sys_lines.append((f"свободно {info['ram_free']}", "fg"))
        if info["disk_total"] != "N/A":
            sys_lines.append((f"диск {info['disk_percent']}", "dim"))
        if sys_lines:
            section("SYSTEM", "system", sys_lines)

        # mascot cat at the bottom of the panel (never overlaps the content)
        if show_cat and y < cat_y:
            self._render_cat(cat_y, x0 + right_w - 2 - cat_w)
            self.clickables.append((cat_y, cat_y + cat_h - 1, x0 + right_w - 2 - cat_w, x0 + right_w - 3, "detail:project"))
        elif show_cat is False and h - 2 > y:
            self._put(h - 2, x0 + 2, "Клик — подробнее · Ctrl+B", dim)

    # ------------------------------------------------------------- modals render
    def _modal_geom(self, h: int, w: int, want_w: int, want_h: int) -> tuple[int, int, int, int]:
        pane_w = int(w * 0.75) if (w >= 64 and getattr(self, "sidebar_visible", True)) else w
        bw = max(20, min(want_w, pane_w - 2))
        bh = max(4, min(want_h, h - 1))
        x = max(0, (pane_w - bw) // 2)
        y = max(0, (h - bh) // 2)
        return x, y, bw, bh

    def _box(self, y: int, x: int, h: int, w: int, title: str) -> None:
        acc = self._attr("accent")
        plain = self._attr("plain")
        for i in range(1, h - 1):
            self._put(y + i, x + 1, " " * max(0, w - 2), plain)
        self._put(y, x, "╭" + "─" * (w - 2) + "╮", acc)
        for i in range(1, h - 1):
            self._put(y + i, x, "│", acc)
            self._put(y + i, x + w - 1, "│", acc)
        self._put(y + h - 1, x, "╰" + "─" * (w - 2) + "╯", acc)
        self._put(y, x + 2, f" {title} ", self._attr("plain"))
        inner_w = w - 4
        self._put(y + 1, x + 2, "─" * inner_w, self._attr("dim"))

    def _render_modal(self, h: int, w: int) -> None:
        modal = self.modal
        if modal is None:
            return
        mtype = modal["type"]
        self._modal_clicks = []
        if mtype == "details":
            self._render_details(h, w)
            return
        if mtype == "help":
            self._render_help(h, w)
            return
        if mtype in ("picker", "mounts"):
            self._render_picker(h, w)
            return
        if mtype == "files":
            self._render_files(h, w)
            return
        if mtype == "confirm":
            x, y, bw, bh = self._modal_geom(h, w, 60, 7)
            self._box(y, x, bh, bw, modal["title"])
            for i, line in enumerate(wrap_line(modal["text"], bw - 4)[:3]):
                self._put(y + 2 + i, x + 2, line, self._attr("fg"))
            self._put(y + bh - 2, x + 2, "Y — да   N / Esc — нет", self._attr("accent"))
            self._modal_clicks = [(y, y + bh - 1, x, x + bw - 1, "close")]
            return
        if mtype == "prompt":
            x, y, bw, bh = self._modal_geom(h, w, 66, 7)
            self._box(y, x, bh, bw, modal["title"])
            value = modal["value"]
            shown = ("•" * len(value)) if modal.get("secret") else value
            self._put(y + 2, x + 2, cell_slice(shown, 0, bw - 5), self._attr("fg"))
            self._put(y + 4, x + 2, "Enter — сохранить · Esc — отмена", self._attr("dim"))
            try:
                curses.curs_set(1)
                self.stdscr.move(y + 2, min(x + bw - 2, x + 2 + display_width(shown)))
            except curses.error:
                pass
            return
        if mtype == "settings":
            items = self._settings_items()
            x, y, bw, bh = self._modal_geom(h, w, 64, len(items) + 5)
            self._box(y, x, bh, bw, "Настройки")
            for i, (label, value) in enumerate(items):
                sel = i == modal.get("index", 0)
                attr = self._attr("hl") if sel else self._attr("fg")
                line = f"{'❯' if sel else ' '} {label:<22} {value}"
                self._put(y + 2 + i, x + 2, cell_slice(line, 0, bw - 4), attr)
                self._modal_clicks.append((y + 2 + i, y + 2 + i, x + 1, x + bw - 2, f"pick:{i}"))
            self._put(y + bh - 2, x + 2, "↑↓ выбор · Enter изменить · Esc закрыть", self._attr("dim"))
            return
        if mtype == "modes":
            n = len(MODE_ORDER)
            x, y, bw, bh = self._modal_geom(h, w, 76, n + 13)
            self._box(y, x, bh, bw, "Режим работы ИИ")
            idx = modal.get("index", 0) % n
            for i, key in enumerate(MODE_ORDER):
                info = MODES[key]
                sel = i == idx
                current = key == self.ai_mode
                attr = self._attr("hl") if sel else self._attr("fg")
                mark = "●" if current else "○"
                line = f"{'❯' if sel else ' '} {mark} {info['icon']} {info['title']:<11} {info['tagline']}"
                self._put(y + 2 + i, x + 2, cell_slice(line, 0, bw - 4), attr)
                self._modal_clicks.append((y + 2 + i, y + 2 + i, x + 1, x + bw - 2, f"pick:{i}"))
            info = MODES[MODE_ORDER[idx]]
            dy = y + 2 + n + 1
            self._put(dy, x + 2, "─" * (bw - 4), self._attr("dim"))
            row = dy + 1
            for line in info["lines"]:
                for wrapped in wrap_line(line, bw - 6)[:2]:
                    self._put(row, x + 3, wrapped, self._attr("fg"))
                    row += 1
            hint = "↑↓ выбор · Enter применить · Esc закрыть"
            self._put(y + bh - 2, x + 2, cell_slice(hint, 0, bw - 4), self._attr("dim"))
            return
        if mtype == "themes":
            n = len(THEME_ORDER)
            x, y, bw, bh = self._modal_geom(h, w, 68, n + 7)
            self._box(y, x, bh, bw, "Выбор темы")
            idx = modal.get("index", 0) % n
            for i, key in enumerate(THEME_ORDER):
                sel = i == idx
                current = key == self.cfg.ui_theme
                attr = self._attr("hl") if sel else self._attr("fg")
                mark = "●" if current else "○"
                label = THEME_LABELS.get(key, key)
                line = f"{'❯' if sel else ' '} {mark} {label}"
                self._put(y + 2 + i, x + 2, cell_slice(line, 0, bw - 4), attr)
                self._modal_clicks.append((y + 2 + i, y + 2 + i, x + 1, x + bw - 2, f"pick:{i}"))
            self._put(y + bh - 2, x + 2, "↑↓ выбор · Enter применить · Esc закрыть", self._attr("dim"))
            return
        if mtype == "whattodo":
            x, y, bw, bh = self._modal_geom(h, w, 66, 13)
            self._box(y, x, bh, bw, "Что сделать?")
            qlines = wrap_line(modal.get("question", ""), bw - 6)[:2]
            for i, line in enumerate(qlines):
                self._put(y + 2 + i, x + 2, line, self._attr("fg"))
            start = y + 2 + len(qlines) + 1
            idx = modal.get("index", 0) % len(WHAT_TO_DO_OPTIONS)
            for i, (_key, title, _desc) in enumerate(WHAT_TO_DO_OPTIONS):
                sel = i == idx
                attr = self._attr("hl") if sel else self._attr("fg")
                line = f"{'❯' if sel else ' '} {'●' if sel else '○'} {title}"
                self._put(start + i, x + 2, cell_slice(line, 0, bw - 4), attr)
                self._modal_clicks.append((start + i, start + i, x + 1, x + bw - 2, f"pick:{i}"))
            desc = WHAT_TO_DO_OPTIONS[idx][2]
            self._put(y + bh - 3, x + 2, cell_slice(desc, 0, bw - 4), self._attr("dim"))
            self._put(y + bh - 2, x + 2, "↑↓ или мышь — выбор · Enter подтвердить · Esc — отмена", self._attr("dim"))
            return
        if mtype in ("models", "chats"):
            items = self._modal_list(mtype)
            title = "Выбор модели" if mtype == "models" else "История чатов"
            x, y, bw, bh = self._modal_geom(h, w, 72, 16)
            self._box(y, x, bh, bw, title)
            if mtype == "models" and not modal.get("loaded"):
                self._put(y + 2, x + 2, SPINNER[self._frame % len(SPINNER)] + " Загружаю модели…", self._attr("warn"))
            elif not items:
                self._put(y + 2, x + 2, "Список пуст", self._attr("dim"))
            else:
                list_h = bh - 4
                scroll = modal.get("scroll", 0)
                idx = modal.get("index", 0)
                if idx < scroll:
                    scroll = idx
                elif idx >= scroll + list_h:
                    scroll = idx - list_h + 1
                modal["scroll"] = scroll
                for i in range(list_h):
                    n = scroll + i
                    if n >= len(items):
                        break
                    sel = n == idx
                    if mtype == "models":
                        key, label = items[n]
                        current = (key == "auto" and not self.cfg.selected_model) or key == self.cfg.selected_model
                        line = f"{'●' if current else '○'} {label}"
                    else:
                        chat = items[n]
                        current = chat["id"] == self.current_id
                        line = f"{'●' if current else '○'} {chat.get('title', 'Чат')}  ({len(chat['messages'])} сообщ.)"
                    attr = self._attr("hl") if sel else self._attr("fg")
                    self._put(y + 2 + i, x + 2, cell_slice(line, 0, bw - 4), attr)
                    self._modal_clicks.append((y + 2 + i, y + 2 + i, x + 1, x + bw - 2, f"pick:{n}"))
            hint = "↑↓ · Enter выбрать · Esc закрыть"
            if mtype == "chats":
                hint += " · Ctrl+N новый · d удалить"
            if mtype == "models" and modal.get("notes"):
                hint = (modal["notes"][0] + " · " + hint)[:bw - 4]
            self._put(y + bh - 2, x + 2, cell_slice(hint, 0, bw - 4), self._attr("dim"))
            return

    def _render_help(self, h: int, w: int) -> None:
        modal = self.modal
        assert modal is not None
        x, y, bw, bh = self._modal_geom(h, w, 86, max(12, h - 4))
        self._box(y, x, bh, bw, "Справка NanoCode")
        tab = modal.get("tab", 0) % len(HELP_TABS)
        tx = x + 2
        for i, title in enumerate(HELP_TABS):
            label = f" {title} "
            attr = self._attr("hl") if i == tab else self._attr("dim")
            self._put(y + 1, tx, label, attr)
            self._modal_clicks.append((y + 1, y + 1, tx, tx + display_width(label) - 1, f"helptab:{i}"))
            tx += display_width(label) + 1
        query = modal.get("query", "")
        shown = query if query else "поиск по справке…"
        self._put(y + 2, x + 2, cell_slice("/ " + shown, 0, bw - 4), self._attr("fg" if query else "dim"))
        lines = self._help_lines()
        list_y0 = y + 3
        list_h = max(1, bh - 5)
        total = len(lines)
        scroll = min(modal.get("scroll", 0), max(0, total - list_h))
        modal["scroll"] = scroll
        if not lines:
            self._put(list_y0, x + 2, "Ничего не найдено", self._attr("dim"))
        for i, line in enumerate(lines[scroll:scroll + list_h]):
            self._put(list_y0 + i, x + 2, cell_slice(line, 0, bw - 4), self._attr("fg"))
        if total > list_h:
            pos = f" {scroll + 1}-{min(total, scroll + list_h)}/{total} "
            self._put(list_y0, x + bw - 2 - display_width(pos), pos, self._attr("dim"))
        hint = "Tab / ←→ — вкладка · ввод — поиск · ↑↓ PgUp PgDn — прокрутка · Esc — закрыть"
        self._put(y + bh - 2, x + 2, cell_slice(hint, 0, bw - 4), self._attr("dim"))

    def _render_details(self, h: int, w: int) -> None:
        modal = self.modal
        key = modal.get("key", "model")
        info = self.sysinfo
        used = self._tokens_used()
        ctx = self.context_window
        if key == "model":
            title = "Модель и подключение"
            lines = [
                f"Модель:      {self.model_name or 'N/A'}",
                f"Провайдер:   {self.model_provider or 'N/A'}",
                f"Статус:      {self.pool_state}",
                f"Режим:       {mode_label(self.ai_mode)}",
                f"API URL:     {self.cfg.openrouter_base}",
                f"Ключ:        {'задан (600)' if self.cfg.openrouter_api_key else 'не задан'}",
                f"Контекст:    {ctx if ctx else 'N/A'}",
                f"Ollama:      {self.cfg.ollama_base}",
                f"Поиск:       {self.cfg.search_provider}",
            ]
            if self.pool is not None:
                lines.append("")
                lines.append("Доступные маршруты пула:")
                for wk in self.pool.workers:
                    lines.append(f"  AI-{wk.slot + 1} {wk.title}: {wk.route.provider}:{wk.route.model}")
        elif key == "providers":
            title = "Дополнительные ИИ и GitHub"
            lines = [
                "Ключи (сохраняются в конфиг с правами 600):",
                f"  OpenRouter:  {'задан' if self.cfg.openrouter_api_key else 'нет'}",
                f"  Pollinations:{' задан' if self.cfg.pollinations_api_key else ' нет'}",
                f"  Groq:        {'задан' if self.cfg.groq_api_key else 'нет'}",
                f"  Gemini:      {'задан' if self.cfg.gemini_api_key else 'нет'}",
                f"  Mistral:     {'задан' if self.cfg.mistral_api_key else 'нет'}",
                f"  Cerebras:    {'задан' if self.cfg.cerebras_api_key else 'нет'}",
                f"  GitHub:      {'задан' if self.cfg.github_token else 'нет'}",
                "",
                "Подключить из терминала:",
                "  nanocode key openrouter | pollinations | groq | gemini | mistral | cerebras | github",
                "  GitHub-токен также включает GitHub Models.",
                "",
                "Пул: 10 ИИ-ролей, до 10 разных бесплатных моделей.",
                "Локальный Ollama и Pollinations без ключа включаются сами.",
            ]
        elif key == "tokens":
            title = "TOKENS LEFT · контекстное окно"
            left = max(0, ctx - used) if ctx else None
            lines = [
                "Оценка по текущему диалогу (1 токен ≈ 4 символа).",
                f"Использовано:  {used} токенов",
                f"Лимит модели:  {ctx if ctx else 'N/A'}",
                f"Осталось:      {left if left is not None else 'N/A'}",
            ]
            if ctx and used:
                lines.append(f"Заполнено:     {min(100, int(used / ctx * 100))}%")
            if not ctx:
                lines.append("")
                lines.append("Лимит недоступен: данные о модели не получены.")
        elif key == "ram":
            title = "RAM · оперативная память"
            lines = [
                f"Использовано: {info['ram_used']}",
                f"Свободно:     {info['ram_free']}",
                f"Всего:        {info['ram_total']}",
                f"Загрузка:     {info['ram_percent']}",
            ]
        elif key == "cpu":
            title = "CPU · процессор"
            lines = [
                f"Процессор: {info['cpu_name']}",
                f"Загрузка:  {info['cpu_percent']} (load {info['cpu_load']})",
                f"Ядра:      {info['cpu_cores']}",
                f"Потоки:    {info['cpu_threads']}",
                f"Частота:   {info['cpu_freq']}",
            ]
        elif key == "gpu":
            title = "GPU · видеокарта"
            lines = [
                f"Видеокарта: {info['gpu_name']}",
                f"Загрузка:   {info['gpu_util']}",
                f"VRAM:       {info['gpu_vram']}",
                f"Температура:{info['gpu_temp']}",
            ]
            if info["gpu_name"] == "N/A":
                lines.append("")
                lines.append("nvidia-smi не найден или GPU недоступен.")
        elif key == "disk":
            title = "DISK · диск"
            lines = [
                f"Точка:     {info['disk_mount']}",
                f"Занято:    {info['disk_used']}",
                f"Свободно:  {info['disk_free']}",
                f"Всего:     {info['disk_total']}",
                f"Заполнено: {info['disk_percent']}",
                "",
                f"Система: {info['os']} · {info['host']} · {info['kernel']}",
            ]
        elif key == "perf":
            title = "PERFORMANCE · производительность"
            elapsed = (time.perf_counter() - self.busy_start) if self.busy and self.busy_start else self._last_elapsed
            speed = "N/A"
            if self.busy and self._stream_chars and elapsed:
                speed = f"{max(1, self._stream_chars // 4) / max(0.2, elapsed):.1f} токенов/с"
            elif self._perf_tps:
                speed = f"{self._perf_tps:.1f} токенов/с"
            ops_done = sum(1 for op in self.ops if op.get("status") == "✓")
            ops_err = sum(1 for op in self.ops if op.get("status") == "✕")
            lines = [
                f"Скорость:        {speed}",
                f"Время задачи:    {f'{elapsed:.1f} с' if elapsed is not None else 'N/A'}",
                f"Операций:        {ops_done + ops_err} (успешно {ops_done}, ошибок {ops_err})",
                f"Поток сейчас:    {'да' if self.busy else 'нет'}",
                "",
                "Скорость считается по реальному потоку ответа; для короткого ответа она N/A.",
                "Журнал операций: клик по строке EXECUTION LOG.",
            ]
        elif key == "project":
            title = "PROJECT · проект"
            files_count = info.get("files_count", "N/A")
            lines = [
                f"Название:     {self.workspace.root.name or 'N/A'}",
                f"Директория:   {self.workspace.root}",
                f"Файлов:       {files_count}",
                f"Изменено ИИ:  {len(self._changed_files)}",
            ]
            if self._changed_files:
                lines.append("")
                lines.append("Изменённые файлы:")
                lines += [f"  {name}" for name in sorted(self._changed_files)[:20]]
        elif key == "system":
            title = "SYSTEM · система"
            lines = [
                f"RAM:       {info['ram_used']} / {info['ram_total']} ({info['ram_percent']})",
                f"Свободно:  {info['ram_free']}",
                f"CPU:       {info['cpu_percent']} (load {info['cpu_load']})",
                f"Ядра:      {info['cpu_cores']} / потоки {info['cpu_threads']}",
                f"Диск:      {info['disk_used']} / {info['disk_total']} ({info['disk_percent']})",
                "",
                f"Система: {info['os']} · {info['host']} · {info['kernel']}",
                "Нажмите на RAM или CPU в панели, чтобы открыть подробности.",
            ]
        elif key == "hotkeys":
            title = "Горячие клавиши"
            lines = [
                "Enter        отправить сообщение",
                "Shift+Enter  новая строка (также Ctrl+J)",
                "Tab          чат/ввод; в подсказке команд — подставить",
                "↑ / ↓        история ввода (в однострочном поле)",
                "PgUp PgDn    прокрутка чата (вне ввода)",
                "Home / End   начало и конец списка чата",
                "Ctrl+C       остановить операцию / выход",
                "Ctrl+Y       копировать последний блок кода",
                "Ctrl+B       скрыть или показать боковую панель",
                "Ctrl+N       новый чат",
                "Ctrl+F       настройки",
                "Ctrl+H       скрытые файлы в меню выбора",
                "Ctrl+L       перейти к корню / в меню выбора",
                "F1           справка (команды, клавиши, режимы)",
                "F5           STOP генерации",
                "F10          выход",
                "Ctrl+D       выход",
                "Клик по ответу — скопировать текст ответа",
                "Клик по полосе прокрутки — перейти к месту",
            ]
        else:
            title = "Подробности"
            lines = ["N/A"]
        max_lines = max(4, h - 8)
        total = len(lines)
        scroll = min(modal.get("scroll", 0), max(0, total - max_lines))
        modal["scroll"] = scroll
        x, y, bw, bh = self._modal_geom(h, w, 72, max_lines + 4)
        max_lines = max(1, bh - 4)
        self._box(y, x, bh, bw, title)
        for i, line in enumerate(lines[scroll:scroll + max_lines]):
            self._put(y + 2 + i, x + 2, cell_slice(line, 0, bw - 4), self._attr("fg"))
        self._put(y + bh - 2, x + 2, "Esc / Enter / клик — закрыть · ↑↓ прокрутка", self._attr("dim"))
        self._modal_clicks = [(y, y + bh - 1, x, x + bw - 1, "close")]

    def _render_picker(self, h: int, w: int) -> None:
        modal = self.modal
        if modal.get("entries") is None:
            modal["entries"] = self._picker_entries(modal)
        entries = modal["entries"]
        path = modal.get("path", Path("/"))
        x, y, bw, bh = self._modal_geom(h, w, 76, max(10, h - 4))
        title = "Выбор папки проекта" if modal["type"] == "picker" else "Диски и накопители"
        self._box(y, x, bh, bw, title)
        last = modal.get("offer_last")
        if modal["type"] == "picker":
            self._put(y + 1, x + 2, cell_slice(f" {path}", 0, bw - 4), self._attr("accent"))
        list_y0 = y + 2
        list_h = bh - 6
        modal["_list_y0"] = list_y0
        modal["_list_y1"] = list_y0 + list_h - 1
        idx = modal.get("index", 0)
        if entries:
            idx = max(0, min(idx, len(entries) - 1))
        modal["index"] = idx
        scroll = modal.get("scroll", 0)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + list_h:
            scroll = idx - list_h + 1
        modal["scroll"] = scroll
        for i in range(list_h):
            n = scroll + i
            if n >= len(entries):
                break
            kind, label, _value = entries[n]
            sel = n == idx
            prefix = {"dir": "▸ ", "file": "  ", "up": "↑ ", "root": "⌂ ", "mount": "⛁ ",
                      "select": "✓ ", "last": "↻ ", "selectfile": "✓ "}.get(kind, "  ")
            attr = self._attr("hl") if sel else (self._attr("accent") if kind in ("dir", "select", "last", "mount") else self._attr("fg"))
            self._put(list_y0 + i, x + 2, cell_slice(prefix + label, 0, bw - 4), attr)
        if len(entries) > list_h:
            self._put(list_y0 + list_h - 1, x + bw - 14, f"{idx + 1}/{len(entries)}", self._attr("dim"))
        hint = "↑↓ выбор · → открыть · ← назад · Enter выбрать · Ctrl+L корень · Ctrl+H скрытые · Esc"
        self._put(y + bh - 2, x + 2, cell_slice(hint, 0, bw - 4), self._attr("dim"))

    def _render_files(self, h: int, w: int) -> None:
        modal = self.modal
        if modal.get("entries") is None:
            modal["entries"] = self._picker_entries(modal)
        entries = modal["entries"]
        x, y, bw, bh = self._modal_geom(h, w, 70, 16)
        self._box(y, x, bh, bw, f"Файлы проекта: {self.workspace.root}")
        list_h = bh - 4
        modal["_list_y0"] = y + 2
        modal["_list_y1"] = y + 2 + list_h - 1
        idx = max(0, min(modal.get("index", 0), max(0, len(entries) - 1)))
        modal["index"] = idx
        scroll = modal.get("scroll", 0)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + list_h:
            scroll = idx - list_h + 1
        modal["scroll"] = scroll
        for i in range(list_h):
            n = scroll + i
            if n >= len(entries):
                break
            kind, label, _value = entries[n]
            marker = "▸ " if kind == "dir" else "  "
            attr = self._attr("hl") if n == idx else self._attr("fg")
            self._put(y + 2 + i, x + 2, cell_slice(marker + label, 0, bw - 4), attr)
        self._put(y + bh - 2, x + 2, "↑↓ · → открыть · ← назад · Enter вставить /read · Esc закрыть", self._attr("dim"))


HELP_TEXT = """**Команды NanoCode**

- `/new`, `/chats`, `/rename <имя>`, `/del`, `/clear` — чаты
- `/model` — выбрать модель и провайдера, `/settings` — настройки (включая токены)
- `/mode` — выбрать режим ИИ: Faster, Planner, Worker, Downloader
- `/themes` — выбрать тему интерфейса (12 тем)
- `/search <запрос>` — веб-поиск с источниками
- Просто напишите обычными словами «создай игру змейка» — ИИ создаст файлы в папке проекта
- `/build <запрос>` — то же явно: создать или изменить проект через ИИ
- `/ls [папка]`, `/tree [глубина]`, `/read <файл>`, `/find <текст>` — файлы проекта
- `/create <файл> <описание>`, `/edit <файл> <инструкция>` — создать/изменить файл через ИИ
- `/mkdir <папка>`, `/mv <файл> <новое>`, `/rm <файл>` — папки, переименование, удаление
- `/run <команда>` — выполнить команду Linux (опасные — с подтверждением)
- `/test` — запустить тесты проекта
- `/pkg <имя>` — скачать и установить пакет (pacman, pkg в Termux, apt, dnf…); `/pkg pip <имя>`, `/pkg npm <имя>`
- `/download <ссылка> [файл или папка]` — скачать файл из интернета в папку проекта (ещё: `/dl`)
- `/gh` — GitHub: `/gh token`, `/gh status`, `/gh repos`, `/gh commits <репо>`, `/gh push <репо> <сообщение>`, `/gh branch`, `/gh pr`, `/gh create-repo`
- `/copy` — скопировать последний блок кода
- `/status`, `/exit`

**Файлы проекта:** при выборе папки ИИ может читать, создавать, изменять и удалять файлы только внутри неё. Созданные файлы видны в чате и в папке.

**Клавиши:** Enter — отправить · Shift+Enter — строка · Tab — чат/ввод · ↑↓ — история ввода · Ctrl+B — боковая панель · Ctrl+C — стоп · Ctrl+Y — копировать код · Ctrl+N — новый чат · Ctrl+F — настройки · F1 — справка · F5 — STOP.

**Мышь:** клик по ответу копирует текст · клик по полосе прокрутки переходит к месту · колесо прокручивает чат.

**Лог:** клик по EXECUTION LOG открывает журнал; если есть ошибки, показываются только ошибки.
"""


def run_tui(cfg: Config | None = None, workspace: str | None = None) -> int:
    cfg = cfg or load_config()
    return NanoTUI(cfg, workspace).run()
