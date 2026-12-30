"""Static code analysis helpers for NanoCode tools (standard library only).

Everything here works on real files: project maps, syntax diagnostics,
symbol search, references, import cycles, unused imports, duplicates,
security patterns and formatting through installed tools.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

SKIP_DIRS = {
    ".git", ".nanocode", "node_modules", ".venv", "venv", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    ".idea", ".vscode", ".eggs", "target", ".next", ".tox",
}
MAX_TEXT_BYTES = 1_500_000

LANG_BY_EXT: dict[str, str] = {
    ".py": "python", ".pyw": "python", ".js": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".rs": "rust", ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".go": "go",
    ".rb": "ruby", ".php": "php", ".cs": "csharp", ".swift": "swift", ".dart": "dart",
    ".lua": "lua", ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "css", ".sass": "css",
    ".vue": "vue", ".svelte": "svelte", ".sql": "sql",
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".xml": "xml",
    ".ini": "ini", ".cfg": "ini", ".conf": "ini", ".env": "env",
    ".md": "markdown", ".rst": "markdown", ".txt": "text", ".csv": "csv",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image", ".ico": "image", ".svg": "image",
    ".pdf": "pdf", ".zip": "archive", ".gz": "archive", ".tar": "archive",
    ".mp3": "audio", ".wav": "audio", ".ogg": "audio", ".mp4": "video", ".webm": "video",
    ".ttf": "font", ".otf": "font", ".woff": "font", ".woff2": "font",
}

CONFIG_NAMES = {
    "package.json", "package-lock.json", "pyproject.toml", "setup.py", "setup.cfg",
    "requirements.txt", "Pipfile", "poetry.lock", "Cargo.toml", "Cargo.lock", "go.mod",
    "go.sum", "Makefile", "CMakeLists.txt", "pom.xml", "build.gradle", "build.gradle.kts",
    "composer.json", "Gemfile", "tsconfig.json", "jsconfig.json", "Dockerfile",
    "docker-compose.yml", "docker-compose.yaml", ".gitignore", ".env", "pytest.ini",
    "tox.ini", "ruff.toml", ".ruff.toml", "vite.config.js", "vite.config.ts",
    "webpack.config.js", "next.config.js", "angular.json", ".eslintrc", ".eslintrc.json",
    "deno.json", "bun.lockb", "recipe.yaml", "PKGBUILD",
}

ENTRY_NAMES = {
    "main.py", "app.py", "__main__.py", "server.py", "run.py", "manage.py", "cli.py",
    "index.js", "index.ts", "index.jsx", "index.tsx", "server.js", "main.js", "app.js",
    "main.ts", "app.ts", "main.go", "main.rs", "main.c", "main.cpp", "Main.java",
    "index.html", "index.php", "Program.cs", "lib.rs", "mod.rs", "main.kt",
}


def language_of(path: str | Path) -> str:
    ext = Path(path).suffix.lower()
    return LANG_BY_EXT.get(ext, "text")


def _is_binary_bytes(data: bytes) -> bool:
    return b"\x00" in data[:4096]


def iter_files(root: Path, *, max_files: int = 8000):
    """Yield project files, skipping build and cache folders."""
    root = Path(root)
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            yield path, rel
            count += 1
            if count >= max_files:
                return


def read_text(path: str | Path, max_bytes: int = MAX_TEXT_BYTES) -> str | None:
    try:
        path = Path(path)
        if path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if _is_binary_bytes(data):
        return None
    return data.decode("utf-8", errors="replace")


def file_info(root: Path, rel: str) -> dict:
    root = Path(root)
    path = (root / rel).resolve()
    info: dict = {"path": rel, "exists": path.exists(), "type": "unknown", "language": ""}
    if not path.exists() or not path.is_file():
        return info
    stat = path.stat()
    info["size"] = stat.st_size
    info["language"] = language_of(path)
    ext = path.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        info["type"] = "image"
    elif ext == ".pdf":
        info["type"] = "pdf"
    elif ext in (".zip", ".gz", ".tar", ".bz2", ".xz", ".7z"):
        info["type"] = "archive"
    elif ext in (".mp3", ".wav", ".ogg", ".flac"):
        info["type"] = "audio"
    elif ext in (".mp4", ".webm", ".mov", ".avi"):
        info["type"] = "video"
    else:
        data = None
        try:
            with open(path, "rb") as fh:
                data = fh.read(4096)
        except OSError:
            pass
        info["type"] = "binary" if data is not None and _is_binary_bytes(data) else "text"
        try:
            digest = hashlib.sha1(path.read_bytes()).hexdigest()[:12]
            info["sha1"] = digest
        except OSError:
            pass
        if info["type"] == "text":
            text = read_text(path)
            if text is not None:
                info["lines"] = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
    return info


def glob_files(root: Path, pattern: str, *, max_results: int = 200) -> list[str]:
    root = Path(root)
    pattern = (pattern or "").strip().replace("\\", "/")
    if not pattern:
        return []
    found: list[str] = []
    if any(ch in pattern for ch in "*?[") and "/" in pattern:
        if pattern.startswith("/"):
            pattern = pattern.lstrip("/")
        try:
            matches = sorted(root.glob(pattern))
        except (ValueError, OSError):
            matches = []
        for path in matches:
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            found.append(str(rel))
            if len(found) >= max_results:
                break
    elif any(ch in pattern for ch in "*?["):
        import fnmatch
        for path, rel in iter_files(root, max_files=20000):
            if fnmatch.fnmatch(path.name.lower(), pattern.lower()):
                found.append(str(rel))
                if len(found) >= max_results:
                    break
    else:
        needle = pattern.lower()
        for path, rel in iter_files(root, max_files=20000):
            if needle in path.name.lower() or needle in str(rel).lower():
                found.append(str(rel))
                if len(found) >= max_results:
                    break
    return found


def grep_text(
    root: Path,
    pattern: str,
    *,
    glob: str = "",
    max_results: int = 60,
    ignore_case: bool = False,
    fixed: bool = False,
) -> list[str]:
    root = Path(root)
    if not pattern:
        return []
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = None if fixed else re.compile(pattern, flags)
    except re.error:
        regex = None
        fixed = True
    glob_lower = (glob or "").strip().lower()
    hits: list[str] = []
    for path, rel in iter_files(root, max_files=20000):
        rel_s = str(rel)
        if glob_lower:
            if any(ch in glob_lower for ch in "*?["):
                import fnmatch
                if not fnmatch.fnmatch(rel_s.lower(), glob_lower) and not fnmatch.fnmatch(path.name.lower(), glob_lower):
                    continue
            elif glob_lower not in rel_s.lower():
                continue
        text = read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex is not None:
                hit = bool(regex.search(line))
            elif fixed:
                hit = (pattern.lower() in line.lower()) if ignore_case else (pattern in line)
            else:
                hit = False
            if hit:
                hits.append(f"{rel_s}:{lineno}: {line.strip()[:200]}")
                if len(hits) >= max_results:
                    return hits
    return hits


def _parse_dependencies(root: Path) -> list[str]:
    out: list[str] = []

    def add(kind: str, names) -> None:
        for name in names:
            name = str(name).strip()
            if name and name not in out:
                out.append(f"{kind}: {name}")

    req = root / "requirements.txt"
    if req.is_file():
        names = []
        for line in (read_text(req) or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            name = re.split(r"[<>=!~;\[\s]", line, 1)[0]
            if name:
                names.append(name)
        add("pip", names[:40])

    pj = root / "pyproject.toml"
    if pj.is_file():
        try:
            data = tomllib.loads(read_text(pj) or "")
            project = data.get("project") or {}
            deps = list(project.get("dependencies") or [])
            for extra in (project.get("optional-dependencies") or {}).values():
                deps.extend(extra or [])
            poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
            deps.extend(k for k in poetry if k != "python")
            names = [re.split(r"[<>=!~;\[\s]", str(d), 1)[0] for d in deps]
            add("pyproject", names[:40])
        except Exception:
            pass

    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(read_text(pkg) or "{}")
            names = list((data.get("dependencies") or {}).keys())
            names += list((data.get("devDependencies") or {}).keys())
            add("npm", names[:60])
        except Exception:
            pass

    cargo = root / "Cargo.toml"
    if cargo.is_file():
        try:
            data = tomllib.loads(read_text(cargo) or "")
            add("cargo", list((data.get("dependencies") or {}).keys())[:40])
        except Exception:
            pass

    gomod = root / "go.mod"
    if gomod.is_file():
        text = read_text(gomod) or ""
        names = re.findall(r"^\s*(?:require\s+)?([a-zA-Z0-9_.-]+\.[a-z]+/[^\s]+)\s+v", text, re.M)
        add("go", names[:40])

    composer = root / "composer.json"
    if composer.is_file():
        try:
            data = json.loads(read_text(composer) or "{}")
            add("composer", list((data.get("require") or {}).keys())[:40])
        except Exception:
            pass

    gemfile = root / "Gemfile"
    if gemfile.is_file():
        names = re.findall(r"""^\s*gem\s+['"]([^'"]+)['"]""", read_text(gemfile) or "", re.M)
        add("gem", names[:40])

    return out


def project_map(root: Path) -> str:
    root = Path(root)
    lang_counts: dict[str, int] = {}
    files: list[str] = []
    configs: list[str] = []
    entries: list[str] = []
    total = 0
    for path, rel in iter_files(root, max_files=20000):
        total += 1
        rel_s = str(rel)
        lang = language_of(path)
        lang_counts[lang] = lang_counts.get(lang, 0) + 1
        if path.name in CONFIG_NAMES or path.name.startswith("requirements"):
            configs.append(rel_s)
        if path.name in ENTRY_NAMES or rel_s in ("src/main.py", "src/index.js", "src/main.ts", "src/lib.rs", "src/main.rs"):
            entries.append(rel_s)
        if len(files) < 400:
            files.append(rel_s)
    lines = [f"Папка проекта: {root}", f"Всего файлов: {total}"]
    langs = sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    lines.append("Языки/типы: " + ", ".join(f"{name} — {count}" for name, count in langs[:15] if count))
    if configs:
        lines.append("Конфигурация: " + ", ".join(sorted(configs)[:30]))
    if entries:
        lines.append("Точки входа (кандидаты): " + ", ".join(sorted(entries)[:20]))
    deps = _parse_dependencies(root)
    if deps:
        lines.append("Зависимости: " + ", ".join(deps[:60]))
    lines.append("Файлы (до 400): " + ", ".join(files) if files else "Файлов нет")
    return "\n".join(lines)


def _py_syntax_error(path: Path, rel: str) -> str | None:
    text = read_text(path)
    if text is None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"{rel}: не удалось прочитать ({exc})"
    try:
        compile(text, str(rel), "exec")
    except SyntaxError as exc:
        return f"{rel}:{exc.lineno}: {exc.msg}"
    return None


def check_syntax(root: Path, rel: str | None = None) -> tuple[list[str], int]:
    """Return (diagnostics, checked_files). Runs real compilers/parsers."""
    root = Path(root)
    diags: list[str] = []
    checked = 0
    targets: list[Path]
    if rel:
        path = (root / rel).resolve()
        targets = [path]
    else:
        targets = []
        for path, _rel in iter_files(root, max_files=4000):
            if path.suffix.lower() in (".py", ".pyw", ".json", ".toml", ".js", ".mjs", ".cjs"):
                targets.append(path)
            if len(targets) >= 500:
                break
    node = shutil.which("node")
    for path in targets:
        if not path.is_file():
            diags.append(f"{path}: файл не найден")
            continue
        try:
            shown = str(path.relative_to(root))
        except ValueError:
            shown = str(path)
        ext = path.suffix.lower()
        if ext in (".py", ".pyw"):
            checked += 1
            err = _py_syntax_error(path, shown)
            if err:
                diags.append(err)
        elif ext == ".json":
            checked += 1
            try:
                json.loads(read_text(path) or "")
            except ValueError as exc:
                diags.append(f"{shown}: ошибка JSON: {str(exc)[:160]}")
        elif ext == ".toml":
            checked += 1
            try:
                tomllib.loads(read_text(path) or "")
            except Exception as exc:
                diags.append(f"{shown}: ошибка TOML: {str(exc)[:160]}")
        elif ext in (".js", ".mjs", ".cjs"):
            if not node:
                continue
            checked += 1
            try:
                proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=20)
                if proc.returncode != 0:
                    msg = (proc.stderr or proc.stdout).strip().splitlines()
                    diags.append(f"{shown}: {msg[-1][:200] if msg else 'ошибка синтаксиса'}")
            except Exception as exc:
                diags.append(f"{shown}: {str(exc)[:120]}")
    return diags, checked


def symbols(root: Path, query: str = "", rel: str = "") -> list[str]:
    root = Path(root)
    out: list[str] = []
    needle = (query or "").strip().lower()
    if rel:
        targets = [(root / rel).resolve()]
    else:
        targets = [path for path, _ in iter_files(root, max_files=4000)]
    py_re = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")
    other_re = re.compile(
        r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|enum|struct|trait|impl|fn|func|module)\s+"
        r"(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"
    )
    java_re = re.compile(
        r"^\s*(?:public|private|protected|static|final|abstract|synchronized|override|\s)*"
        r"(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"
    )
    for path in targets:
        if not path.is_file():
            continue
        lang = language_of(path)
        if lang not in ("python", "javascript", "typescript", "rust", "go", "java", "kotlin", "c", "cpp", "csharp", "swift", "ruby", "php", "dart", "lua"):
            continue
        try:
            shown = str(path.relative_to(root))
        except ValueError:
            shown = str(path)
        text = read_text(path)
        if text is None:
            continue
        if lang == "python":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        name = node.name
                        if needle and needle not in name.lower():
                            continue
                        kind = "class" if isinstance(node, ast.ClassDef) else "def"
                        out.append(f"{shown}:{node.lineno}: {kind} {name}")
                continue
        for lineno, line in enumerate(text.splitlines(), 1):
            match = py_re.match(line) or other_re.match(line) or java_re.match(line)
            if match:
                name = match.group(1)
                if needle and needle not in name.lower():
                    continue
                out.append(f"{shown}:{lineno}: {name}")
            if len(out) >= 300:
                return out
    return out


def references(root: Path, name: str, *, max_results: int = 80) -> list[str]:
    name = (name or "").strip()
    if not name:
        return []
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])"
    return grep_text(root, pattern, max_results=max_results)


def _module_name(rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _py_imports(rel: Path, text: str, known: set[str]) -> set[str]:
    edges: set[str] = set()
    current = _module_name(rel)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return edges
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name
                for candidate in (target, target.rsplit(".", 1)[0]):
                    if candidate in known:
                        edges.add(candidate)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                pkg_parts = current.split(".")[:-node.level]
                if node.level > 1:
                    pkg_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)] if pkg_parts else []
                base = ".".join([p for p in pkg_parts + ([base] if base else []) if p])
            if base in known:
                edges.add(base)
            for alias in node.names:
                candidate = f"{base}.{alias.name}" if base else alias.name
                if candidate in known:
                    edges.add(candidate)
    edges.discard(current)
    return edges


def _js_imports(rel: Path, text: str, root: Path) -> set[str]:
    out: set[str] = set()
    for match in re.finditer(r"""(?:from\s+|require\(\s*|import\s*\(\s*)['"]([^'"]+)['"]""", text):
        spec = match.group(1)
        if not spec.startswith("."):
            continue
        base = (rel.parent / spec).resolve()
        for suffix in ("", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", "/index.js", "/index.ts"):
            candidate = Path(str(base) + suffix)
            try:
                rel_c = candidate.relative_to(root.resolve())
            except ValueError:
                continue
            if candidate.is_file():
                out.add(str(rel_c))
                break
    out.discard(str(rel))
    return out


def import_cycles(root: Path) -> list[list[str]]:
    root = Path(root)
    graph: dict[str, set[str]] = {}
    py_files: dict[str, Path] = {}
    py_texts: dict[str, str] = {}
    for path, rel in iter_files(root, max_files=4000):
        if path.suffix.lower() in (".py", ".pyw"):
            mod = _module_name(rel)
            py_files[mod] = rel
            py_texts[mod] = read_text(path) or ""
    known = set(py_files)
    for mod, rel in py_files.items():
        graph[mod] = _py_imports(rel, py_texts[mod], known)
    for path, rel in iter_files(root, max_files=4000):
        if path.suffix.lower() in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
            key = str(rel)
            graph[key] = _js_imports(rel, read_text(path) or "", root)

    cycles: list[list[str]] = []
    seen_sets: set[frozenset[str]] = set()
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            if state.get(nxt, 0) == 1:
                idx = stack.index(nxt)
                cycle = stack[idx:]
                key = frozenset(cycle)
                if key not in seen_sets:
                    seen_sets.add(key)
                    cycles.append(cycle + [nxt])
            elif state.get(nxt, 0) == 0:
                visit(nxt)
        stack.pop()
        state[node] = 2

    sys.setrecursionlimit(max(1000, sys.getrecursionlimit()))
    for node in sorted(graph):
        if state.get(node, 0) == 0:
            visit(node)
        if len(cycles) >= 30:
            break
    return cycles


def unused_imports(root: Path, rel: str) -> list[str]:
    path = (Path(root) / rel).resolve()
    text = read_text(path)
    if text is None or path.suffix.lower() not in (".py", ".pyw"):
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return [f"{rel}: синтаксическая ошибка на строке {exc.lineno}: {exc.msg}"]
    imported: list[tuple[int, str, str]] = []  # (line, bound_name, original)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                imported.append((node.lineno, bound, alias.name))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                imported.append((node.lineno, bound, alias.name))
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            cur = node
            while isinstance(cur, ast.Attribute):
                cur = cur.value
            if isinstance(cur, ast.Name):
                used.add(cur.id)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # string annotations and __all__ entries
            for token in re.findall(r"[A-Za-z_]\w*", node.value):
                used.add(token)
    out: list[str] = []
    for lineno, bound, original in imported:
        if bound not in used:
            out.append(f"{rel}:{lineno}: не используется импорт {original}" + (f" (как {bound})" if bound != original else ""))
    return out


def duplicates(root: Path) -> str:
    root = Path(root)
    by_hash: dict[str, list[str]] = {}
    line_counts: dict[str, set[str]] = {}
    for path, rel in iter_files(root, max_files=20000):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size >= 64:
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            by_hash.setdefault(digest, []).append(str(rel))
        if size <= 400_000 and language_of(path) in ("python", "javascript", "typescript", "rust", "go", "java", "c", "cpp"):
            text = read_text(path)
            if text:
                for line in text.splitlines():
                    s = line.strip()
                    if len(s) >= 45 and not s.startswith(("#", "//", "/*", "*", "import ", "from ", "using ")):
                        line_counts.setdefault(s, set()).add(str(rel))
    lines: list[str] = []
    dup_files = [(rels) for rels in by_hash.values() if len(rels) > 1]
    if dup_files:
        lines.append("Файлы-дубликаты (одинаковое содержимое):")
        for rels in dup_files[:15]:
            lines.append("  " + " == ".join(rels))
    repeated = sorted(((s, files) for s, files in line_counts.items() if len(files) > 1), key=lambda item: -len(item[1]))
    if repeated:
        lines.append("Повторяющиеся строки кода (кандидаты на вынос в функцию):")
        for text, files in repeated[:12]:
            lines.append(f"  [{len(files)} файлов] {text[:90]}")
    return "\n".join(lines) if lines else "Дубликатов не найдено."


SECURITY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\beval\s*\(", "eval() — выполнение произвольного кода"),
    (r"\bexec\s*\(", "exec() — выполнение произвольного кода"),
    (r"os\.system\s*\(", "os.system() — риск инъекции команд"),
    (r"subprocess\.\w+\([^)]*shell\s*=\s*True", "subprocess shell=True — риск инъекции команд"),
    (r"pickle\.loads?\s*\(", "pickle — небезопасная десериализация"),
    (r"yaml\.load\s*\((?![^)]*Loader\s*=\s*yaml\.SafeLoader)", "yaml.load без SafeLoader"),
    (r"verify\s*=\s*False", "TLS-проверка отключена (verify=False)"),
    (r"(?i)(password|passwd|secret|api[_-]?key|token)\s*=\s*['\"][^'\"]{8,}['\"]", "похоже на секрет в коде"),
    (r"(?i)except\s*:\s*pass\b", "пустой except скрывает ошибки"),
    (r"\bassert\s+.*\b(password|token|secret)", "секрет в assert"),
    (r"(?i)md5\s*\(|hashlib\.md5\b", "слабый хеш MD5"),
    (r"document\.write\s*\(", "document.write() — риск XSS"),
    (r"innerHTML\s*=", "innerHTML — риск XSS"),
    (r"dangerouslySetInnerHTML", "dangerouslySetInnerHTML — риск XSS"),
    (r"\bchmod\s+0?777\b", "права 777 — небезопасно"),
)


def security_scan(root: Path, rel: str = "") -> list[str]:
    root = Path(root)
    hits: list[str] = []
    compiled = [(re.compile(p), name) for p, name in SECURITY_PATTERNS]
    if rel:
        targets = [(root / rel).resolve()]
    else:
        targets = [path for path, _ in iter_files(root, max_files=6000)]
    for path in targets:
        if not path.is_file():
            continue
        text = read_text(path)
        if text is None:
            continue
        try:
            shown = str(path.relative_to(root))
        except ValueError:
            shown = str(path)
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "//", "*")):
                continue
            for regex, name in compiled:
                if regex.search(line):
                    hits.append(f"{shown}:{lineno}: [{name}] {stripped[:120]}")
                    break
            if len(hits) >= 80:
                return hits
    return hits


def unused_files(root: Path) -> list[str]:
    """Heuristic: source files that no other file references."""
    root = Path(root)
    files: list[tuple[Path, str]] = []
    corpus_parts: list[str] = []
    for path, rel in iter_files(root, max_files=6000):
        files.append((path, str(rel)))
        text = read_text(path)
        if text:
            corpus_parts.append(text)
    corpus = "\n".join(corpus_parts)
    suspects: list[str] = []
    for path, rel in files:
        if language_of(path) not in ("python", "javascript", "typescript", "go", "rust", "java", "c", "cpp", "csharp", "kotlin"):
            continue
        if path.name in ENTRY_NAMES or path.name.startswith("test_") or path.name.endswith("_test.py") or ".test." in path.name or ".spec." in path.name:
            continue
        stem = path.stem
        if not stem or stem in ("__init__", "index", "mod", "main", "lib", "app"):
            continue
        count = len(re.findall(r"(?<![A-Za-z0-9_])" + re.escape(stem) + r"(?![A-Za-z0-9_])", corpus))
        # One hit is the file's own name in its own content or path list.
        if count <= 1:
            suspects.append(rel)
    return suspects


def format_file(root: Path, rel: str) -> str:
    path = (Path(root) / rel).resolve()
    if not path.is_file():
        return f"Файл не найден: {rel}"
    lang = language_of(path)
    commands: list[list[str]] = []
    if lang == "python":
        if shutil.which("ruff"):
            commands.append(["ruff", "format", str(path)])
        elif shutil.which("black"):
            commands.append(["black", "-q", str(path)])
        elif shutil.which(sys.executable or "python3"):
            commands.append([sys.executable or "python3", "-m", "ruff", "format", str(path)])
    elif lang in ("javascript", "typescript", "json", "css", "markdown", "html", "vue", "yaml"):
        if shutil.which("prettier"):
            commands.append(["prettier", "--write", str(path)])
        elif shutil.which("npx"):
            commands.append(["npx", "--no-install", "prettier", "--write", str(path)])
    elif lang == "go" and shutil.which("gofmt"):
        commands.append(["gofmt", "-w", str(path)])
    elif lang == "rust" and shutil.which("rustfmt"):
        commands.append(["rustfmt", str(path)])
    elif lang in ("c", "cpp") and shutil.which("clang-format"):
        commands.append(["clang-format", "-i", str(path)])
    for argv in commands:
        try:
            proc = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            return f"Ошибка форматирования: {exc}"
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return f"Файл отформатирован: {rel}" + (f"\n{out[:500]}" if out else "")
        return f"Форматтер не сработал для {rel}: {out[:400] or 'код ' + str(proc.returncode)}"
    return f"Форматтер для {lang} не установлен. Установи: ruff/black (Python), prettier (JS/TS), gofmt, rustfmt, clang-format."


def unified_diff(old: str, new: str, rel: str, *, limit: int = 40) -> str:
    diff = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="", n=2,
    ))
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
    shown = "\n".join(diff[:limit])
    if len(diff) > limit:
        shown += f"\n… (diff обрезан: всего строк {len(diff)})"
    return f"строк: +{added} −{removed}\n{shown}" if diff else "без изменений"
