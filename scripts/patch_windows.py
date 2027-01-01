"""Apply Windows + office (Microsoft 365) fixes to an installed NanoCode copy (idempotent).

Usage: python patch_windows.py <lib_dir>
<lib_dir> contains nanocode/ (as installed by install.sh / install.ps1).
Edits are guarded no-ops on other systems; stored compressed.
"""
import base64
import gzip
import json
import lzma
import sys
from pathlib import Path

_BLOB = """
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
"""


def load_edits() -> dict:
    data = base64.b64decode("".join(_BLOB.split()))
    return json.loads(gzip.decompress(data).decode("utf-8"))


def install_office_modules(base: Path) -> int:
    """Write the office module set (stored compressed in office_data*.txt) into base/nanocode."""
    here = Path(__file__).resolve().parent
    parts = sorted(here.glob("office_data*.txt"))
    if not parts:
        return 0
    try:
        joined = "".join("".join(part.read_text(encoding="utf-8").split()) for part in parts)
        raw_bytes = base64.b64decode(joined)
        try:
            unpacked = lzma.decompress(raw_bytes)
        except lzma.LZMAError:
            unpacked = gzip.decompress(raw_bytes)
        modules = json.loads(unpacked.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        print("patch_windows: office data error: %s" % exc)
        return 0
    written = 0
    for rel, text in modules.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            written += 1
    return written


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
    office_written = install_office_modules(base)
    print("patch_windows: office moduley %d" % office_written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
