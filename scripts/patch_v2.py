"""Apply the NanoCode v2 update (modes, Faster limits, Thinking UI) to an installed copy.

Usage: python patch_v2.py <lib_dir>
Edits are stored compressed in scripts/v2_data*.txt and applied idempotently.
"""
import base64
import gzip
import json
import lzma
import sys
from pathlib import Path


def load_edits() -> dict:
    here = Path(__file__).resolve().parent
    joined = "".join(
        "".join(part.read_text(encoding="utf-8").split())
        for part in sorted(here.glob("v2_data*.txt"))
    )
    data = base64.b64decode(joined)
    try:
        raw = lzma.decompress(data)
    except lzma.LZMAError:
        raw = gzip.decompress(data)
    return json.loads(raw.decode("utf-8"))


def main() -> int:
    base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    applied = 0
    missing = 0
    for rel, edits in load_edits().items():
        path = base / rel
        if not path.is_file():
            print("patch_v2: net faila " + rel + ", propusk")
            missing += 1
            continue
        text = path.read_text(encoding="utf-8")
        changed = False
        for old, new in edits:
            if not new:
                # Pure deletion: apply while the old text is still there.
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
                print("patch_v2: fragment ne naiden v " + rel)
                missing += 1
        if changed:
            path.write_text(text, encoding="utf-8")
    print("patch_v2: primeneno %d, ne naideno %d" % (applied, missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
