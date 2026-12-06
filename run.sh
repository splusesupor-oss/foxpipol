#!/data/data/com.termux/files/usr/bin/bash
set -eu
cd "$(dirname "$0")"
if ! command -v python >/dev/null 2>&1; then
  echo 'ابتدا Python را در Termux نصب کنید: pkg install python' >&2
  exit 1
fi
python setup_token.py
exec python bot.py
