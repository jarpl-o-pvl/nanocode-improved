"""Work modes of NanoCode: Faster, Planner, Worker, Downloader.

A mode changes the system prompt, generation limits and how the assistant
behaves. The mode also drives automatic switching when the user asks for a
big project, an idea plan or a program installation.
"""

from __future__ import annotations

import re

MODE_ORDER = ("faster", "planner", "worker", "downloader")

MODES: dict[str, dict] = {
    "faster": {
        "title": "Faster",
        "icon": "»",
        "tagline": "Быстрый универсал — умеет всё понемногу",
        "lines": (
            "Отвечает на вопросы, пишет код, создаёт файлы и ищет информацию.",
            "Лучший выбор для повседневных задач и небольших правок.",
        ),
        "temperature": 0.4,
        "max_tokens": 2400,
        "prompt": (
            "Режим Faster: работай быстро и по делу. Отвечай кратко, "
            "сразу переходи к решению и создавай нужные файлы."
        ),
    },
    "planner": {
        "title": "Planner",
        "icon": "≡",
        "tagline": "Планировщик идей и вариантов",
        "lines": (
            "Продумывает идеи, разбивает задачу на понятные шаги.",
            "Показывает несколько вариантов решения и помогает выбрать лучший.",
        ),
        "temperature": 0.6,
        "max_tokens": 2200,
        "prompt": (
            "Режим Planner: сначала составь короткий план. Предложи 2–4 варианта "
            "решения с плюсами и минусами и помоги выбрать. Не создавай файлы, "
            "пока пользователь не выбрал вариант."
        ),
    },
    "worker": {
        "title": "Worker",
        "icon": "⚙",
        "tagline": "Глубокий мыслитель — долго думает и рассуждает",
        "lines": (
            "Очень долго думает, рассуждает и проверяет каждую деталь.",
            "Разбирает большие проекты на части и доводит их до конца.",
        ),
        "temperature": 0.3,
        "max_tokens": 4000,
        "prompt": (
            "Режим Worker: думай глубоко и тщательно. Рассуждай над задачей, "
            "проверяй детали и граничные случаи. Для большого проекта сразу "
            "создай все нужные файлы блоками === FILE: путь ===."
        ),
    },
    "downloader": {
        "title": "Downloader",
        "icon": "↓",
        "tagline": "Только загрузка и установка программ",
        "lines": (
            "Находит и устанавливает программы, пакеты и инструменты.",
            "Ничего лишнего: только поиск, загрузка и установка.",
        ),
        "temperature": 0.2,
        "max_tokens": 1200,
        "prompt": (
            "Режим Downloader: ты только качаешь и устанавливаешь программы. "
            "Не создавай проект и не пиши длинных объяснений. Назови точное имя "
            "пакета и напомни, что его можно установить командой /pkg <имя>. "
            "Для обычного файла по ссылке подскажи команду /download <ссылка>."
        ),
    },
}

WHAT_TO_DO_OPTIONS = (
    ("download", "Установить программу", "Переключить режим на Downloader и установить"),
    ("ask", "Спросить ИИ", "Просто ответить на сообщение в текущем режиме"),
    ("cancel", "Отмена", "Не отправлять сообщение · Esc"),
)

_INSTALL_RE = re.compile(
    r"(?:\b(?:установ\w*|инсталл\w*|скача\w*|скачит\w*|загруз\w*|постав\w*|"
    r"найди\s+и\s+установ\w*|install\w*|download\w*)\b|"
    r"\b(?:apt(?:-get)?|pacman|yay|paru|pkg|dnf|zypper|apk)\s+(?:-[A-Za-z]+\s+)*"
    r"(?:install|add|-S)\b|\bpip\s+install\b|\bnpm\s+(?:i|install)\b)",
    re.IGNORECASE,
)
_PLAN_RE = re.compile(
    r"(?:\b(?:спланир\w*|план\b|планиров\w*|иде[йя]\w*|вариант\w*|"
    r"brainstorm\w*|придумай\s+иде\w*|предложи\s+(?:иде\w*|вариант\w*)|"
    r"что\s+лучше|как\s+лучше|с\s+чего\s+начать|план\s+действий)\b|"
    r"\bplan\b|\bideas?\b)",
    re.IGNORECASE,
)
_CREATE_RE = re.compile(
    r"\b(?:созда\w*|сдела\w*|напиш\w*|написа\w*|разработ\w*|собер\w*|"
    r"постро\w*|сгенер\w*|реализу\w*|create\w*|make\w*|build\w*|develop\w*)\b",
    re.IGNORECASE,
)
_PROJECT_NOUN_RE = re.compile(
    r"\b(?:проект\w*|сайт\w*|приложени\w*|игр[ауыое]?\w*|бот\w*|программ\w*|"
    r"сервис\w*|платформ\w*|редактор\w*|магазин\w*|портал\w*|парсер\w*|"
    r"дашборд\w*|dashboard\w*|website\w*|web\s*app\w*|application\w*|"
    r"game\w*|project\w*|api\b|crud\b|интерфейс\w*|систем\w*|"
    r"мессенджер\w*|трекер\w*|календар\w*|скрипт\w*|утилит\w*)\b",
    re.IGNORECASE,
)
_BIG_WORDS_RE = re.compile(
    r"\b(?:больш\w*|крупн\w*|огромн\w*|полноценн\w*|многостраничн\w*|"
    r"сложн\w*|цел\w*|big|large|full\w*|complete|entire|whole)\b",
    re.IGNORECASE,
)


def mode_info(key: str) -> dict:
    return MODES.get(key, MODES["faster"])


def mode_title(key: str) -> str:
    return mode_info(key)["title"]


def mode_label(key: str) -> str:
    info = mode_info(key)
    return f"{info['icon']} {info['title']}"


def mode_prompt(key: str) -> str:
    return mode_info(key)["prompt"]


def mode_params(key: str) -> tuple[float, int]:
    info = mode_info(key)
    return float(info["temperature"]), int(info["max_tokens"])


def looks_like_install(text: str) -> bool:
    """True when a message asks to install or download a program."""
    lowered = (text or "").strip()
    if not lowered:
        return False
    return bool(_INSTALL_RE.search(lowered))


def is_big_project(text: str) -> bool:
    """True when a message asks to build a big or complex project."""
    raw = (text or "").strip()
    if not raw:
        return False
    if not _CREATE_RE.search(raw) and not _BIG_WORDS_RE.search(raw):
        return False
    nouns = {m.group(0).lower()[:6] for m in _PROJECT_NOUN_RE.finditer(raw)}
    if not nouns:
        return False
    if _BIG_WORDS_RE.search(raw):
        return True
    if len(raw) >= 120:
        return True
    return len(nouns) >= 2


def detect_mode(text: str) -> str | None:
    """Pick the best mode for a request, or None when no switch is needed."""
    raw = (text or "").strip()
    if not raw:
        return None
    if looks_like_install(raw) and not _CREATE_RE.search(raw):
        return "downloader"
    if is_big_project(raw):
        return "worker"
    if _PLAN_RE.search(raw) and not _CREATE_RE.search(raw):
        return "planner"
    if _PLAN_RE.search(raw) and re.search(r"\b(?:план|иде|вариант|plan|idea)", raw, re.I):
        return "planner"
    if _CREATE_RE.search(raw) and _PROJECT_NOUN_RE.search(raw):
        return "faster"
    return None
