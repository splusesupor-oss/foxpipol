"""Manual-payment purchase workflow for the Soroush Plus bot."""
from __future__ import annotations

import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

PLANS = {5: 15000, 10: 30000, 15: 40000, 20: 55000, 30: 88000, 37: 100000, 40: 130000}
NO_DISCOUNT_MESSAGE = "فعلا کد تخفیفی موجود نیست"
CUSTOMER_FAILURE_MESSAGE = "ثبت سفارش ناموفق بود دوباره تلاش کنید"
CARD = "6277601447969161"
CARD_IMAGE = "assets/payment_card.jpg"
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def inline(rows):
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


def amount(value):
    return f"{value:,} تومان"


def group_link(text):
    value = text.strip()
    try:
        url = urlsplit(value)
        if url.scheme != "https" or (url.hostname or "").lower() not in {"splus.ir", "www.splus.ir"}:
            return None
        if url.username is not None or url.password is not None or url.port not in (None, 443):
            return None
        if not url.path.strip("/") or len(value) > 500 or any(ch.isspace() for ch in value):
            return None
        return value
    except ValueError:
        return None


def phone_number(text):
    value = re.sub(r"[\s()\-]", "", text.translate(DIGITS))
    if re.fullmatch(r"09[0-9]{9}", value) or re.fullmatch(r"\+989[0-9]{9}", value) or re.fullmatch(r"989[0-9]{9}", value):
        return value
    return None


def username_of(sender):
    username = sender.get("username") if isinstance(sender, dict) else None
    if not isinstance(username, str):
        return None
    username = username.strip().lstrip("@")
    return username if re.fullmatch(r"[A-Za-z0-9_]{1,64}", username) else None


def plan_view():
    rows, lines = [], ["اشتراک را انتخاب کنید:", ""]
    for days, price in PLANS.items():
        label = f"{days} روزه » {amount(price)}"
        rows.append([(label, f"shop:plan:{days}")])
        lines.append(label)
    lines.extend(["", "وارد کردن کد تخفیف"])
    rows.append([("وارد کردن کد تخفیف", "shop:coupon")])
    rows.append([("لغو", "shop:cancel")])
    return "\n".join(lines), inline(rows)


class ShopError(Exception):
    pass


