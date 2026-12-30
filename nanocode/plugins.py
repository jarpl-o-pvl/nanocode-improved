"""Plugins for NanoCode: loadable Python modules from a plugins directory.

A plugin is a .py file in ~/.config/nanocode/plugins/ or
<workspace>/.nanocode/plugins/. It may define register(registry) and add its
own tools:

    def register(registry):
        registry.add(
            "hello", lambda ctx, args: f"Привет, {args.get('name', 'мир')}!",
            label="Говорю привет {name}", description="Пример инструмента",
            icon="★", kind="plugin",
        )

If register() takes no arguments it is called as register(). Failures in one
plugin do not stop others.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from .config import config_dir


def plugin_dirs(workspace_root=None):
    dirs = [config_dir() / "plugins"]
    if workspace_root is not None:
        dirs.append(Path(workspace_root) / ".nanocode" / "plugins")
    return dirs


def list_plugins(workspace_root=None) -> list[dict]:
    out = []
    seen = set()
    for d in plugin_dirs(workspace_root):
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.py")):
            if p.name in seen:
                continue
            seen.add(p.name)
            out.append({"name": p.stem, "path": str(p)})
    return out


def install_plugin(source: str, name: str = "", workspace_root=None, scope: str = "global") -> Path:
    """Install a plugin from a local .py file path (copy into plugins dir)."""
    src = Path(source).expanduser()
    if not src.is_file():
        raise FileNotFoundError(f"Файл плагина не найден: {source}")
    directory = config_dir() / "plugins"
    if scope == "project" and workspace_root is not None:
        directory = Path(workspace_root) / ".nanocode" / "plugins"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (name if name.endswith(".py") else (name or src.name))
    if not target.name.endswith(".py"):
        target = target.with_suffix(".py")
    target.write_bytes(src.read_bytes())
    return target


def remove_plugin(name: str, workspace_root=None) -> int:
    removed = 0
    stem = Path(name).stem
    for d in plugin_dirs(workspace_root):
        target = d / f"{stem}.py"
        if target.is_file():
            target.unlink()
            removed += 1
    return removed


def load_plugins(workspace_root=None, registry=None) -> list[str]:
    loaded = []
    for d in plugin_dirs(workspace_root):
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.py")):
            try:
                spec = importlib.util.spec_from_file_location(f"nanocode_plugin_{p.stem}", p)
                if not (spec and spec.loader):
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "register"):
                    try:
                        mod.register(registry)
                    except TypeError:
                        mod.register()
                loaded.append(p.stem)
            except Exception:
                continue
    return loaded
