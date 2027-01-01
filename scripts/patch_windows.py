"""Apply Windows compatibility fixes to an installed NanoCode copy (idempotent).

Usage: python patch_windows.py <lib_dir>
<lib_dir> contains nanocode/ (as installed by install.sh / install.ps1).
Every change is a guarded no-op on Linux/macOS. Edits are stored compressed.
"""
import base64
import gzip
import json
import sys
from pathlib import Path

_BLOB = """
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
"""


def load_edits() -> dict:
    data = base64.b64decode("".join(_BLOB.split()))
    return json.loads(gzip.decompress(data).decode("utf-8"))


def main() -> int:
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    applied = 0
    missing = 0
    for rel, edits in load_edits().items():
        path = base / rel
        if not path.is_file():
            print("patch_windows: net faila " + rel + ", propusk")
            missing += 1
            continue
        text = path.read_text(encoding="utf-8")
        changed = False
        for old, new in edits:
            if new in text:
                continue
            if old in text:
                text = text.replace(old, new, 1)
                changed = True
                applied += 1
            else:
                print("patch_windows: fragment ne naiden v " + rel)
                missing += 1
        if changed:
            path.write_text(text, encoding="utf-8")
    print("patch_windows: primeneno %d, ne naideno %d" % (applied, missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