class Shop:
    def __init__(self, bot):
        self.bot = bot
        self.api = bot.api
        self.db = bot.store.db
        self.owner_id = bot.owner_id
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS shop_drafts (
            user_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, username TEXT,
            group_link TEXT, contact TEXT, coupon INTEGER NOT NULL DEFAULT 0,
            days INTEGER, price INTEGER, plan_message INTEGER, payment_message INTEGER
          );
          CREATE TABLE IF NOT EXISTS shop_tracking (user_id INTEGER PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS shop_owner_edits (
            order_id INTEGER NOT NULL, message_id INTEGER NOT NULL, owner_id INTEGER,
            PRIMARY KEY(order_id, message_id)
          );
          CREATE TABLE IF NOT EXISTS shop_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL, tracking TEXT NOT NULL UNIQUE,
            username TEXT, contact TEXT NOT NULL, group_link TEXT NOT NULL,
            days INTEGER NOT NULL, amount INTEGER NOT NULL, coupon TEXT,
            receipt_file_id TEXT NOT NULL, created_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', customer_sent INTEGER NOT NULL DEFAULT 0,
            owner_sent INTEGER NOT NULL DEFAULT 0, status_sent INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, source_message_id)
          );
          CREATE TABLE IF NOT EXISTS shop_outbox_notified (
            note_key TEXT PRIMARY KEY
          );
        """)
        self.db.commit()
        # Existing databases created shop_owner_edits without owner_id.
        if "owner_id" not in {row[1] for row in self.db.execute("PRAGMA table_info(shop_owner_edits)")}:
            self.db.execute("ALTER TABLE shop_owner_edits ADD COLUMN owner_id INTEGER")
            self.db.commit()
        self.last_outbox_error = float('-inf')  # warn_owner_id throttle; -inf so the first warning is never suppressed

    def global_owner_id(self):
        """Numeric id of @support_fox (the single global owner), if known."""
        admin = getattr(self.bot, 'admin_tools', None)
        return admin.global_owner_id() if admin else None

    def owners(self):
        """Owner recipients for order deliveries.

        Once the global owner (@support_fox) is known this is only that
        account. Until then: every known owner id, locally reachable
        ones first -- owners from a previous deployment of this same bot
        may not be in this instance's members table yet (they have not
        /start-ed this instance), but they can still receive messages
        without starting again.
        """
        admin = self.bot.admin_tools
        usable = admin.usable_owners()
        return usable + [uid for uid in admin.owner_recipients() if uid not in usable]

    def is_owner(self, uid):
        return uid == self.owner_id or uid in self.bot.admin_tools.owners()

    def draft(self, uid):
        row = self.db.execute("SELECT stage,username,group_link,contact,coupon,days,price,plan_message,payment_message FROM shop_drafts WHERE user_id=?", (uid,)).fetchone()
        if not row:
            return None
        return dict(zip(("stage","username","group_link","contact","coupon","days","price","plan_message","payment_message"), row))

    def update_draft(self, uid, **fields):
        allowed = {"stage","username","group_link","contact","coupon","days","price","plan_message","payment_message"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("invalid draft fields")
        with self.db:
            self.db.execute("UPDATE shop_drafts SET " + ",".join(f"{key}=?" for key in fields) + " WHERE user_id=?", (*fields.values(), uid))

    def begin(self, uid, sender):
        self.reset(uid)
        with self.db:
            self.db.execute("INSERT INTO shop_drafts(user_id,stage,username) VALUES (?, 'group', ?) ON CONFLICT(user_id) DO UPDATE SET stage='group', username=excluded.username,group_link=NULL,contact=NULL,coupon=0,days=NULL,price=NULL,plan_message=NULL,payment_message=NULL", (uid, username_of(sender)))
        self.api.send(uid, "لینک گروه خودتون رو بفرستید.")

    def reset(self, uid):
        with self.db:
            self.db.execute("DELETE FROM shop_drafts WHERE user_id=?", (uid,))
            self.db.execute("DELETE FROM shop_tracking WHERE user_id=?", (uid,))

    def cancel(self, uid):
        self.reset(uid)
        self.api.send(uid, "خرید لغو شد. به منوی اصلی بازگشتید.")

    def show_plans(self, uid):
        draft = self.draft(uid)
        text, markup = plan_view()
        result = self.api.send_inline(uid, text, markup)
        mid = result.get('message_id') if isinstance(result, dict) else None
        if not isinstance(mid, int) or isinstance(mid, bool) or mid <= 0:
            raise ShopError("شناسه پیام انتخاب اشتراک دریافت نشد.")
        self.update_draft(uid, stage='plan', plan_message=mid, payment_message=None)

    def update_plans(self, uid):
        draft = self.draft(uid)
        text, markup = plan_view()
        self.api.edit_inline(uid, draft['plan_message'], text, markup)
        self.update_draft(uid, stage='plan')

    def begin_payment(self, uid, days):
        draft = self.draft(uid)
        price = PLANS[days]
        caption = (f"مبلغ: {amount(price)}\nتعداد روز: {days} روز\n"
                   f"شماره کارت: {CARD}\nبنام: بشار\n"
                   "مبلغ رو پرداخت کنید و روی گزینه ارسال رسید بزنید.")
        keyboard = inline([[('ارسال رسید پرداخت', 'shop:receipt'), ('لغو', 'shop:cancel')],
                           [('کپی شماره کارت', 'shop:copy:card')]])
        result = self.api.send_picture(uid, caption, keyboard, photo_file=self.bot.root / CARD_IMAGE)
        mid = result.get('message_id') if isinstance(result,dict) else None
        if not isinstance(mid,int) or isinstance(mid,bool) or mid <= 0:
            raise ShopError("شناسه پیام پرداخت دریافت نشد.")
        self.update_draft(uid,stage='pay',days=days,price=price,coupon=0,payment_message=mid)

    def _tracking(self):
        start = secrets.randbelow(10000)
        for shift in range(10000):
            candidate = f"{(start + shift) % 10000:04d}"
            if not self.db.execute("SELECT 1 FROM shop_orders WHERE tracking=?", (candidate,)).fetchone():
                return candidate
        raise ValueError("tracking_capacity")

    def submit(self, uid, mid, photo_id):
        row = self.db.execute("SELECT id FROM shop_orders WHERE user_id=? AND source_message_id=?", (uid,mid)).fetchone()
        if row:
            return row[0]
        draft = self.draft(uid)
        if not draft or draft['stage'] != 'receipt':
            return None
        try:
            self.db.execute("BEGIN IMMEDIATE")
            tracking = self._tracking()
            cur = self.db.execute("INSERT INTO shop_orders(user_id,source_message_id,tracking,username,contact,group_link,days,amount,coupon,receipt_file_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (uid,mid,tracking,draft['username'],draft['contact'],draft['group_link'],draft['days'],draft['price'],None,photo_id,int(time.time())))
            self.db.execute("DELETE FROM shop_drafts WHERE user_id=?", (uid,))
            self.db.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            self.db.rollback()
            self.api.send(uid, "ثبت سفارش انجام نشد؛ اشتراک را دوباره انتخاب کنید.")
            self.update_draft(uid,coupon=0,stage='plan')
            self.update_plans(uid)
            return None
        except ValueError:
            self.db.rollback()
            self.api.send(uid, "ظرفیت کدهای پیگیری پر شده است. لطفاً به پشتیبانی پیام دهید.")
            return None
        except Exception:
            self.db.rollback()
            raise

    def order(self, order_id):
        row = self.db.execute("SELECT id,user_id,tracking,username,contact,group_link,days,amount,coupon,receipt_file_id,created_at,status,customer_sent,owner_sent,status_sent FROM shop_orders WHERE id=?",(order_id,)).fetchone()
        if not row: return None
        return dict(zip(('id','user_id','tracking','username','contact','group_link','days','amount','coupon','receipt_file_id','created_at','status','customer_sent','owner_sent','status_sent'), row))

    def send_customer_order(self, order):
        msg = (f"سفارش شما ثبت شد\n\nمبلغ پرداخت شده (اعلامی): {amount(order['amount'])}\n"
               f"تعداد روز اشتراک: {order['days']} روز\nنسخه ربات: fox plus pro\n"
               f"لینک گروه: {order['group_link']}\nکد پیگیری: {order['tracking']}\n"
               "وضعیت: در حال انتظار تأیید؛ رسید هنوز بررسی نشده است.")
        self.api.send_inline(order['user_id'],msg,inline([[('کپی کد پیگیری', f"shop:copy:tracking:{order['id']}")]]))
        with self.db: self.db.execute("UPDATE shop_orders SET customer_sent=1 WHERE id=?",(order['id'],))

    def owner_view(self, order):
        date = datetime.fromtimestamp(order['created_at'],timezone(timedelta(hours=3,minutes=30))).strftime('%Y-%m-%d %H:%M')
        status_label = {'pending': 'در انتظار تأیید', 'approved': 'تأیید شده', 'rejected': 'رد شده'}[order['status']]
        msg = (f"سفارش شماره #{order['id']}\nنوع پرداخت: کارت به کارت\n"
               f"مبلغ: {amount(order['amount'])}\nتعداد روز: {order['days']}\n"
               f"لینک گروه: {order['group_link']}\nیوزنیم / شماره تلفن: {order['contact']}\n"
               f"تاریخ ثبت: {date} (تهران)\nکد پیگیری: {order['tracking']}\nوضعیت: {status_label}")
        oid = order['id']
        if order['status'] == 'pending':
            first_row = [('تأیید سفارش', f'shop:approve:{oid}'), ('رد سفارش', f'shop:reject:{oid}')]
        else:
            first_row = [(('✅ تأیید شده' if order['status'] == 'approved' else '❌ رد شده'), f'shop:status:{oid}')]
        keys = inline([first_row, [('کپی شماره / یوزنیم',f'shop:copy:contact:{oid}'),('کپی لینک گروه',f'shop:copy:group:{oid}')]])
        return msg, keys

    def send_owner_order(self, order):
        msg, keys = self.owner_view(order)
        last_error = None
        usable = self.bot.admin_tools.usable_owners()
        if self.owner_id not in usable:
            # OWNER_ID cannot receive private messages; tell the owner accounts that can.
            self.warn_owner_id(self.owners())
        for uid in self.owners():
            try:
                self.api.send_picture(uid,msg,keys,photo_id=order['receipt_file_id'])
                break
            except Exception as error:
                last_error = error
        else:
            # Keep the order queued so it is retried; the owner must /start the bot.
            raise last_error or RuntimeError('no reachable owner')
        with self.db: self.db.execute("UPDATE shop_orders SET owner_sent=1 WHERE id=?",(order['id'],))

    def warn_owner_id(self, usable):
        """OWNER_ID points at an account the bot cannot message (never started it)."""
        if time.monotonic() - self.last_outbox_error < 3600:
            return
        self.last_outbox_error = time.monotonic()
        text = ("هشدار: ارسال سفارش‌ها به شناسه OWNER_ID تنظیم‌شده ناموفق است "
                "(آن حساب هنوز ربات را /start نکرده یا شناسه اشتباه است). "
                "برای رفع کامل، مقدار OWNER_ID را در .env اصلاح کنید.")
        for uid in usable:
            try:
                self.api.send(uid, text)
            except Exception:
                pass

    def update_owner_message(self, order, mid, owner_id=None):
        msg, keys = self.owner_view(order)
        # The caption lives in the chat that received the photo (recorded
        # at approve/reject time); normally that is the global owner.
        target = owner_id or self.global_owner_id() or self.owner_id
        try:
            self.api.edit_picture_caption(target, mid, msg, keys)
        except Exception:
            # The button itself must end up showing the final state
            # (✅ تأیید شده / ❌ رد شده) even when the platform rejects
            # caption edits for this message: replace it with a fresh
            # copy carrying the final buttons. If the resend also fails,
            # the exception propagates and the queued edit row is kept
            # for the next flush() retry.
            try:
                self.api.call('deleteMessage', {'chat_id': target, 'message_id': mid})
            except Exception:
                pass
            self.api.send_picture(target, msg, keys, photo_id=order['receipt_file_id'])
        with self.db:
            self.db.execute("DELETE FROM shop_owner_edits WHERE order_id=? AND message_id=?", (order['id'], mid))

    def send_status(self, order):
        msg = ("سفارش شما تایید شده حداقل تا 5 دقیقه دیگر به شما پیام میدیم"
               if order['status']=='approved' else "سفارش شما به دلیل نامعتبر بودن رد شد")
        self.api.send(order['user_id'],msg)
        with self.db: self.db.execute("UPDATE shop_orders SET status_sent=1 WHERE id=? AND status=?",(order['id'],order['status']))
        for uid in self.owners():
            try:
                if uid != order['user_id']:
                    self.api.send(uid, f"سفارش #{order['id']} ({order['tracking']}) وضعیتش «{'تأیید شده' if order['status']=='approved' else 'رد شده'}» شد.")
            except Exception:
                pass

    def _notify_customer_order_failed(self, order):
        """Tell the customer once that registration failed (owner unreachable).

        Only marked as sent when the message actually went through; if the
        customer is unreachable right now, flush() retries quietly later.
        The marker is pruned once the order leaves the queue.
        """
        key = f"custfail:{order['id']}"
        if self.db.execute("SELECT 1 FROM shop_outbox_notified WHERE note_key=?", (key,)).fetchone():
            return
        try:
            self.api.send(order['user_id'], CUSTOMER_FAILURE_MESSAGE)
        except Exception:
            return
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO shop_outbox_notified(note_key) VALUES (?)", (key,))

    def _report_outbox_failure(self, note_key, message):
        """Print a stuck-delivery warning only once per queued item.

        flush() keeps retrying silently afterwards; previously the same
        line was printed every two minutes until the order was delivered.
        The marker is stored in SQLite, so restarts do not re-enable the
        spam. Markers are pruned in flush() once the item leaves the queue.
        """
        with self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO shop_outbox_notified(note_key) VALUES (?)", (note_key,))
        if cur.rowcount:
            print(message, flush=True)

    def flush(self):
        # Pending delivery flags survive restarts; failed deliveries remain queued.
        ids = [r[0] for r in self.db.execute("SELECT id FROM shop_orders WHERE customer_sent=0 OR (owner_sent=0 AND status='pending') OR (status!='pending' AND status_sent=0) ORDER BY id LIMIT 20")]
        failed_orders = []
        for oid in ids:
            order = self.order(oid)
            if not order:
                continue
            failed = False
            # Owner first: the customer's "ثبت شد" confirmation is sent only
            # once the owner actually has the receipt. Until then the
            # customer gets the failure notice below instead of silence.
            if order['status']=='pending' and not order['owner_sent']:
                try:
                    self.send_owner_order(order)
                    order = self.order(oid) or order
                except Exception:
                    failed = True
            if not order['customer_sent'] and (order['status']!='pending' or order['owner_sent']):
                try:
                    self.send_customer_order(order)
                except Exception:
                    failed = True
            if order['status']!='pending' and not order['status_sent']:
                try:
                    self.send_status(order)
                except Exception:
                    failed = True
            if failed:
                failed_orders.append(oid)
            if order['status']=='pending' and not order['owner_sent']:
                self._notify_customer_order_failed(order)
        edits = self.db.execute("SELECT order_id,message_id,owner_id FROM shop_owner_edits ORDER BY order_id LIMIT 20").fetchall()
        failed_edits = []
        for oid, mid, edit_owner_id in edits:
            try:
                order = self.order(oid)
                if order:
                    self.update_owner_message(order, mid, edit_owner_id)
                else:
                    with self.db: self.db.execute("DELETE FROM shop_owner_edits WHERE order_id=? AND message_id=?", (oid, mid))
            except Exception:
                failed_edits.append((oid, mid))
        for oid in dict.fromkeys(failed_orders):
            self._report_outbox_failure(
                f"order:{oid}",
                f"ارسال سفارش #{oid} به کاربر یا مالک ناموفق بود؛ پیام در صف ماند و دوباره تلاش می‌شود. "
                "مالک باید ربات را /start کند. (این هشدار برای این سفارش تکرار نمی‌شود.)")
        for oid, mid in failed_edits:
            self._report_outbox_failure(
                f"edit:{oid}:{mid}",
                f"به‌روزرسانی پیام سفارش #{oid} ناموفق بود؛ در صف ماند و دوباره تلاش می‌شود. "
                "(این هشدار برای این پیام تکرار نمی‌شود.)")
        # Drop markers for work that has left the queue, so the table stays
        # small and a later failure of a new item is reported again.
        pending = {r[0] for r in self.db.execute("SELECT id FROM shop_orders WHERE customer_sent=0 OR (owner_sent=0 AND status='pending') OR (status!='pending' AND status_sent=0)")}
        queued_edits = {(r[0], r[1]) for r in self.db.execute("SELECT order_id,message_id FROM shop_owner_edits")}
        keep = {f"order:{oid}" for oid in pending} | {f"custfail:{oid}" for oid in pending} | {f"edit:{oid}:{mid}" for oid, mid in queued_edits}
        stale = [r[0] for r in self.db.execute("SELECT note_key FROM shop_outbox_notified") if r[0] not in keep]
        if stale:
            with self.db:
                self.db.executemany("DELETE FROM shop_outbox_notified WHERE note_key=?", [(key,) for key in stale])

    def message(self, uid, sender, msg):
        text = msg.get('text')
        text = text.strip() if isinstance(text,str) else None
        mid = msg.get('message_id')
        if isinstance(mid, int) and self.db.execute("SELECT 1 FROM shop_orders WHERE user_id=? AND source_message_id=?", (uid, mid)).fetchone():
            return True
        if text == 'پیگیری سفارش':
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO shop_tracking(user_id) VALUES (?)", (uid,))
            self.api.send(uid,"کد پیگیری چهار رقمی را وارد کنید.")
            return True
        if text == 'کد تخفیف':
            self.api.send(uid, NO_DISCOUNT_MESSAGE)
            return True
        if self.db.execute("SELECT 1 FROM shop_tracking WHERE user_id=?", (uid,)).fetchone():
            tracking = (text or '').translate(DIGITS)
            if not re.fullmatch(r'\d{4}',tracking,flags=re.ASCII):
                self.api.send(uid,"کد پیگیری باید چهار رقم باشد.")
                return True
            row = self.db.execute("SELECT status FROM shop_orders WHERE user_id=? AND tracking=?",(uid,tracking)).fetchone()
            if not row:
                self.api.send(uid,"سفارشی با این کد برای حساب شما پیدا نشد.")
                return True
            label = {'pending':'در حال انتظار تأیید','approved':'تأیید شده','rejected':'لغو شده'}[row[0]]
            self.api.send(uid,f"وضعیت سفارش {tracking}: {label}")
            with self.db: self.db.execute("DELETE FROM shop_tracking WHERE user_id=?",(uid,))
            return True
        draft = self.draft(uid)
        if not draft: return False
        stage = draft['stage']
        if stage == 'group':
            link = group_link(text or '')
            if not link:
                self.api.send(uid,"لطفاً لینک معتبر گروه سروش‌پلاس را با https://splus.ir/ ارسال کنید.")
                return True
            username = username_of(sender)
            self.update_draft(uid,group_link=link,username=username)
            if username:
                self.update_draft(uid,contact='@'+username)
                self.show_plans(uid)
            else:
                self.update_draft(uid,stage='phone')
                self.api.send(uid,"یوزنیم ندارید شماره تلفن همین حسابتان که سفارش ثبت میکنید رو بفرستید")
            return True
        if stage == 'phone':
            phone = phone_number(text or '')
            if not phone:
                self.api.send(uid,"شماره تلفن معتبر را وارد کنید؛ مثلاً با ۰۹ یا +۹۸ شروع شود.")
                return True
            self.update_draft(uid,contact=phone)
            self.show_plans(uid)
            return True
        if stage == 'coupon':
            # Legacy drafts created before discounts were disabled.
            self.update_draft(uid,coupon=0)
            self.api.send(uid, NO_DISCOUNT_MESSAGE)
            self.update_plans(uid)
            return True
        if stage == 'receipt':
            photos=msg.get('photo')
            photo_id = photos[-1].get('file_id') if isinstance(photos,list) and photos and isinstance(photos[-1],dict) else None
            mid = msg.get('message_id')
            if not isinstance(photo_id,str) or not photo_id or not isinstance(mid,int) or isinstance(mid,bool) or mid <= 0:
                self.api.send(uid,"لطفاً عکس رسید پرداخت را ارسال کنید.")
                return True
            self.submit(uid,mid,photo_id)
            return True
        return False

    def callback(self, query, uid, chat_id, mid):
        data=query.get('data','')
        if not isinstance(data,str) or not data.startswith('shop:'):
            return False
        qid=query['id']
        draft=self.draft(uid)
        def answer(text=None):
            payload={'callback_query_id':qid}
            if text: payload['text']=text
            self.api.call('answerCallbackQuery',payload)
        if data == 'shop:copy:coupon':
            answer(); self.api.send(uid, NO_DISCOUNT_MESSAGE); return True
        if data.startswith('shop:copy:tracking:') or data.startswith('shop:copy:contact:') or data.startswith('shop:copy:group:'):
            parts=data.split(':')
            if len(parts)!=4 or not parts[3].isdigit(): answer('درخواست نامعتبر است.'); return True
            order=self.order(int(parts[3])); kind=parts[2]
            allowed=order and ((kind=='tracking' and uid==order['user_id']) or (kind in ('contact','group') and self.is_owner(uid)))
            if not allowed: answer('دسترسی مجاز نیست.'); return True
            answer(); self.api.send(uid,{'tracking':order['tracking'],'contact':order['contact'],'group':order['group_link']}[kind]); return True
        if data.startswith('shop:status:'):
            parts = data.split(':')
            if not self.is_owner(uid) or len(parts) != 3 or not parts[2].isdigit():
                answer('دسترسی مجاز نیست.'); return True
            order = self.order(int(parts[2]))
            label = {'pending': 'در انتظار تأیید', 'approved': 'تأیید شده', 'rejected': 'رد شده'}.get(order['status']) if order else None
            answer('وضعیت سفارش: ' + label if label else 'سفارش پیدا نشد.'); return True
        if data.startswith('shop:approve:') or data.startswith('shop:reject:'):
            part=data.split(':')
            if not self.is_owner(uid) or len(part)!=3 or not part[2].isdigit(): answer('دسترسی مجاز نیست.'); return True
            order=self.order(int(part[2]))
            if not order: answer('سفارش پیدا نشد.'); return True
            new_status='approved' if part[1]=='approve' else 'rejected'
            with self.db:
                changed=self.db.execute("UPDATE shop_orders SET status=?,status_sent=0 WHERE id=? AND status='pending'",(new_status,order['id'])).rowcount
                self.db.execute("INSERT OR IGNORE INTO shop_owner_edits(order_id,message_id,owner_id) VALUES (?,?,?)", (order['id'],mid,chat_id))
            # Turn this very button into ✅ تأیید شده / ❌ رد شده right
            # away; the queued edit in flush() remains as a backup. The
            # final state is shown by the button itself, not by a toast.
            try:
                fresh = self.order(order['id'])
                if fresh:
                    self.update_owner_message(fresh, mid, chat_id)
            except Exception:
                pass
            answer()
            return True
        if data == 'shop:cancel':
            if not draft or mid not in (draft['plan_message'],draft['payment_message']): answer('درخواست معتبر نیست.'); return True
            answer(); self.cancel(uid); return True
        if data == 'shop:copy:card':
            if not draft or mid != draft['payment_message'] or draft['stage'] not in ('pay','receipt'): answer('درخواست معتبر نیست.'); return True
            answer(); self.api.send(uid,CARD); return True
        if data == 'shop:receipt':
            if not draft or mid != draft['payment_message'] or draft['stage'] not in ('pay','receipt'): answer('درخواست معتبر نیست.'); return True
            answer(); self.update_draft(uid,stage='receipt'); self.api.send(uid,"عکس رسید پرداخت را ارسال کنید."); return True
        if data == 'shop:coupon':
            if not draft or mid != draft['plan_message'] or draft['stage'] not in ('plan','coupon'): answer('درخواست معتبر نیست.'); return True
            answer(); self.update_draft(uid,coupon=0,stage='plan'); self.api.send(uid,NO_DISCOUNT_MESSAGE); return True
        if data.startswith('shop:plan:'):
            value=data.rsplit(':',1)[-1]
            if not draft or mid!=draft['plan_message'] or draft['stage'] not in ('plan','coupon') or not value.isdigit() or int(value) not in PLANS: answer('درخواست معتبر نیست.'); return True
            answer(); self.begin_payment(uid,int(value)); return True
        answer('درخواست نامعتبر است.'); return True
