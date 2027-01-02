"""Apply the NanoCode v4 updates (skill store) to an installed copy.

Usage: python patch_v3.py <lib_dir>

Edits and new modules are stored compressed in scripts/v3_data*.txt (chunks
are joined in natural order: v3_data1, v3_data2, v3_data3, ...). The patcher
is idempotent: an edit is skipped when its new text is already present, and
new files are written only when they are missing or different. It runs after
patch_v2.py, so the old fragments match the v3 state of the files.
"""
import base64
import gzip
import json
import lzma
import re
import sys
from pathlib import Path


def _sort_key(path: Path):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name)]


def load_edits() -> dict:
    here = Path(__file__).resolve().parent
    parts = sorted(here.glob("v3_data*.txt"), key=_sort_key)
    joined = "".join(
        "".join(part.read_text(encoding="utf-8").split()) for part in parts
    )
    data = base64.b64decode(joined)
    try:
        raw = lzma.decompress(data)
    except lzma.LZMAError:
        raw = gzip.decompress(data)
    return json.loads(raw.decode("utf-8"))


def install_new_files(base: Path, files: dict) -> tuple[int, int]:
    created = 0
    updated = 0
    for rel, content in (files or {}).items():
        if not isinstance(content, str):
            continue
        path = base / rel
        try:
            if path.is_file() and path.read_text(encoding="utf-8") == content:
                continue
            existed = path.is_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if existed:
                updated += 1
            else:
                created += 1
        except OSError as exc:
            print("patch_v3: ne udalos zapisat " + rel + ": " + str(exc))
    return created, updated


def main() -> int:
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    payload = load_edits()
    created, updated = install_new_files(base, payload.pop("@files", {}) or {})
    applied = 0
    missing = 0
    for rel, edits in payload.items():
        if not isinstance(edits, list):
            continue
        path = base / rel
        if not path.is_file():
            print("patch_v3: net faila " + rel + ", propusk")
            missing += 1
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            missing += 1
            continue
        changed = False
        for item in edits:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            old, new = item
            if not new:
                if old in text:
                    text = text.replace(old, "", 1)
                    changed = True
                    applied += 1
                continue
            if new in text:
                continue
            if old in text:
                text = text.replace(old, new, 1)
                changed = True
                applied += 1
            else:
                print("patch_v3: fragment ne naiden v " + rel)
                missing += 1
        if changed:
            try:
                path.write_text(text, encoding="utf-8")
            except OSError as exc:
                print("patch_v3: ne udalos zapisat " + rel + ": " + str(exc))
    print(
        "patch_v3: primeneno %d, ne naideno %d, novyh moduley %d, obnovleno moduley %d"
        % (applied, missing, created, updated)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
