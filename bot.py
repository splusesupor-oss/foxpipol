#!/usr/bin/env python3
"""Soroush Plus Bot API shop shell, with locally managed discount codes."""
from __future__ import annotations

import fcntl
import html
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import sqlite3
import sys
import time
import urllib.error
import urllib.request

from shop import Shop, ShopError
from admin_tools import AdminTools

ROOT = Path(__file__).resolve().parent
API_BASE = "https://api.splus.ir/bot"
MAIN = [["خرید ربات", "کد تخفیف"], ["پشتیبانی", "ارتباط با سازنده"], ["پیگیری سفارش"]]
ADMIN = [["ساخت کد تخفیف", "لیست کدهای تخفیف"], ["اطلاع رسانی", "دیدن اعضا"], ["غیرفعال‌سازی کد", "منوی اصلی"]]
CANCEL = "انصراف"
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
CODE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
RULES_VERSION = "v1"
RULES_IMAGE = ROOT / "assets" / "purchase_rules.jpg"
PURCHASE_RULES = (
    "بستن دسترسی برای ربات\n"
    "هر دسترسی مخصوصا ارسال پیام یا ریم کردن عضو ها باعث هیچ شدن اشتراک و خاموش شدن ربات خواهد شد\n\n"
    "فعال بودن یا ادمین بود هر رباتی قبل از فعال سازی روباه در گروه باعث هیچ شدن اشتراک و خاموشی ربات میشود خواهشاً قبل از فعال سازی هر رباتی در گروه هست اخراج کنید\n\n"
    "ارسال هرگونه محتوای ضد قوانین ربات سروش پلاس و سیاسی جمهوری اسلامی ایران باعث اخطار اولیه خاموشی ربات یا گزارش شما به پشتیبانی میشود"
)
RULES_KEYBOARD = {"inline_keyboard": [[
    {"text": "تأیید قوانین", "callback_data": "rules:accept:v1"},
    {"text": "لغو", "callback_data": "rules:cancel:v1"},
]]}


def load_env(path=ROOT / ".env"):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] == value[-1:] and value[:1] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def keypad(rows):
    return {"keyboard": [[{"text": item} for item in row] for row in rows],
            "resize_keyboard": True, "one_time_keyboard": False}


def styled(text):
    """Documented HTML formatting; escape all content before adding tags."""
    return "<b>" + html.escape(str(text), quote=False) + "</b>"


def styled_markdown(text):
    """Alternative documented MarkdownV2: bold each non-empty line."""
    special = re.compile(r"([_\*\[\]()~`>#+=|{}.!\\-])")
    lines = str(text).split("\n")
    return "\n".join("*" + special.sub(r"\\\1", line) + "*" if line else "" for line in lines)


