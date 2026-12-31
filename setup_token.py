#!/usr/bin/env python3
"""Configure a bot token locally without echoing or committing it."""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

ROOT = Path(__file__).resolve().parent
TOKEN = re.compile(r"^[0-9]+:[A-Za-z0-9_-]+$")
DEFAULTS = "OWNER_ID=70355588\nOWNER_USERNAME=osine1\nOWNER_USERNAMES=support_fox\nGLOBAL_OWNER_USERNAME=support_fox\nSUPPORT_USERNAME=Aifox_bot\n"


def token_in_text(text):
    for line in text.splitlines():
        if not line.lstrip().startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() == "BOT_TOKEN":
                value = value.strip().strip("\"'")
                return value
    return ""


def ensure_token(directory=ROOT, prompt=None):
    directory = Path(directory)
    path = directory / ".env"
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else DEFAULTS
    except OSError:
        print("خواندن فایل تنظیمات ممکن نیست.", file=sys.stderr)
        return 1
    if token_in_text(text) or os.environ.get("BOT_TOKEN", "").strip():
        return 0
    if prompt is None:
        if not sys.stdin.isatty():
            print("برای وارد کردن توکن، دستور را در ترمینال Termux اجرا کنید.", file=sys.stderr)
            return 1
        prompt = getpass.getpass
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = prompt("توکن ربات سروش‌پلاس را وارد کنید (نمایش داده نمی‌شود): ").strip()
    except getpass.GetPassWarning:
        print("ورود امن و بدون نمایش توکن در این ترمینال ممکن نیست.", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nتنظیم توکن لغو شد.", file=sys.stderr)
        return 1
    if not TOKEN.fullmatch(token):
        print("قالب توکن معتبر نیست؛ دوباره دستور را اجرا کنید.", file=sys.stderr)
        return 1
    lines = text.splitlines()
    # Replace all token entries so bot.load_env cannot select an older value.
    lines = [line for line in lines if not (
        not line.lstrip().startswith("#") and "=" in line and line.split("=", 1)[0].strip() == "BOT_TOKEN"
    )]
    content = "BOT_TOKEN=" + token + "\n" + "\n".join(lines).strip() + "\n"
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".env-", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(content)
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    except OSError:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        print("ذخیره تنظیمات ممکن نیست؛ مجوز پوشه را بررسی کنید.", file=sys.stderr)
        return 1
    print("توکن در فایل خصوصی تنظیمات ذخیره شد.")
    return 0


if __name__ == "__main__":
    sys.exit(ensure_token())
