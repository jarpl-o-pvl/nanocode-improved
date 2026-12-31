#!/usr/bin/env python3
"""Apply scripts/tui_smart_edit.patch to nanocode/tui.py if not already applied."""
import os
import sys


def apply_patch(patch_text, target_path):
    with open(target_path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines(keepends=True)
    # Ensure trailing newline handling
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"

    patch_lines = patch_text.splitlines(keepends=True)
    # Parse hunks
    i = 0
    # skip header until first hunk
    hunks = []
    while i < len(patch_lines):
        if patch_lines[i].startswith("@@"):
            # parse header
            header = patch_lines[i]
            i += 1
            old_block = []
            new_block = []
            while i < len(patch_lines) and not patch_lines[i].startswith("@@") and not patch_lines[i].startswith("---") and not patch_lines[i].startswith("+++"):
                line = patch_lines[i]
                if line.startswith("-"):
                    old_block.append(line[1:])
                    new_block.append(None)  # placeholder
                elif line.startswith("+"):
                    # added line: append to new_block only
                    new_block.append(line[1:])
                else:
                    # context line (starts with space or empty)
                    ctx = line[1:] if line.startswith(" ") else line
                    if not line.endswith("\n") and ctx == line:
                        ctx = line
                    old_block.append(ctx)
                    new_block.append(ctx)
                i += 1
            # Rebuild new_block properly: combine context/removed/added in order
            # We stored None for removed lines; rebuild from scratch by re-parsing? Simpler: re-parse hunk lines.
            hunks.append((old_block, new_block))
        else:
            i += 1

    # The above mixed approach is fragile; redo cleanly.
    hunks = []
    i = 0
    while i < len(patch_lines):
        if patch_lines[i].startswith("@@"):
            i += 1
            old_block = []
            new_block = []
            while i < len(patch_lines) and not patch_lines[i].startswith("@@") and not patch_lines[i].startswith("---") and not patch_lines[i].startswith("+++"):
                line = patch_lines[i]
                if line.startswith("-"):
                    old_block.append(line[1:])
                elif line.startswith("+"):
                    new_block.append(line[1:])
                else:
                    ctx = line[1:] if line.startswith(" ") else line
                    # ensure newline
                    if not ctx.endswith("\n") and i < len(patch_lines) - 1:
                        ctx += "\n"
                    old_block.append(ctx)
                    new_block.append(ctx)
                # For removed lines, new_block should not include them; handle by tracking separately.
                i += 1
            # The simple interleaving above is wrong for removed/added counts. Rebuild using a state machine.
            hunks.append(None)  # placeholder, will recompute below
        else:
            i += 1

    # Clean re-parse: iterate hunks again properly.
    hunks = []
    i = 0
    # find hunk starts
    hunk_starts = [idx for idx, l in enumerate(patch_lines) if l.startswith("@@")]
    for hs in hunk_starts:
        i = hs + 1
        old_block = []
        new_block = []
        while i < len(patch_lines) and not patch_lines[i].startswith("@@") and not patch_lines[i].startswith("---") and not patch_lines[i].startswith("+++"):
            line = patch_lines[i]
            if line.startswith("-"):
                old_block.append(line[1:])
            elif line.startswith("+"):
                new_block.append(line[1:])
            else:
                ctx = line[1:] if (line.startswith(" ") or line == "\n") else line
                if not ctx.endswith("\n"):
                    ctx = ctx + "\n"
                old_block.append(ctx)
                new_block.append(ctx)
            i += 1
        # The above still interleaves incorrectly. Need pair context lines.
        # Rebuild correctly: walk hunk lines, for context add to both, for - add to old only, for + add to new only.
        i = hs + 1
        old_block = []
        new_block = []
        while i < len(patch_lines) and not patch_lines[i].startswith("@@") and not patch_lines[i].startswith("---") and not patch_lines[i].startswith("+++"):
            line = patch_lines[i]
            if line.startswith("-"):
                old_block.append(line[1:])
            elif line.startswith("+"):
                new_block.append(line[1:])
            else:
                ctx = line[1:] if line.startswith(" ") else line
                if ctx == "" :
                    ctx = "\n"
                if not ctx.endswith("\n"):
                    ctx = ctx + "\n"
                old_block.append(ctx)
                new_block.append(ctx)
            i += 1
        hunks.append((old_block, new_block))

    # Apply hunks sequentially with search.
    result = list(lines)
    for old_block, new_block in hunks:
        # Find old_block in result
        # Build list of strings for matching (strip trailing newline for compare? keep)
        # Search from start
        found = -1
        # Try exact match
        for start in range(len(result) - len(old_block) + 1):
            if result[start:start + len(old_block)] == old_block:
                found = start
                break
        if found == -1:
            # Try with rstrip
            for start in range(len(result) - len(old_block) + 1):
                if [r.rstrip("\n") for r in result[start:start + len(old_block)]] == [o.rstrip("\n") for o in old_block]:
                    found = start
                    break
        if found == -1:
            print("Hunk not found, skipping", file=sys.stderr)
            continue
        # Replace
        result[found:found + len(old_block)] = new_block

    with open(target_path, "w", encoding="utf-8") as f:
        f.writelines(result)
    print("Patch applied")


def main():
    if len(sys.argv) < 3:
        # default paths relative to repo root
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        patch_path = os.path.join(base, "scripts", "tui_smart_edit.patch")
        target_path = os.path.join(base, "nanocode", "tui.py")
    else:
        patch_path = sys.argv[1]
        target_path = sys.argv[2]
    # If called as install.sh does: patch_script tui.py (single arg), find patch relative to script
    if len(sys.argv) == 2:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        patch_path = os.path.join(base, "scripts", "tui_smart_edit.patch")
        target_path = sys.argv[1]

    if not os.path.exists(patch_path):
        print("Patch file missing, skipping", file=sys.stderr)
        return 0
    # Idempotency: if marker present, skip
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            content = f.read()
    except FileNotFoundError:
        print("Target file missing", file=sys.stderr)
        return 1
    # Fix cursor position for wrapped input (idempotent).
    if "panel_y = h - (visible + 3) - log_h" in content:
        content = content.replace("panel_y = h - (visible + 3) - log_h", "panel_y = h - (visible + 3)")
        with open(target_path, "w", encoding="utf-8") as f:
            f.write(content)
    if "def _toggle_smart_edit" in content:
        print("Already applied")
        return 0
    with open(patch_path, "r", encoding="utf-8") as f:
        raw_patch = f.read()
    # Support base64-encoded patch files (as stored by some publish paths).
    if "--- a/" not in raw_patch and "--- a" not in raw_patch:
        try:
            import base64
            raw_patch = base64.b64decode(raw_patch).decode("utf-8")
        except Exception:
            pass
    patch_text = raw_patch
    apply_patch(patch_text, target_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
