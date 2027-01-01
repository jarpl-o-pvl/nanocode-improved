#!/bin/sh
# NanoCode installer for Linux and Termux (Android).
set -eu
REPO="${NANOCODE_REPO:-jarpl-o-pvl/nanocode-improved}"
VERSION="${NANOCODE_VERSION:-1.0.1 Beta}"
TERMUX_PREFIX_DIR=""
if [ -n "${TERMUX_VERSION:-}" ] || [ -d /data/data/com.termux ]; then
  TERMUX_PREFIX_DIR="${PREFIX:-/data/data/com.termux/files/usr}"
fi
PREFIX="${NANOCODE_PREFIX:-${TERMUX_PREFIX_DIR:-$HOME/.local}}"
LIB_DIR="$PREFIX/lib/nanocode"
BIN_DIR="$PREFIX/bin"
# Source archives in order: repo main branch, release archive.
URLS="${NANOCODE_TARBALL_URL:-https://github.com/$REPO/archive/refs/heads/main.tar.gz https://github.com/$REPO/releases/download/v1.0.1/nanocode-1.0.1.tar.gz}"
say() { printf '%s\n' "$*"; }
die() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
PY=""
for cand in python3 python python3.13 python3.12 python3.11 python3.10; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PY="$(command -v "$cand")"
      break
    fi
  fi
done
if [ -z "$PY" ]; then
  die "нужен Python 3.10 или новее."
fi
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT HUP INT TERM

fetch() {
  # fetch <url> <file>: try curl, then wget, then Python.
  rm -f "$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 2 -o "$2" "$1" 2>/dev/null && [ -s "$2" ] && return 0
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$1" 2>/dev/null && [ -s "$2" ] && return 0
  fi
  "$PY" - "$1" "$2" 2>/dev/null <<'PYEOF' && [ -s "$2" ] && return 0
import sys, urllib.request
url, dest = sys.argv[1], sys.argv[2]
req = urllib.request.Request(url, headers={"User-Agent": "NanoCode-installer"})
with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
    out.write(resp.read())
PYEOF
  return 1
}

SRC=""
N=0
for URL in $URLS; do
  N=$((N + 1))
  ARCHIVE="$TMP/nanocode-$N.tar.gz"
  say "Скачиваю исходники: $URL"
  fetch "$URL" "$ARCHIVE" || continue
  DEST="$TMP/src-$N"
  mkdir -p "$DEST"
  if command -v tar >/dev/null 2>&1; then
    tar -xzf "$ARCHIVE" -C "$DEST" 2>/dev/null || continue
  else
    "$PY" - "$ARCHIVE" "$DEST" <<'PYEOF' || continue
import sys, tarfile
with tarfile.open(sys.argv[1], "r:gz") as tar:
    tar.extractall(sys.argv[2])
PYEOF
  fi
  CAND="$DEST"
  if [ ! -d "$CAND/nanocode" ]; then
    CAND="$(find "$DEST" -maxdepth 1 -mindepth 1 -type d | head -n 1)"
  fi
  if [ -n "$CAND" ] && [ -d "$CAND/nanocode" ]; then
    SRC="$CAND"
    break
  fi
done
[ -n "$SRC" ] || die "не удалось скачать исходники NanoCode (проверьте сеть и ссылку $REPO)"

say "Устанавливаю в $LIB_DIR …"
rm -rf "$LIB_DIR"
mkdir -p "$LIB_DIR" "$BIN_DIR"
cp -R "$SRC/nanocode" "$LIB_DIR/nanocode"
[ -f "$SRC/scripts/patch_tui_install.py" ] && "$PY" "$SRC/scripts/patch_tui_install.py" "$LIB_DIR/nanocode/tui.py" || true
[ -f "$SRC/scripts/patch_reasoning_toggle.py" ] && "$PY" "$SRC/scripts/patch_reasoning_toggle.py" "$LIB_DIR/nanocode/tui.py" || true
[ -f "$SRC/scripts/patch_smart_edit.py" ] && "$PY" "$SRC/scripts/patch_smart_edit.py" "$LIB_DIR/nanocode/tui.py" || true
[ -f "$SRC/scripts/patch_windows.py" ] && "$PY" "$SRC/scripts/patch_windows.py" "$LIB_DIR" || true
find "$LIB_DIR" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
cat > "$LIB_DIR/nanocode-entry.py" <<'PYEOF'
#!/usr/bin/env python3
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from nanocode.cli import main
if __name__ == "__main__":
    raise SystemExit(main())
PYEOF
cat > "$BIN_DIR/nanocode" <<EOF
#!/bin/sh
exec "$PY" "$LIB_DIR/nanocode-entry.py" "\$@"
EOF
chmod 755 "$BIN_DIR/nanocode"
"$BIN_DIR/nanocode" --version >/dev/null 2>&1 || die "nanocode установлен, но не запускается"
# Add BIN_DIR to PATH once, so plain `nanocode` works after install.
add_path() {
  rc="$1"
  [ -d "$(dirname "$rc")" ] || return 0
  [ -f "$rc" ] || : > "$rc" 2>/dev/null || return 0
  grep -qF "$BIN_DIR" "$rc" 2>/dev/null && return 0
  printf '\n# NanoCode\ncase ":$PATH:" in *":%s:"*) ;; *) export PATH="%s:$PATH" ;; esac\n' "$BIN_DIR" "$BIN_DIR" >> "$rc"
}
add_path "$HOME/.bashrc"
add_path "$HOME/.zshrc"
add_path "$HOME/.profile"
add_path "$HOME/.bash_profile"
if [ -d "${TERMUX_PREFIX_DIR:-/nonexistent}/etc" ]; then
  add_path "$PREFIX/etc/bash.bashrc"
fi
say "Готово: NanoCode установлен в $PREFIX"
export PATH="$BIN_DIR:$PATH"
say "Запустите: nanocode"
say "Если команда не найдена — откройте новый терминал или выполните: export PATH=\"$BIN_DIR:\$PATH\""
say "Повторно скачивать ничего не нужно: nanocode уже установлен."
