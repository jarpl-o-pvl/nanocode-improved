#!/usr/bin/env python3
"""Apply the «Рассуждение» toggle patch to nanocode/tui.py (idempotent)."""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path("nanocode/tui.py")
s = path.read_text(encoding="utf-8")


def rep(old, new):
    global s
    if old in s:
        s = s.replace(old, new, 1)
        return True
    return False


rep(
    "        self._mode_switch: str | None = None\n",
    "        self._mode_switch: str | None = None\n        self._reasoning_enabled: bool = True\n",
)

old_thinking = """    def _thinking_lines(self) -> list[tuple[str, str]]:
        \"\"\"Real execution steps from ``self.ops`` (no invented scenario).\"\"\"
        out: list[tuple[str, str]] = []
        if self._mode_switch:"""
new_thinking = """    def _thinking_lines(self, width: int | None = None) -> list[tuple[str, str]]:
        \"\"\"Real execution steps from ``self.ops`` (no invented scenario).

        Two display modes, selected by the ``Рассуждение`` toggle next to the
        input field:
        * enabled  - full Thinking tree with vertical branches (``├─``/``└─``);
        * disabled - compact full-width shimmer line plus one action line.
        \"\"\"
        if not getattr(self, "_reasoning_enabled", True):
            w = width if width is not None else getattr(self, "_w", 80)
            try:
                w = int(w)
            except (TypeError, ValueError):
                w = 80
            if w < 20:
                w = 80
            unit = "⠋ Thinking  "
            repeat = unit * ((w // len(unit)) + 2)
            shift = getattr(self, "_frame", 0) % len(unit)
            shimmer = (repeat[shift:] + repeat[:shift])[:w]
            ops = getattr(self, "ops", []) or []
            current_op = getattr(self, "current_op", None)
            live = ""
            if isinstance(current_op, int) and 0 <= current_op < len(ops):
                live = str(ops[current_op].get("text", "")).strip()
            elif ops:
                live = str(ops[-1].get("text", "")).strip()
            if not live:
                live = "Генерация ответа" if getattr(self, "busy", False) else "Ожидание"
            spinner = SPINNER[getattr(self, "_frame", 0) % len(SPINNER)]
            action = f"{spinner} {live}"
            action = action[:w].ljust(w)
            return [(shimmer, "special"), (action, "special")]
        out: list[tuple[str, str]] = []
        if self._mode_switch:"""
rep(old_thinking, new_thinking)

rep(
    """        buttons = [
            ("files", " Файлы "),
            ("model", " Модель "),
            ("mode", f" {mode_label(self.ai_mode)} "),
        ]
""",
    """        buttons = [
            ("files", " Файлы "),
            ("model", " Модель "),
            ("mode", f" {mode_label(self.ai_mode)} "),
            ("reasoning", " Рассуждение: Вкл " if getattr(self, "_reasoning_enabled", True) else " Рассуждение: Выкл "),
        ]
""",
)

rep(
    """                elif action == "mode":
                    self._open_modes()
""",
    """                elif action == "mode":
                    self._open_modes()
                elif action in ("reasoning", "thinking", "thinking_toggle", "reasoning_toggle", "toggle_reasoning", "toggle_thinking"):
                    self._toggle_reasoning()
""",
)

anchor = "    def _files_lines(self, msg: dict) -> list[tuple[str, str]]:"
helper_block = '''    def _normalize_reasoning_value(self, value: object) -> bool:
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("off", "false", "0", "no", "compact", "simple", "disabled", "hide", "hidden"):
                return False
            if v in ("on", "true", "1", "yes", "full", "detailed", "enabled", "show"):
                return True
        return bool(value)

    def _set_reasoning_enabled(self, value: object) -> None:
        self._reasoning_enabled = self._normalize_reasoning_value(value)

    def _toggle_reasoning(self) -> None:
        self._reasoning_enabled = not getattr(self, "_reasoning_enabled", True)

    _toggle_thinking = _toggle_reasoning

    @property
    def reasoning(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @reasoning.setter
    def reasoning(self, value: object) -> None:
        self._set_reasoning_enabled(value)

    @property
    def reasoning_enabled(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @reasoning_enabled.setter
    def reasoning_enabled(self, value: object) -> None:
        self._set_reasoning_enabled(value)

    @property
    def thinking(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @thinking.setter
    def thinking(self, value: object) -> None:
        self._set_reasoning_enabled(value)

    @property
    def thinking_enabled(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @thinking_enabled.setter
    def thinking_enabled(self, value: object) -> None:
        self._set_reasoning_enabled(value)

    @property
    def show_thinking(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @show_thinking.setter
    def show_thinking(self, value: object) -> None:
        self._set_reasoning_enabled(value)

    @property
    def thinking_mode(self) -> bool:
        return getattr(self, "_reasoning_enabled", True)

    @thinking_mode.setter
    def thinking_mode(self, value: object) -> None:
        self._set_reasoning_enabled(value)

'''
if anchor in s and helper_block not in s:
    s = s.replace(anchor, helper_block + anchor, 1)

path.write_text(s, encoding="utf-8")
print("patched", path)
