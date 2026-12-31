"""Owner-only member directory and resumable notification broadcasts."""
import html
import os
import re
import secrets
import time

from shop import DIGITS, inline, ShopError


class AdminTools:
    def __init__(self, bot):
        self.bot, self.api, self.db = bot, bot.api, bot.store.db
        self.owner = bot.owner_id
        names = getattr(bot, 'owner_usernames', None) or [getattr(bot, 'owner_username', '') or '']
        self.owner_usernames = {n.strip().lstrip('@').lower() for n in names if n and n.strip().lstrip('@')}
        self.owner_username = getattr(bot, 'owner_username', '') or ''
        # The single global owner every owner-bound path routes to
        # (default @support_fox; override with GLOBAL_OWNER_USERNAME).
        self.global_owner_username = (os.environ.get("GLOBAL_OWNER_USERNAME", "support_fox") or "support_fox").strip().lstrip("@").lower()
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS members (
                user_id INTEGER PRIMARY KEY, username TEXT, display_name TEXT
            );
            CREATE TABLE IF NOT EXISTS notify_draft (
                owner_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, source_message INTEGER,
                prompt_message INTEGER, target INTEGER
            );
            CREATE TABLE IF NOT EXISTS notify_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
                source_message INTEGER NOT NULL, target INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'active', reported INTEGER NOT NULL DEFAULT 0,
                next_attempt INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS notify_targets (
                job_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(job_id,user_id)
            );
            CREATE INDEX IF NOT EXISTS notify_target_state ON notify_targets(job_id,state,user_id);
            INSERT OR IGNORE INTO members(user_id,username)
                SELECT user_id,username FROM shop_orders WHERE username IS NOT NULL ORDER BY id DESC;
            INSERT OR IGNORE INTO members(user_id,username)
                SELECT user_id,username FROM shop_drafts WHERE username IS NOT NULL;
            INSERT OR IGNORE INTO members(user_id) SELECT user_id FROM users;
            INSERT OR IGNORE INTO members(user_id) SELECT user_id FROM rules_pending;
            INSERT OR IGNORE INTO members(user_id) SELECT user_id FROM rules_acceptances;
            INSERT OR IGNORE INTO members(user_id) SELECT user_id FROM shop_drafts;
            INSERT OR IGNORE INTO members(user_id) SELECT user_id FROM shop_orders;
        ''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(notify_jobs)')}
        if 'next_attempt' not in columns:
            self.db.execute('ALTER TABLE notify_jobs ADD COLUMN next_attempt INTEGER NOT NULL DEFAULT 0')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS owner_ids (owner_id INTEGER PRIMARY KEY, label TEXT);
            CREATE TABLE IF NOT EXISTS bind_codes (
                code TEXT PRIMARY KEY, created_by INTEGER NOT NULL, expires INTEGER NOT NULL
            );
        ''')
        # If the process died during a send, do not risk delivering it twice.
        with self.db:
            self.db.execute("UPDATE notify_targets SET state='unknown' WHERE state='sending'")

    def owners(self):
        rows = self.db.execute('SELECT owner_id FROM owner_ids ORDER BY owner_id').fetchall()
        return [r[0] for r in rows]

    def add_owner(self, uid, label=''):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO owner_ids(owner_id,label) VALUES (?,?)', (uid, label))

    def is_owner(self, uid, sender=None):
        if uid == self.owner or uid in self.owners():
            return True
        if sender is not None and self.remember_owner(sender):
            return True
        return False

    def bind(self, code, uid):
        """Bind the unverified sender who sent /bind <code> to the owner list."""
        row = self.db.execute('SELECT created_by,expires FROM bind_codes WHERE code=?', (code,)).fetchone()
        if not row or row[1] < int(time.time()):
            return False
        with self.db:
            self.db.execute('DELETE FROM bind_codes WHERE code=?', (code,))
        self.add_owner(uid, 'bind')
        return True

    def remember_owner(self, sender):
        """Keep every id that successfully passed an owner-only check."""
        if sender.get('id') == self.owner:
            self.add_owner(self.owner, 'OWNER_ID')
            return False
        username = sender.get('username')
        username = username.strip().lstrip('@') if isinstance(username, str) else ''
        if username and username.lower() in self.owner_usernames:
            self.add_owner(sender['id'], '@' + username)
            self.api.send(sender['id'], 'این شناسه به‌عنوان مالک اضافه شد و از این پس سفارش‌ها و پیام‌های مالک برای شما هم ارسال می‌شود.')
            return True
        return False

    def reachable(self, uid):
        """An id is usable only if that account has already talked to the bot."""
        return bool(self.db.execute('SELECT 1 FROM members WHERE user_id=?', (uid,)).fetchone())

    def global_owner_id(self):
        """Numeric id of the single global owner (@support_fox), if known.

        Resolution order: an owner_ids row labelled with the global
        username, then a members row carrying that username (recorded on
        any message from that account). Returns None until that account
        has been seen by this instance; callers then fall back to every
        known owner id instead of dropping the message.
        """
        name = self.global_owner_username
        if not name:
            return None
        row = self.db.execute(
            "SELECT owner_id FROM owner_ids WHERE lower(label) IN (?,?) ORDER BY owner_id LIMIT 1",
            ('@' + name, name)).fetchone()
        if row:
            return row[0]
        row = self.db.execute(
            "SELECT user_id FROM members WHERE lower(username)=? ORDER BY user_id LIMIT 1",
            (name,)).fetchone()
        return row[0] if row else None

    def usable_owners(self, primary=None):
        """Owner ids that can actually receive a private message, in priority order."""
        return [uid for uid in self.owner_recipients(primary) if self.reachable(uid)]

    def owner_recipients(self, primary=None):
        # Single global owner: once @support_fox is known, every
        # owner-bound path (orders, alerts, status notices) goes there.
        global_id = self.global_owner_id()
        if global_id is not None:
            return [global_id]
        ids = []
        for uid in [self.owner, primary, *self.owners()]:
            if type(uid) is int and uid > 0 and uid not in ids:
                ids.append(uid)
        return ids

    def record(self, sender):
        uid = sender['id']
        username = sender.get('username')
        username = username.strip().lstrip('@') if isinstance(username, str) else ''
        if not re.fullmatch(r'[A-Za-z0-9_]{1,64}', username): username = None
        names = [sender.get('first_name'), sender.get('last_name')]
        display = ' '.join(''.join(ch for ch in x if ch.isprintable()).strip() for x in names if isinstance(x, str)).strip()[:120] or None
        with self.db:
            self.db.execute('''INSERT INTO members(user_id,username,display_name) VALUES (?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                display_name=COALESCE(excluded.display_name,members.display_name)''', (uid,username,display))

    def list_members(self, uid=None):
        uid = self.owner if uid is None else uid
        rows = self.db.execute('SELECT username,display_name FROM members ORDER BY user_id').fetchall()
        if not rows:
            self.api.send(uid, 'هنوز عضوی ثبت نشده است.')
            return
        lines = [f'اعضای ربات: {len(rows)} نفر']
        for i,(username,name) in enumerate(rows,1):
            label = '@'+username if username else (name or 'نام ثبت نشده')
            line = f'{i}. {label}'
            if sum(len(html.escape(x, quote=False))+1 for x in lines)+len(html.escape(line, quote=False))>3000:
                self.api.send(uid,'\n'.join(lines)); lines=['ادامه اعضا:']
            lines.append(line)
        self.api.send(uid,'\n'.join(lines))

    def draft(self, uid=None):
        uid = self.owner if uid is None else uid
        return self.db.execute('SELECT stage,source_message,prompt_message,target FROM notify_draft WHERE owner_id=?',(uid,)).fetchone()

    def cancel(self, uid=None):
        uid = self.owner if uid is None else uid
        with self.db: self.db.execute('DELETE FROM notify_draft WHERE owner_id=?',(uid,))

    def start(self, uid=None):
        uid = self.owner if uid is None else uid
        if self.db.execute("SELECT 1 FROM notify_jobs WHERE state='active' LIMIT 1").fetchone():
            self.api.send(uid,'یک اطلاع‌رسانی در حال ارسال است؛ پس از پایان دوباره تلاش کنید.')
            return
        with self.db:
            self.db.execute("INSERT INTO notify_draft(owner_id,stage) VALUES (?, 'message') ON CONFLICT(owner_id) DO UPDATE SET stage='message', source_message=NULL,prompt_message=NULL,target=NULL",(uid,))
        self.api.send(uid,'پیام اطلاع‌رسانی را بفرستید؛ متن یا رسانه پذیرفته می‌شود. برای لغو «انصراف» را بفرستید.')

    def owner_alert(self, text, primary=None):
        """Send to every known owner id; True when at least one send worked."""
        delivered = False
        for uid in self.owner_recipients(primary):
            try:
                self.api.send(uid, text)
                delivered = True
            except Exception:
                continue
        return delivered

    def count_prompt(self, uid=None):
        uid = self.owner if uid is None else uid
        total = self.db.execute('SELECT COUNT(*) FROM members').fetchone()[0]
        result = self.api.send_inline(uid,f'به چند نفر ارسال شود؟ عدد را بفرستید یا همه اعضا را انتخاب کنید. اعضای فعلی: {total}',inline([[('همه اعضا','notify:all'),('لغو','notify:cancel')]]))
        mid = result.get('message_id') if isinstance(result,dict) else None
        if type(mid) is not int or mid <= 0: raise ShopError('شناسه پیام اطلاع‌رسانی دریافت نشد.')
        with self.db: self.db.execute("UPDATE notify_draft SET stage='count',prompt_message=? WHERE owner_id=?",(mid,uid))

    def confirm_prompt(self, target, uid=None):
        uid = self.owner if uid is None else uid
        row=self.draft(uid)
        if not row or row[0]!='count': return
        total=self.db.execute('SELECT COUNT(*) FROM members').fetchone()[0]
        target=min(target,total)
        if target < 1:
            self.cancel(uid); self.api.send(uid,'هنوز عضوی برای اطلاع‌رسانی وجود ندارد.'); return
        self.api.send(uid,'پیش‌نمایش پیام:')
        self.api.call('copyMessage',{'chat_id':uid,'from_chat_id':uid,'message_id':row[1]})
        result=self.api.send_inline(uid,f'این پیام برای {target} نفر ارسال شود؟',inline([[('تأیید ارسال','notify:send'),('لغو','notify:cancel')]]))
        mid=result.get('message_id') if isinstance(result,dict) else None
        if type(mid) is not int or mid<=0: raise ShopError('شناسه پیام تأیید دریافت نشد.')
        with self.db: self.db.execute("UPDATE notify_draft SET stage='confirm',prompt_message=?,target=? WHERE owner_id=?",(mid,target,uid))

    def new_code(self, uid):
        code = f'{secrets.randbelow(900000)+100000}'
        with self.db:
            self.db.execute('DELETE FROM bind_codes WHERE expires<?', (int(time.time()),))
            self.db.execute('INSERT OR REPLACE INTO bind_codes(code,created_by,expires) VALUES (?,?,?)',
                            (code, uid, int(time.time()) + 900))
        return code

    def list_owners(self, uid):
        rows = self.db.execute('SELECT owner_id,label FROM owner_ids ORDER BY owner_id').fetchall()
        lines = [f'شناسه اصلی (OWNER_ID): {self.owner}']
        lines += [f'{oid}' + (f' ({label})' if label else '') for oid, label in rows if oid != self.owner]
        lines.append('یوزرنیم‌های مالک: ' + ', '.join('@' + n for n in sorted(self.owner_usernames)) if self.owner_usernames else 'یوزرنیم مالک ثبت نشده است.')
        self.api.send(uid, '\n'.join(lines))

    def handle_message(self, message):
        sender = message.get('from') or {}
        uid = sender.get('id')
        text = message.get('text')
        text = text.strip() if isinstance(text,str) else ''
        if not self.is_owner(uid, sender):
            if text in ('/id', 'آیدی من', '/whoami'):
                self.api.send(uid, f'شناسه عددی شما: {uid}')
                return True
            if text.lower().startswith('/bind '):
                code = text.split(None, 1)[1].strip()
                if self.bind(code, uid):
                    self.api.send(uid, 'این شناسه به‌عنوان مالک ثبت شد؛ از این پس پنل، اعضا، اطلاع‌رسانی و سفارش‌ها را دریافت می‌کنید.')
                else:
                    self.api.send(uid, 'کد تأیید نامعتبر یا منقضی است.')
                return True
            return False
        if text in ('دیدن اعضا','اعضا'):
            self.cancel(uid); self.list_members(uid); return True
        if text in ('اطلاع رسانی','اطلاع‌رسانی'):
            self.start(uid); return True
        if text.startswith('/ownerid '):
            value = (re.findall(r'\S+', text.translate(DIGITS)) or [''])[-1]
            if not value.isdigit() or int(value) <= 0:
                self.api.send(uid, 'شناسه عددی معتبر بفرستید؛ نمونه: /ownerid 70355588'); return True
            env = (self.bot.root / '.env')
            try:
                lines = env.read_text(encoding='utf-8').splitlines() if env.exists() else []
                lines = [l for l in lines if not (not l.lstrip().startswith('#') and '=' in l and l.split('=', 1)[0].strip() == 'OWNER_ID')]
                lines.append('OWNER_ID=' + value)
                env.write_text('\n'.join(lines).strip() + '\n', encoding='utf-8')
            except OSError:
                self.api.send(uid, 'فایل .env قابل نوشتن نیست؛ مقدار OWNER_ID را دستی اصلاح کنید.'); return True
            self.add_owner(int(value), 'OWNER_ID')
            self.api.send(uid, f'OWNER_ID در .env روی {value} ذخیره شد؛ برای اعمال کامل ربات را یک بار ریاستارت کنید.')
            return True
        if text == 'لیست مالکان':
            self.list_owners(uid); return True
        if text.startswith('کد تأیید'):
            self.api.send(uid, 'برای افزودن مالک جدید، حسابی که باید مالک شود در پیوی ربات این دستور را بفرستد:\n'
                               f'/bind {self.new_code(uid)}\nکد تا ۱۵ دقیقه معتبر است.')
            return True
        if text.startswith('افزودن مالک'):
            value = (re.findall(r'\S+', text.translate(DIGITS)) or [''])[-1]
            if not value.isascii() or not value.isdigit() or int(value) <= 0:
                self.api.send(uid, 'شناسه عددی را بفرستید؛ نمونه: افزودن مالک 1234567'); return True
            self.add_owner(int(value), 'manual')
            self.api.send(uid, f'شناسه {int(value)} به فهرست مالکان اضافه شد.'); return True
        if text.startswith(('تایید مالک','تأیید مالک')):
            match = re.fullmatch(r'(?:تایید|تأیید)\s+مالک\s+@?(\S+)', text)
            name = match.group(1) if match else ''
            row = self.db.execute('SELECT user_id FROM members WHERE username=? COLLATE NOCASE', (name,)).fetchone()
            if not name or not row:
                self.api.send(uid, 'این یوزرنیم در اعضای ربات ثبت نشده است؛ آن حساب اول باید در پیوی ربات /start بزند.')
                return True
            self.add_owner(row[0], '@' + name.lower())
            self.api.send(uid, f'شناسه {row[0]} (@{name}) به فهرست مالکان اضافه شد.'); return True
        if text == 'حذف مالک':
            if uid == self.owner:
                self.api.send(uid,'شناسه اصلی OWNER_ID از تنظیمات .env حذف نمی‌شود؛ برای حذف بقیه بفرستید: حذف مالک 1234567')
            else:
                with self.db: self.db.execute('DELETE FROM owner_ids WHERE owner_id=?',(uid,))
                self.api.send(uid,'این شناسه از فهرست مالکان حذف شد.')
            return True
        if text.startswith('حذف مالک'):
            value = (re.findall(r'\S+', text.translate(DIGITS)) or [''])[-1]
            if not value.isdigit() or int(value) == self.owner:
                self.api.send(uid, 'شناسه عددی معتبر بفرستید؛ شناسه اصلی OWNER_ID حذف نمی‌شود.'); return True
            with self.db: self.db.execute('DELETE FROM owner_ids WHERE owner_id=?',(int(value),))
            self.api.send(uid, 'شناسه از فهرست مالکان حذف شد.'); return True
        row=self.draft(uid)
        if not row: return False
        if text in ('انصراف','لغو','/cancel','/start','منوی اصلی','منو','/admin'):
            self.cancel(uid); self.api.send(uid,'اطلاع‌رسانی لغو شد.'); return True
        if row[0]=='message':
            mid=message.get('message_id')
            if type(mid) is not int or mid <= 0 or not (text or any(message.get(k) for k in ('photo','video','document','audio','voice','sticker','animation'))):
                self.api.send(uid,'لطفاً یک متن یا رسانه معتبر بفرستید.'); return True
            with self.db: self.db.execute("UPDATE notify_draft SET source_message=? WHERE owner_id=?",(mid,uid))
            self.count_prompt(uid); return True
        if row[0]=='count':
            n=text.translate(DIGITS)
            if not n.isascii() or not n.isdigit() or len(n)>9 or int(n)<1:
                self.api.send(uid,'عدد صحیح بزرگ‌تر از صفر بفرستید یا همه اعضا را انتخاب کنید.'); return True
            self.confirm_prompt(int(n),uid); return True
        self.api.send(uid,'برای ارسال یا لغو از دکمه‌های پیش‌نمایش استفاده کنید.')
        return True

    def callback(self, query, uid, mid):
        data=query.get('data',''); row=self.draft(uid) if (uid==self.owner or uid in self.owners()) else None
        def answer(text): self.api.call('answerCallbackQuery',{'callback_query_id':query['id'],'text':text})
        if not row or row[2]!=mid or data not in ('notify:all','notify:cancel','notify:send'):
            answer('دسترسی مجاز نیست یا درخواست منقضی شده است.'); return
        if data=='notify:cancel':
            self.cancel(uid); answer('لغو شد.'); self.api.send(uid,'اطلاع‌رسانی لغو شد.'); return
        if data=='notify:all' and row[0]=='count':
            answer('همه اعضا انتخاب شدند.'); self.confirm_prompt(self.db.execute('SELECT COUNT(*) FROM members').fetchone()[0],uid); return
        if data=='notify:send' and row[0]=='confirm':
            with self.db:
                cur=self.db.execute('INSERT INTO notify_jobs(owner_id,source_message,target) VALUES (?,?,?)',(uid,row[1],row[3]))
                self.db.execute('INSERT INTO notify_targets(job_id,user_id) SELECT ?,user_id FROM members ORDER BY user_id',(cur.lastrowid,))
                self.db.execute('DELETE FROM notify_draft WHERE owner_id=?',(uid,))
            answer('ارسال آغاز شد.'); self.api.send(uid,'ارسال اطلاع‌رسانی آغاز شد.'); return
        answer('این دکمه دیگر معتبر نیست.')

    def flush(self, batch=10):
        job=self.db.execute("SELECT id,owner_id,source_message,target FROM notify_jobs WHERE state='active' AND next_attempt<=? ORDER BY id LIMIT 1",(int(time.time()),)).fetchone()
        if job:
            jid,owner,source,target=job
            for _ in range(batch):
                ok=self.db.execute("SELECT COUNT(*) FROM notify_targets WHERE job_id=? AND state='sent'",(jid,)).fetchone()[0]
                row=self.db.execute("SELECT user_id FROM notify_targets WHERE job_id=? AND state='pending' ORDER BY user_id LIMIT 1",(jid,)).fetchone()
                if ok>=target or not row:
                    with self.db: self.db.execute("UPDATE notify_jobs SET state='done' WHERE id=?",(jid,))
                    break
                uid=row[0]
                with self.db: self.db.execute("UPDATE notify_targets SET state='sending' WHERE job_id=? AND user_id=?",(jid,uid))
                try:
                    self.api.call('copyMessage',{'chat_id':uid,'from_chat_id':owner,'message_id':source})
                    outcome='sent'
                except Exception as error:
                    if getattr(error, 'code', None) == 429:
                        delay = max(1, min(int(getattr(error, 'retry_after', 5)), 300))
                        with self.db:
                            self.db.execute("UPDATE notify_targets SET state='pending' WHERE job_id=? AND user_id=?",(jid,uid))
                            self.db.execute("UPDATE notify_jobs SET next_attempt=? WHERE id=?",(int(time.time())+delay,jid))
                        break
                    # A network error can occur after the server accepted a copy.
                    # Record uncertainty instead of asserting that delivery failed.
                    outcome='failed' if type(getattr(error, 'code', None)) is int else 'unknown'
                with self.db: self.db.execute('UPDATE notify_targets SET state=? WHERE job_id=? AND user_id=?',(outcome,jid,uid))
                time.sleep(0.05)
        jobs=self.db.execute("SELECT id,owner_id,target FROM notify_jobs WHERE state='done' AND reported=0 ORDER BY id LIMIT 10").fetchall()
        for jid,owner,target in jobs:
            counts=dict(self.db.execute('SELECT state,COUNT(*) FROM notify_targets WHERE job_id=? GROUP BY state',(jid,)).fetchall())
            text=f"نتیجه اطلاع‌رسانی: {counts.get('sent',0)} ارسال موفق از هدف {target}؛ {counts.get('failed',0)} ناموفق."
            if counts.get('unknown'): text+=f"\nوضعیت {counts['unknown']} ارسال به‌علت قطع برنامه نامشخص است."
            try:
                self.api.send(owner,text)
                with self.db: self.db.execute('UPDATE notify_jobs SET reported=1 WHERE id=?',(jid,))
            except Exception:
                pass

    def active(self):
        return self.db.execute("SELECT 1 FROM notify_jobs WHERE state='active' LIMIT 1").fetchone() is not None
