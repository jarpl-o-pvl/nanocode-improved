"""Subagents for NanoCode: delegate a task to a separate AI context.

Each subagent runs an independent chat with its own system prompt and
returns its final answer. The real autonomous runner lives in
``nanocode.agent``; the helpers below stay for simple one-shot delegation.

Every role has a short English title and a Russian hint. The title is shown
in the Thinking tree («Запускаю субагента Developer Agent: ...»), the hint
is shown in the system prompt of the main agent.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed


# role -> system prompt for the subagent
ROLES: dict[str, str] = {
    "developer": "Ты субагент-разработчик: пишешь и правишь код, используешь инструменты.",
    "analyst": "Ты субагент-аналитик: изучаешь проект, архитектуру, зависимости и объясняешь, как всё устроено.",
    "tester": "Ты субагент-тестировщик: запускаешь тесты, пишешь новые тесты, проверяешь результат и сообщаешь процент успешных.",
    "debugger": "Ты субагент по поиску ошибок: находишь причину падений, читаешь логи и трассировки, исправляешь и перепроверяешь.",
}

# role -> (English title shown in Thinking, Russian hint shown in the tool list)
ROLE_INFO: dict[str, tuple[str, str]] = {
    "developer": ("Developer Agent", "пишет и правит код проекта"),
    "analyst": ("Analyst Agent", "изучает проект, архитектуру и зависимости"),
    "tester": ("Tester Agent", "запускает и пишет тесты, проверяет результат"),
    "debugger": ("Debugger Agent", "находит причину ошибок и исправляет её"),
}


def role_title(role: str) -> str:
    """Return the human title of a subagent role (for the Thinking line)."""
    key = str(role or "").strip().lower()
    info = ROLE_INFO.get(key)
    if info is not None:
        return info[0]
    return key or "Developer Agent"


def role_hint(role: str) -> str:
    key = str(role or "").strip().lower()
    info = ROLE_INFO.get(key)
    return info[1] if info is not None else ""


def role_catalog() -> str:
    """Compact list of all subagent roles for the main agent system prompt."""
    lines: list[str] = []
    for key in ROLES:
        title, hint = ROLE_INFO.get(key, (key, ""))
        lines.append(f"- {key} — {title}: {hint}")
    return "\n".join(lines)


def run_subagent(pool, task: str, role: str = "developer", context: str = "") -> dict:
    """Run one subagent synchronously. Returns {role, task, answer, error}."""
    system = ROLES.get(role, ROLES["developer"])
    if context:
        system += "\n\nКонтекст:\n" + context[:4000]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    try:
        answer, route = pool.ask(messages, preferred_slot=0, max_tokens=1200, temperature=0.3)
        return {"role": role, "task": task, "answer": answer, "route": f"{route.provider}:{route.model}", "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"role": role, "task": task, "answer": "", "route": None, "error": str(exc)}


def run_parallel(pool, tasks: list[dict]) -> list[dict]:
    """Run many subagents in parallel. tasks: [{task, role, context}]."""
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(16, len(tasks) or 1)) as ex:
        futures = [ex.submit(run_subagent, pool, t.get("task", ""), t.get("role", "developer"), t.get("context", "")) for t in tasks]
        for f in as_completed(futures):
            results.append(f.result())
    return results


__all__ = [
    "ROLE_INFO",
    "ROLES",
    "role_catalog",
    "role_hint",
    "role_title",
    "run_parallel",
    "run_subagent",
]
