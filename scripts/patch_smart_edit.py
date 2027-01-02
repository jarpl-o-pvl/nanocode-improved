#!/usr/bin/env python3
"""Apply scripts/tui_smart_edit.patch to nanocode/tui.py if not already applied."""
import os
import re
import sys
import base64
import gzip


def _read_patch(patch_path: str) -> str:
    import glob
    folder = os.path.dirname(os.path.abspath(patch_path))
    parts = sorted(glob.glob(os.path.join(folder, "tui_smart_edit.part*")))
    if parts:
        raw = "".join(open(part, "r", encoding="utf-8").read() for part in parts)
    else:
        with open(patch_path, "r", encoding="utf-8") as f:
            raw = f.read()
    compact = "".join(raw.split())
    if compact.startswith("NANOCODE-PATCH-XZ-B64"):
        import lzma
        payload = compact[len("NANOCODE-PATCH-XZ-B64"):]
        return lzma.decompress(base64.b64decode(payload)).decode("utf-8")
    if compact.startswith("NANOCODE-PATCH-GZ-B64"):
        compact = compact[len("NANOCODE-PATCH-GZ-B64"):]
    if compact.startswith("H4sI"):
        try:
            return gzip.decompress(base64.b64decode(compact)).decode("utf-8")
        except Exception:
            pass
    if "@@" not in raw:
        try:
            decoded = base64.b64decode(compact).decode("utf-8", "replace")
            if "@@" in decoded:
                return decoded
        except Exception:
            pass
    return raw


def _parse_hunks(patch_text: str):
    lines = patch_text.splitlines(keepends=True)
    hunks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            old_start = int(m.group(1)) if m else 1
            i += 1
            old: list[str] = []
            new: list[str] = []
            while i < len(lines) and not lines[i].startswith("@@"):
                l = lines[i]
                if l.startswith("\\"):
                    i += 1
                    continue
                if l.startswith("--- ") or l.startswith("+++ "):
                    break
                if l.startswith("-") and not l.startswith("---"):
                    old.append(l[1:])
                elif l.startswith("+") and not l.startswith("+++"):
                    new.append(l[1:])
                elif l.startswith(" "):
                    old.append(l[1:])
                    new.append(l[1:])
                elif l in ("\n", "\r\n", ""):
                    old.append("\n")
                    new.append("\n")
                else:
                    break
                i += 1
            hunks.append((old_start, old, new))
            continue
        i += 1
    return hunks


def apply_patch(patch_text: str, target_path: str) -> int:
    with open(target_path, "r", encoding="utf-8") as f:
        result = f.read().splitlines(keepends=True)
    if result and not result[-1].endswith("\n"):
        result[-1] += "\n"
    hunks = _parse_hunks(patch_text)
    delta = 0
    applied = 0
    for old_start, old, new in hunks:
        if not old:
            pos = max(0, min(len(result), old_start - 1 + delta))
            result[pos:pos] = new
            delta += len(new)
            applied += 1
            continue
        want = max(0, min(len(result) - len(old), old_start - 1 + delta))
        found = -1
        for dist in range(0, max(len(result), 1) + 1):
            for pos in (want - dist, want + dist) if dist else (want,):
                if 0 <= pos <= len(result) - len(old) and result[pos:pos + len(old)] == old:
                    found = pos
                    break
            if found != -1:
                break
        if found == -1:
            norm_old = [x.rstrip("\n") for x in old]
            for pos in range(0, len(result) - len(old) + 1):
                if [x.rstrip("\n") for x in result[pos:pos + len(old)]] == norm_old:
                    found = pos
                    break
        if found == -1:
            print("Hunk not found, skipping", file=sys.stderr)
            continue
        result[found:found + len(old)] = new
        delta += len(new) - len(old)
        applied += 1
    with open(target_path, "w", encoding="utf-8") as f:
        f.writelines(result)
    print(f"Patch applied ({applied}/{len(hunks)} hunks)")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        patch_path = os.path.join(base, "scripts", "tui_smart_edit.patch")
        target_path = os.path.join(base, "nanocode", "tui.py")
    elif len(sys.argv) == 2:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        patch_path = os.path.join(base, "scripts", "tui_smart_edit.patch")
        target_path = sys.argv[1]
    else:
        patch_path = sys.argv[1]
        target_path = sys.argv[2]
    if not os.path.exists(patch_path):
        print("Patch file missing, skipping", file=sys.stderr)
        return 0
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        print("Target file missing", file=sys.stderr)
        return 1
    bad = "panel_y = h - (visible + 3) - log_h"
    if bad in content:
        content = content.replace(bad, "panel_y = h - (visible + 3)")
        with open(target_path, "w", encoding="utf-8") as f:
            f.write(content)
    if "def _toggle_smart_edit" in content:
        print("Already applied")
        return 0
    patch_text = _read_patch(patch_path)
    return apply_patch(patch_text, target_path)


def _hook_patch_windows() -> bool:
    """Make the installer run patch_v2.py and patch_v3.py right after patch_windows.py."""
    folder = os.path.dirname(os.path.abspath(__file__))
    target = os.path.join(folder, "patch_windows.py")
    if not os.path.isfile(target):
        return False
    try:
        with open(target, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    if "_run_v2_after" in text:
        return True
    old = 'if __name__ == "__main__":\n    raise SystemExit(main())\n'
    new = (
        'def _run_v2_after() -> int:\n'
        '    code = main()\n'
        '    try:\n'
        '        import os, subprocess\n'
        '        folder = os.path.dirname(os.path.abspath(__file__))\n'
        '        base = sys.argv[1] if len(sys.argv) > 1 else "."\n'
        '        for script in ("patch_v2.py", "patch_v3.py"):\n'
        '            path = os.path.join(folder, script)\n'
        '            if os.path.isfile(path):\n'
        '                subprocess.call([sys.executable, path, base])\n'
        '    except Exception as exc:\n'
        '        print("patch_v2 warning:", exc)\n'
        '    return code\n'
        '\n\nif __name__ == "__main__":\n    raise SystemExit(_run_v2_after())\n'
    )
    if old not in text:
        return False
    try:
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(text.replace(old, new, 1))
    except OSError:
        return False
    return True


if __name__ == "__main__":
    code = main()
    try:
        _hook_patch_windows()
    except Exception as exc:  # noqa: BLE001
        print("patch_v2 warning:", exc)
    raise SystemExit(code)