class ApiError(Exception):
    def __init__(self, message, *, retry_after=5, code=None, category=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.code = code
        self.category = category


def classify_error(description):
    """Translate common server errors into fixed safe messages, not raw text."""
    desc = description.lower() if isinstance(description, str) else ""
    if "message is not modified" in desc or "message not modified" in desc:
        return "not_modified"
    if any(x in desc for x in ("can't parse entities", "cannot parse entities", "can't parse entity", "unsupported start tag", "unsupported tag", "unsupported parse_mode", "unsupported parse mode", "invalid parse_mode", "invalid parse mode")):
        return "format"
    if any(x in desc for x in ("reply_markup", "reply markup", "keyboard", "keypad")):
        return "keyboard"
    if any(x in desc for x in ("chat not found", "chat_id is invalid", "invalid chat id", "user not found")):
        return "chat"
    if any(x in desc for x in ("bot was blocked", "bot is blocked", "user is deactivated")):
        return "blocked"
    if any(x in desc for x in ("message is too long", "text is too long", "message_too_long")):
        return "length"
    return None


def format_error_detail(description):
    """Extract only fixed parser categories; never log arbitrary API content."""
    desc = description.lower() if isinstance(description, str) else ""
    tag = re.search(r"unsupported (?:start )?tag\s+['\"]([^'\"]+)['\"]", desc)
    if tag:
        value = tag.group(1)
        if value in {"blockquote", "b", "strong"}:
            return f"برچسب {value} پشتیبانی نشد"
        return "یک برچسب قالب پشتیبانی نشد"
    if "reserved" in desc and "character" in desc:
        return "کاراکتر ویژه از سوی تجزیه‌گر رد شد"
    if "end of the entity" in desc or "end tag" in desc or "unclosed" in desc:
        return "محدوده قالب بسته نشده تشخیص داده شد"
    if "parse_mode" in desc or "parse mode" in desc:
        return "حالت تجزیه قالب پشتیبانی نشد"
    if "parse entities" in desc or "parse entity" in desc:
        return "تجزیه قالب ناموفق بود"
    return "جزئیات قالب مشخص نیست"


def api_failure(method, code=None, *, retry_after=5, description=None):
    """Build diagnostics without printing the token-bearing URL or server text."""
    hints = {
        400: "درخواست یا قالب پیام پذیرفته نشد",
        401: "توکن نامعتبر یا باطل است",
        403: "دسترسی این درخواست مجاز نیست",
        404: "مسیر API پیدا نشد یا توکن معتبر نیست",
        409: "تداخل دریافت پیام؛ اجرای هم‌زمان ربات یا وب‌هوک را بررسی کنید",
        429: "محدودیت تعداد درخواست؛ کمی صبر کنید",
    }
    category = classify_error(description)
    specific = {
        "format": "سرور قالب متن را نپذیرفت",
        "keyboard": "سرور کیبورد را نپذیرفت",
        "chat": "چت مقصد پیدا نشد یا شناسه آن نامعتبر است",
        "blocked": "کاربر ربات را مسدود کرده یا حساب غیرفعال است",
        "length": "متن پیام طولانی‌تر از حد مجاز است",
        "not_modified": "پیام از قبل به‌روزرسانی شده است",
    }
    if code == 400 and category:
        text = specific[category]
        if category == "format":
            text += " (" + format_error_detail(description) + ")"
    elif code in hints:
        text = hints[code]
    elif isinstance(code, int) and 500 <= code <= 599:
        text = "خطای موقت سرور سروش‌پلاس"
    else:
        text = "درخواست API ناموفق بود"
    status = f"؛ کد {code}" if isinstance(code, int) and not isinstance(code, bool) else ""
    try:
        delay = max(1, min(int(retry_after), 300))
    except (TypeError, ValueError, OverflowError):
        delay = 5
    return ApiError(f"خطا در {method}: {text}{status}.", retry_after=delay,
                    code=code, category=category)


def network_failure(method, error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLError):
        message = "خطای اتصال امن (SSL)؛ گواهی‌های Termux و ساعت گوشی را بررسی کنید"
    elif isinstance(reason, socket.gaierror):
        message = "آدرس سرور پیدا نشد؛ اینترنت یا DNS را بررسی کنید"
    elif isinstance(reason, (TimeoutError, socket.timeout)):
        message = "اتصال به سرور زمان‌بر شد؛ اینترنت و دسترسی به سروش‌پلاس را بررسی کنید"
    elif isinstance(reason, ConnectionRefusedError):
        message = "اتصال به سرور رد شد؛ شبکه یا دسترسی به سروش‌پلاس را بررسی کنید"
    else:
        message = "اتصال شبکه برقرار نشد؛ اینترنت یا دسترسی به سروش‌پلاس را بررسی کنید"
    return ApiError(f"خطا در {method}: {message}.")


def multipart_photo(fields, photo):
    """Construct the documented multipart/form-data payload for sendPhoto."""
    boundary = "foxora-" + secrets.token_hex(16)
    chunks = []
    for name, value in fields.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            value = str(value)
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n").encode("ascii"))
        chunks.append(value.encode("utf-8") + b"\r\n")
    chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"rules.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode("ascii"))
    chunks.append(photo + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class Api:
    def __init__(self, token):
        self._base = API_BASE + token + "/"

    def call(self, method, payload=None, *, timeout=40, photo_file=None):
        if photo_file is not None:
            try:
                photo = Path(photo_file).read_bytes()
            except OSError:
                raise ApiError("تصویر قوانین در پوشه ربات پیدا نشد یا خوانده نشد.") from None
            body, content_type = multipart_photo(payload or {}, photo)
        else:
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        request = urllib.request.Request(self._base + method, data=body,
                                         headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.load(response)
        except urllib.error.HTTPError as error:
            # Inspect a bounded JSON body but never print raw server content.
            retry_after = error.headers.get("Retry-After", 5) if error.headers else 5
            description = None
            try:
                details = json.loads(error.read(65536))
                if isinstance(details, dict):
                    description = details.get("description")
                    params = details.get("parameters")
                    if isinstance(params, dict):
                        retry_after = params.get("retry_after", retry_after)
            except (OSError, ValueError, TypeError):
                pass
            raise api_failure(method, error.code, retry_after=retry_after, description=description) from None
        except (urllib.error.URLError, OSError) as error:
            raise network_failure(method, error) from None
        except (ValueError, UnicodeError):
            raise ApiError(f"خطا در {method}: پاسخ سرور JSON معتبر نیست.") from None
        if not isinstance(data, dict):
            raise ApiError(f"خطا در {method}: پاسخ سرور نامعتبر است.")
        if data.get("ok") is not True:
            params = data.get("parameters")
            retry_after = params.get("retry_after", 5) if isinstance(params, dict) else 5
            code = data.get("error_code")
            raise api_failure(method, code if type(code) is int else None,
                              retry_after=retry_after, description=data.get("description"))
        return data.get("result")

    def send(self, chat_id, text, rows=MAIN):
        payload = {"chat_id": chat_id, "text": styled(text), "parse_mode": "HTML",
                   "reply_markup": keypad(rows)}
        try:
            return self.call("sendMessage", payload)
        except ApiError as error:
            # A 400 that explicitly identifies a parse error has not sent a
            # message. Retry using the other documented rich-text syntax only.
            if error.code != 400 or error.category != "format":
                raise
            html_error = str(error)
        payload["text"] = styled_markdown(text)
        payload["parse_mode"] = "MarkdownV2"
        try:
            return self.call("sendMessage", payload)
        except ApiError as error:
            if error.code == 400 and error.category == "format":
                raise ApiError(f"قالب HTML: {html_error} | قالب MarkdownV2: {error}",
                               code=400, category="format") from None
            raise


    def formatted_request(self, method, payload, field, text, **kwargs):
        payload = dict(payload)
        payload[field] = styled(text)
        payload["parse_mode"] = "HTML"
        try:
            return self.call(method, payload, **kwargs)
        except ApiError as error:
            if error.code != 400 or error.category != "format":
                raise
        payload[field] = styled_markdown(text)
        payload["parse_mode"] = "MarkdownV2"
        return self.call(method, payload, **kwargs)

    def send_inline(self, chat_id, text, markup):
        return self.formatted_request("sendMessage", {"chat_id": chat_id, "reply_markup": markup}, "text", text)

    def edit_inline(self, chat_id, message_id, text, markup):
        return self.formatted_request("editMessageText", {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup}, "text", text)

    def edit_picture_caption(self, chat_id, message_id, text, markup):
        try:
            return self.formatted_request("editMessageCaption", {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup}, "caption", text)
        except ApiError as error:
            if error.code == 400 and error.category == "not_modified":
                return True
            raise

    def send_picture(self, chat_id, text, markup, *, photo_file=None, photo_id=None):
        payload = {"chat_id": chat_id, "reply_markup": markup}
        if photo_id:
            payload["photo"] = photo_id
            return self.formatted_request("sendPhoto", payload, "caption", text)
        if photo_file is None:
            raise ApiError("عکس مورد نیاز موجود نیست.")
        return self.formatted_request("sendPhoto", payload, "caption", text, photo_file=photo_file)

    def send_purchase_rules(self, chat_id):
        payload = {"chat_id": chat_id, "caption": styled(PURCHASE_RULES),
                   "parse_mode": "HTML", "reply_markup": RULES_KEYBOARD}
        try:
            return self.call("sendPhoto", payload, photo_file=RULES_IMAGE)
        except ApiError as error:
            if error.code != 400 or error.category != "format":
                raise
            html_error = str(error)
        payload["caption"] = styled_markdown(PURCHASE_RULES)
        payload["parse_mode"] = "MarkdownV2"
        try:
            return self.call("sendPhoto", payload, photo_file=RULES_IMAGE)
        except ApiError as error:
            if error.code == 400 and error.category == "format":
                raise ApiError(f"قالب HTML: {html_error} | قالب MarkdownV2: {error}",
                               code=400, category="format") from None
            raise


class Store:
    def __init__(self, path):
        # Private files even on shared Android storage, where supported.
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(str(path))
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, state TEXT, discount_code TEXT);
            CREATE TABLE IF NOT EXISTS rules_pending (
                user_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
                version TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rules_acceptances (
                user_id INTEGER PRIMARY KEY, version TEXT NOT NULL, accepted_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discounts (
                code TEXT PRIMARY KEY, kind TEXT NOT NULL, value INTEGER NOT NULL,
                max_uses INTEGER, uses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1
            );
        """)
        self.db.commit()

    def offset(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='offset'").fetchone()
        stamp = self.db.execute("SELECT value FROM settings WHERE key='offset_saved_at'").fetchone()
        # The API may randomize update IDs after a week without updates.
        if row and stamp and time.time() - float(stamp[0]) < 6 * 86400:
            return int(row[0])
        return None

    def set_offset(self, value):
        with self.db:
            self.db.execute("INSERT INTO settings VALUES ('offset', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(value),))
            self.db.execute("INSERT INTO settings VALUES ('offset_saved_at', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(time.time()),))

    def user(self, uid):
        row = self.db.execute("SELECT state, discount_code FROM users WHERE user_id=?", (uid,)).fetchone()
        return row if row else (None, None)

    def state(self, uid, state):
        with self.db:
            self.db.execute("INSERT INTO users (user_id,state) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET state=excluded.state", (uid, state))

    def save_code(self, uid, code):
        with self.db:
            self.db.execute("INSERT INTO users (user_id,state,discount_code) VALUES (?,NULL,?) ON CONFLICT(user_id) DO UPDATE SET state=NULL,discount_code=excluded.discount_code", (uid, code))

    def set_rules_pending(self, uid, message_id):
        with self.db:
            self.db.execute("INSERT INTO rules_pending(user_id,message_id,version) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET message_id=excluded.message_id,version=excluded.version", (uid, message_id, RULES_VERSION))

    def is_rules_pending(self, uid, message_id):
        return self.db.execute("SELECT 1 FROM rules_pending WHERE user_id=? AND message_id=? AND version=?", (uid, message_id, RULES_VERSION)).fetchone() is not None

    def finish_rules(self, uid, message_id, accepted):
        with self.db:
            cur = self.db.execute("DELETE FROM rules_pending WHERE user_id=? AND message_id=? AND version=?", (uid, message_id, RULES_VERSION))
            if cur.rowcount and accepted:
                self.db.execute("INSERT INTO rules_acceptances(user_id,version,accepted_at) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET version=excluded.version,accepted_at=excluded.accepted_at", (uid, RULES_VERSION, int(time.time())))
            return bool(cur.rowcount)

    def code(self, code):
        return self.db.execute("SELECT kind,value,max_uses,uses,active FROM discounts WHERE code=?", (code,)).fetchone()

    def add(self, code, kind, value, max_uses):
        with self.db:
            try:
                self.db.execute("INSERT INTO discounts(code,kind,value,max_uses) VALUES (?,?,?,?)", (code,kind,value,max_uses))
                return True
            except sqlite3.IntegrityError:
                return False

    def disable(self, code):
        with self.db:
            cur = self.db.execute("UPDATE discounts SET active=0 WHERE code=? AND active=1", (code,))
            return bool(cur.rowcount)

    def list_codes(self):
        return self.db.execute("SELECT code,kind,value,max_uses,uses,active FROM discounts ORDER BY code LIMIT 30").fetchall()


def normalize_code(raw):
    code = raw.strip().translate(DIGITS).upper()
    return code if CODE.fullmatch(code) else None


def parse_discount(raw):
    parts = raw.translate(DIGITS).split()
    if len(parts) != 4:
        raise ValueError
    code = normalize_code(parts[0])
    kind = {"درصد": "percent", "مبلغ": "fixed"}.get(parts[1])
    value_text, limit_text = parts[2:]
    if not code or not kind or not value_text.isascii() or not value_text.isdigit():
        raise ValueError
    value = int(value_text)
    if value < 1 or value > 1_000_000_000 or (kind == "percent" and value > 100):
        raise ValueError
    if limit_text == "نامحدود":
        limit = None
    elif limit_text.isascii() and limit_text.isdigit() and 1 <= int(limit_text) <= 1_000_000:
        limit = int(limit_text)
    else:
        raise ValueError
    return code, kind, value, limit


def describe_code(code, record):
    kind, value, limit, uses, active = record
    amount = f"{value} درصد" if kind == "percent" else f"{value:,} تومان"
    count = "نامحدود" if limit is None else str(limit)
    status = "فعال" if active and (limit is None or uses < limit) else "غیرفعال یا تمام‌شده"
    return f"{code} | {amount} | استفاده: {uses} از {count} | {status}"


class Bot:
    def __init__(self, api, store, owner_id, owner_username, support_username):
        self.api, self.store, self.owner_id = api, store, owner_id
        self.owner_id = owner_id
        self.owner_username = owner_username.lstrip("@")
        self.support_username = support_username.lstrip("@")
        extra = os.environ.get("OWNER_USERNAMES", "support_fox")
        self.owner_usernames = {n.strip().lstrip("@").lower()
                                for n in [self.owner_username, *extra.split(",")] if n and n.strip().lstrip("@")}
        self.root = ROOT
        self.shop = Shop(self)
        self.admin_tools = AdminTools(self)

    def handle_callback(self, query):
        query_id = query.get("id")
        if not isinstance(query_id, str) or not query_id:
            return
        data = query.get("data")
        message = query.get("message") or {}
        sender = query.get("from") or {}
        chat = message.get("chat") or {}
        uid, chat_id, mid = sender.get("id"), chat.get("id"), message.get("message_id")
        if isinstance(data, str) and data.startswith("notify:"):
            if (type(uid) is int and uid > 0 and chat.get("type") == "private" and chat_id == uid
                    and type(mid) is int and mid > 0):
                self.admin_tools.callback(query, uid, mid)
            else:
                self.api.call("answerCallbackQuery", {"callback_query_id": query_id, "text": "درخواست معتبر نیست."})
            return
        if isinstance(data, str) and data.startswith("shop:"):
            if (isinstance(uid, int) and not isinstance(uid, bool) and uid > 0
                    and chat.get("type") == "private" and chat_id == uid
                    and isinstance(mid, int) and not isinstance(mid, bool) and mid > 0):
                self.shop.callback(query, uid, chat_id, mid)
            else:
                self.api.call("answerCallbackQuery", {"callback_query_id": query_id, "text": "درخواست معتبر نیست."})
            return
        valid = (data in ("rules:accept:v1", "rules:cancel:v1")
                 and isinstance(uid, int) and not isinstance(uid, bool) and uid > 0
                 and chat.get("type") == "private" and chat_id == uid
                 and isinstance(mid, int) and not isinstance(mid, bool) and mid > 0
                 and self.store.is_rules_pending(uid, mid))
        self.api.call("answerCallbackQuery", {"callback_query_id": query_id,
                      **({"text": "این درخواست دیگر معتبر نیست."} if not valid else {})})
        if not valid:
            return
        accepted = data == "rules:accept:v1"
        if accepted:
            self.shop.begin(uid, sender)
        else:
            self.api.send(chat_id, "خرید لغو شد. به منوی اصلی بازگشتید.")
        self.store.finish_rules(uid, mid, accepted)

    def reachable(self, uid):
        """True when uid can receive private messages from the bot."""
        return self.admin_tools.reachable(uid)

    def handle(self, update):
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            self.handle_callback(callback)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat, sender = message.get("chat") or {}, message.get("from") or {}
        uid, chat_id = sender.get("id"), chat.get("id")
        if chat.get("type") != "private" or not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0 or chat_id != uid:
            return
        self.admin_tools.record(sender)
        if self.admin_tools.handle_message(message):
            return
        text = message.get("text")
        if isinstance(text, str) and text.strip().startswith("/bind"):
            self.api.send(chat_id, "کد تأیید نامعتبر یا منقضی است.")
            return
        text = message.get("text")
        if text not in ("/start", "منوی اصلی", "منو", "/admin", "خرید ربات", "پشتیبانی", "ارتباط با سازنده", "انصراف") and self.shop.message(uid, sender, message):
            return
        if not isinstance(text, str):
            self.api.send(chat_id, "لطفاً از دکمه‌ها استفاده کنید یا متن بفرستید.")
            return
        text = text.strip()
        state, _ = self.store.user(uid)
        is_owner = self.admin_tools.is_owner(uid, sender)
        if is_owner and isinstance(text, str) and self.admin_tools.handle_message(message):
            return
        if text in ("/start", "منوی اصلی", "منو"):
            with self.store.db:
                self.store.db.execute("DELETE FROM shop_tracking WHERE user_id=?", (uid,))
            self.store.state(uid, None)
            draft = self.shop.draft(uid)
            note = ("\nیک خرید در جریان دارید؛ از دکمه‌های پیام خرید برای ادامه یا لغو استفاده کنید."
                    if draft else "")
            self.api.send(chat_id, "به ربات خرید خوش آمدید. یکی از گزینه‌ها را انتخاب کنید." + note)
        elif text == "/admin":
            if not is_owner:
                self.api.send(chat_id, "این بخش فقط برای مالک ربات است.")
                return
            self.store.state(uid, None)
            self.api.send(chat_id, "پنل مالک: مدیریت کدها، اعضا و اطلاع‌رسانی\n"
                                   "دستورهای متنی: لیست مالکان | افزودن مالک <شناسه> | تایید مالک <یوزرنیم> | حذف مالک <شناسه> | کد تأیید", ADMIN)
        elif text == CANCEL:
            self.shop.reset(uid)
            self.store.state(uid, None)
            self.api.send(chat_id, "عملیات لغو شد.", ADMIN if is_owner and state in ("add", "disable") else MAIN)
        elif is_owner and text == "ساخت کد تخفیف":
            self.store.state(uid, "add")
            self.api.send(chat_id, "کد، نوع تخفیف، مقدار و سقف استفاده را با فاصله بفرستید.\nنوع: درصد یا مبلغ (تومان)\nسقف: عدد یا نامحدود\nنمونه قالب: CODE درصد 10 100\nبرای لغو: انصراف", ADMIN)
        elif is_owner and text == "لیست کدهای تخفیف":
            self.store.state(uid, None)
            rows = self.store.list_codes()
            output = "کدهای تخفیف:\n" + "\n".join(describe_code(row[0], row[1:]) for row in rows) if rows else "هنوز کد تخفیفی ساخته نشده است."
            self.api.send(chat_id, output, ADMIN)
        elif is_owner and text == "غیرفعال‌سازی کد":
            self.store.state(uid, "disable")
            self.api.send(chat_id, "کد تخفیف موردنظر را بفرستید. برای لغو بنویسید: انصراف", ADMIN)
        elif text == "خرید ربات":
            draft = self.shop.draft(uid)
            if draft and draft['stage'] in ('pay', 'receipt'):
                self.api.send(chat_id, "یک خرید در مرحله پرداخت دارید؛ رسید را بفرستید یا از دکمه لغو همان پیام استفاده کنید.")
                return
            self.shop.reset(uid)
            self.store.state(uid, None)
            sent = self.api.send_purchase_rules(chat_id)
            message_id = sent.get("message_id") if isinstance(sent, dict) else None
            if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
                raise ApiError("ارسال قوانین تأیید نشد؛ شناسه پیام معتبر دریافت نشد.")
            self.store.set_rules_pending(uid, message_id)
        elif text == "کد تخفیف":
            self.store.state(uid, "discount")
            self.api.send(chat_id, "کد تخفیف را ارسال کنید. برای لغو بنویسید: انصراف")
        elif text == "پشتیبانی":
            self.store.state(uid, None)
            self.api.send(
                chat_id,
                f"ربات پشتیبانی: @{self.support_username}\n"
                "پشتیبانی مجموعه روباه : @support_fox",
            )
        elif text == "ارتباط با سازنده":
            self.store.state(uid, None)
            self.api.send(chat_id, f"ارتباط با سازنده: @{self.owner_username}")
        elif state == "add" and is_owner:
            try:
                code, kind, value, limit = parse_discount(text)
            except ValueError:
                self.api.send(chat_id, "ورودی معتبر نیست. قالب: CODE درصد 10 100 یا CODE مبلغ 5000 نامحدود", ADMIN)
                return
            if not self.store.add(code, kind, value, limit):
                self.api.send(chat_id, "این کد قبلاً وجود داشته است؛ کد دیگری انتخاب کنید.", ADMIN)
                return
            self.store.state(uid, None)
            self.api.send(chat_id, "کد تخفیف ثبت شد. تا فعال‌شدن خرید و پرداخت، قابل استفاده در سفارش نیست.", ADMIN)
        elif state == "disable" and is_owner:
            code = normalize_code(text)
            if not code or not self.store.disable(code):
                self.api.send(chat_id, "کد فعال پیدا نشد؛ کد دیگری بفرستید یا انصراف را بزنید.", ADMIN)
                return
            self.store.state(uid, None)
            self.api.send(chat_id, "کد تخفیف غیرفعال شد.", ADMIN)
        elif state == "discount":
            code = normalize_code(text)
            record = self.store.code(code) if code else None
            if not record or not record[4] or (record[2] is not None and record[3] >= record[2]):
                self.api.send(chat_id, "کد معتبر یا فعال نیست؛ دوباره تلاش کنید یا انصراف را بزنید.")
                return
            self.store.save_code(uid, code)
            self.api.send(chat_id, "کد ثبت شد. خرید و پرداخت هنوز فعال نیست و تخفیف فعلاً به سفارشی اعمال نشده است.")
        else:
            self.api.send(chat_id, "یکی از گزینه‌های منو را انتخاب کنید.")


def run():
    load_env()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print("توکن را در فایل خصوصی .env تنظیم کنید.", file=sys.stderr)
        return 1
    try:
        owner = int(os.environ.get("OWNER_ID", "70355588"))
        if owner <= 0:
            raise ValueError
    except ValueError:
        print("شناسه مالک معتبر نیست.", file=sys.stderr)
        return 1
    lock = (ROOT / ".bot.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("ربات از قبل در حال اجراست.", file=sys.stderr)
        return 1
    api = Api(token)
    try:
        api.call("getMe")
        info = api.call("getWebhookInfo")
        if isinstance(info, dict) and info.get("url"):
            print("وب‌هوک فعال است؛ برای استفاده از polling ابتدا آن را با رضایت خود حذف کنید.", file=sys.stderr)
            return 1
    except ApiError as error:
        print(str(error), file=sys.stderr)
        return 1
    try:
        store = Store(ROOT / "bot.sqlite3")
    except (OSError, sqlite3.Error):
        print("خطای ذخیره‌سازی: فضای خالی و مجوز پوشه ربات را بررسی کنید.", file=sys.stderr)
        return 1
    bot = Bot(api, store, owner, os.environ.get("OWNER_USERNAME", "osine1"), os.environ.get("SUPPORT_USERNAME", "Aifox_bot"))
    bot.admin_tools.add_owner(owner, 'OWNER_ID')
    reachable = bot.admin_tools.usable_owners()
    print("شناسه‌های مالک: " + (", ".join(str(x) for x in bot.admin_tools.owner_recipients()) or "هیچ"), flush=True)
    print("شناسه‌های قابل‌ارسال: " + (", ".join(str(x) for x in reachable) or "هیچ (مالک باید در پیوی ربات /start بزند)"), flush=True)
    print("ربات آماده است. برای توقف Ctrl+C بزنید.", flush=True)
    last_error = None
    last_error_at = 0.0
    while True:
        try:
            bot.shop.flush()
            bot.admin_tools.flush()
            payload = {"timeout": 1 if bot.admin_tools.active() else 25, "allowed_updates": ["message", "callback_query"]}
            offset = store.offset()
            if offset is not None:
                payload["offset"] = offset
            updates = api.call("getUpdates", payload, timeout=35)
            if not isinstance(updates, list):
                raise ApiError("خطا در getUpdates: فهرست پیام‌ها نامعتبر است.")
            for update in updates:
                update_id = update.get("update_id")
                if not isinstance(update_id, int):
                    continue
                if offset is not None and update_id < offset:
                    continue
                bot.handle(update)
                bot.shop.flush()
                store.set_offset(update_id + 1)
                offset = update_id + 1
            if last_error is not None:
                print("ارتباط و پردازش دوباره برقرار شد.", flush=True)
                last_error = None
        except KeyboardInterrupt:
            print("ربات متوقف شد.")
            return 0
        except (ApiError, ShopError, sqlite3.Error) as error:
            if isinstance(error, ShopError):
                message = str(error)
                delay = 5
            elif isinstance(error, ApiError):
                message = str(error)
                delay = error.retry_after
            else:
                message = "خطای ذخیره‌سازی: فضای خالی و مجوز پوشه ربات را بررسی کنید."
                delay = 5
            now = time.monotonic()
            if message != last_error or now - last_error_at >= 120:
                print(message + " تلاش مجدد...", file=sys.stderr, flush=True)
                last_error, last_error_at = message, now
            try:
                time.sleep(delay)
            except KeyboardInterrupt:
                print("ربات متوقف شد.")
                return 0


if __name__ == "__main__":
    sys.exit(run())
