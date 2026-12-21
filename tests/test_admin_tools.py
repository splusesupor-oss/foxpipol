import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from bot import Bot, Store, ApiError


class Api:
    def __init__(self): self.sent=[]; self.calls=[]; self.mid=100; self.fail=set()
    def send(self,uid,text,rows=None): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
    def send_inline(self,uid,text,markup): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
    def call(self,method,payload,**kwargs):
        self.calls.append((method,dict(payload)))
        if method=='copyMessage' and payload['chat_id'] in self.fail: raise ApiError('blocked',code=403)
        return {'message_id':9} if method=='copyMessage' else True


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.path=Path(self.temp.name)/'db'
        self.store=Store(self.path); self.api=Api(); self.bot=Bot(self.api,self.store,999,'owner','support'); self.mid=0
    def tearDown(self): self.store.db.close(); self.temp.cleanup()
    def message(self,uid,text=None,username=None,first=None,**extra):
        self.mid+=1; sender={'id':uid}
        if username is not None: sender['username']=username
        if first is not None: sender['first_name']=first
        m={'chat':{'id':uid,'type':'private'},'from':sender,'message_id':self.mid,**extra}
        if text is not None:m['text']=text
        self.bot.handle({'message':m})
        return self.mid
    def callback(self,uid,mid,data):
        self.bot.handle({'callback_query':{'id':'query','from':{'id':uid},'message':{'message_id':mid,'chat':{'id':uid,'type':'private'}},'data':data}})
    def test_members_privacy_and_fallback(self):
        self.message(11,'/start',username='foxname',first='secret name')
        self.message(12,'/start',first='نام نمایشی')
        self.message(999,'دیدن اعضا',first='مالک')
        output=self.api.sent[-1][1]
        self.assertIn('@foxname',output); self.assertNotIn('secret name',output)
        self.assertIn('نام نمایشی',output); self.assertNotIn('11',output); self.assertNotIn('12',output)
        self.message(13,'دیدن اعضا')
        self.assertNotIn('اعضای ربات:',self.api.sent[-1][1])
    def test_all_preview_confirm_and_duplicate_click(self):
        self.message(11,'/start',username='abc'); self.message(12,'/start',first='بی نام')
        self.message(999,'اطلاع رسانی')
        source=self.message(999,photo=[{'file_id':'photo'}],caption='hello')
        prompt=self.api.mid
        self.callback(11,prompt,'notify:all')
        self.assertEqual(self.bot.admin_tools.draft()[0],'count')
        self.callback(999,prompt,'notify:all')
        self.assertEqual(self.bot.admin_tools.draft()[0],'confirm')
        self.assertTrue(any(m=='copyMessage' and p['message_id']==source for m,p in self.api.calls))
        confirm=self.api.mid
        self.callback(999,confirm,'notify:send')
        self.callback(999,confirm,'notify:send')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM notify_jobs').fetchone()[0],1)
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM notify_targets WHERE state='sent'").fetchone()[0],3)
        self.assertIn('3 ارسال موفق',self.api.sent[-1][1])
    def test_count_skips_failed_targets_to_meet_success_goal_and_restart(self):
        for uid in (11,12,13): self.message(uid,'/start')
        self.message(999,'اطلاع رسانی'); self.message(999,'hello')
        self.message(999,'۲'); confirm=self.api.mid
        self.callback(999,confirm,'notify:send')
        self.api.fail.add(11)
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush(batch=1)
        self.store.db.close(); self.store=Store(self.path); self.bot=Bot(self.api,self.store,999,'owner','support')
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush()
        self.assertIn('2 ارسال موفق از هدف 2؛ 1 ناموفق',self.api.sent[-1][1])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM notify_targets WHERE state='sent'").fetchone()[0],2)
    def test_stale_and_cancel_do_not_send(self):
        self.message(999,'اطلاع رسانی'); self.message(999,'متن')
        prompt=self.api.mid; self.callback(999,prompt+1,'notify:all')
        self.assertEqual(self.bot.admin_tools.draft()[0],'count')
        self.callback(999,prompt,'notify:cancel')
        self.assertIsNone(self.bot.admin_tools.draft())
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM notify_jobs').fetchone()[0],0)
    def test_old_users_migrated_without_leaking_id_and_later_updated(self):
        self.store.state(777,None)
        self.bot=Bot(self.api,self.store,999,'owner','support')
        self.message(999,'دیدن اعضا')
        self.assertIn('نام ثبت نشده',self.api.sent[-1][1]); self.assertNotIn('777',self.api.sent[-1][1])
        self.message(777,'/start',first='نام جدید')
        self.message(999,'دیدن اعضا'); self.assertIn('نام جدید',self.api.sent[-1][1])
    def test_rate_limit_waits_and_retries_without_counting_failure(self):
        self.message(11,'/start'); self.message(999,'اطلاع رسانی'); self.message(999,'hello'); self.message(999,'1')
        self.callback(999,self.api.mid,'notify:send')
        original=self.api.call
        attempts=[]
        def limited(method,payload,**kwargs):
            if method=='copyMessage' and payload['chat_id']==11 and not attempts:
                attempts.append(True); raise ApiError('rate',code=429,retry_after=30)
            return original(method,payload,**kwargs)
        self.api.call=limited
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush()
        self.assertEqual(self.store.db.execute("SELECT state FROM notify_targets WHERE user_id=11").fetchone()[0],'pending')
        self.assertGreater(self.store.db.execute('SELECT next_attempt FROM notify_jobs').fetchone()[0],0)
        self.bot.admin_tools.flush()
        self.assertEqual(self.store.db.execute("SELECT state FROM notify_targets WHERE user_id=11").fetchone()[0],'pending')
        with self.store.db: self.store.db.execute('UPDATE notify_jobs SET next_attempt=0')
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush()
        self.assertEqual(self.store.db.execute("SELECT state FROM notify_targets WHERE user_id=11").fetchone()[0],'sent')

    def test_uncertain_send_not_repeated_after_restart(self):
        self.message(11,'/start'); self.message(999,'اطلاع رسانی'); self.message(999,'hello'); self.message(999,'1')
        self.callback(999,self.api.mid,'notify:send')
        jid=self.store.db.execute('SELECT id FROM notify_jobs').fetchone()[0]
        with self.store.db: self.store.db.execute("UPDATE notify_targets SET state='sending' WHERE job_id=? AND user_id=11",(jid,))
        self.store.db.close(); self.store=Store(self.path); self.bot=Bot(self.api,self.store,999,'owner','support')
        with patch('admin_tools.time.sleep'): self.bot.admin_tools.flush()
        self.assertFalse(any(m=='copyMessage' and p['chat_id']==11 for m,p in self.api.calls))
        self.assertIn('نامشخص',self.api.sent[-1][1])

    def test_owner_by_username_sees_admin_and_orders(self):
        # The numeric OWNER_ID may be stale; the real owner proves ownership by
        # messaging the bot from the account whose username matches OWNER_USERNAME.
        self.message(555,'/admin',username='owner')
        self.assertTrue(any('پنل مالک' in t for _,t in self.api.sent))
        self.assertIn(555,self.bot.admin_tools.owners())
        self.message(555,'دیدن اعضا',username='owner')
        self.assertTrue(any('اعضای ربات' in t or 'عضوی ثبت نشده' in t for _,t in self.api.sent))
        self.message(555,'اطلاع رسانی',username='owner')
        self.assertTrue(any('پیام اطلاع‌رسانی' in t for _,t in self.api.sent))
        self.message(556,'/admin',username='other')
        self.assertIn((556,'این بخش فقط برای مالک ربات است.'),self.api.sent)
        self.message(556,'دیدن اعضا',username='other')
        self.assertNotIn(556,self.bot.admin_tools.owners())

    def test_order_is_delivered_to_every_known_owner(self):
        class OnlySecond:
            def __init__(self):
                self.sent=[]; self.mid=5
            def send(self,uid,text,rows=None): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def send_inline(self,uid,text,markup): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def send_picture(self,uid,text,markup,**kwargs):
                if uid==999: raise ApiError('forbidden',code=403)
                self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def call(self,method,payload,**kwargs): return {'message_id':9} if method=='copyMessage' else True
        self.bot=Bot(OnlySecond(),self.store,999,'osine1','support')
        self.bot.admin_tools.add_owner(777,'test')
        order={'id':1,'tracking':'1234','user_id':11,'username':'u','contact':'@u','group_link':'https://splus.ir/x',
               'days':30,'amount':120000,'coupon':None,'receipt_file_id':'f','created_at':0,
               'status':'pending','customer_sent':1,'owner_sent':0,'status_sent':0}
        self.bot.shop.send_owner_order(order)
        self.assertIn(777,[u for u,_ in self.bot.api.sent])
        row=self.store.db.execute('SELECT owner_sent FROM shop_orders WHERE id=1').fetchone()
        self.assertEqual(row,None)

    def test_support_username_is_owner_and_can_add_owners(self):
        self.message(600,'/admin',username='support_fox')
        self.assertTrue(any('پنل مالک' in t for _,t in self.api.sent))
        self.assertIn(600,self.bot.admin_tools.owners())
        self.message(600,'لیست مالکان',username='support_fox')
        self.assertIn('70355588' if False else str(self.bot.owner_id),self.api.sent[-1][1])
        self.message(600,'کد تأیید',username='support_fox')
        code=self.api.sent[-1][1].split('/bind ')[1].split()[0]
        # the second account is not an owner until it redeems the code
        self.message(601,'/bind '+'000000',username='newfox')
        self.assertIn('نامعتبر',self.api.sent[-1][1])
        self.assertNotIn(601,self.bot.admin_tools.owners())
        self.message(601,'/bind '+code,username='newfox')
        self.assertIn(601,self.bot.admin_tools.owners())
        self.message(601,'/admin',username='newfox')
        self.assertTrue(any('پنل مالک' in t for _,t in self.api.sent))
        self.message(601,'حذف مالک',username='newfox')
        self.assertNotIn(601,self.bot.admin_tools.owners())

    def test_id_command_and_confirm_by_username(self):
        self.message(999,'/admin')  # register the configured owner id
        self.message(700,'/id',first='کاربر')
        self.assertIn('700',self.api.sent[-1][1])
        self.message(701,'/start',username='foxpay')
        self.message(999,'تایید مالک foxpay')
        self.assertIn(701,self.bot.admin_tools.owners())
        self.message(999,'تایید مالک unknown_user')
        self.assertIn('ثبت نشده',self.api.sent[-1][1])

    def test_stale_owner_id_never_blocks_reachable_owner(self):
        class Api400:
            def __init__(self):
                self.sent=[]; self.mid=50
            def send(self,uid,text,rows=None): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def send_inline(self,uid,text,markup): self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def send_picture(self,uid,text,markup,**kwargs):
                if uid==999: raise ApiError('chat not found',code=400)
                self.sent.append((uid,text)); self.mid+=1; return {'message_id':self.mid}
            def call(self,method,payload,**kwargs): return {'message_id':9} if method=='copyMessage' else True
        self.bot=Bot(Api400(),self.store,999,'osine1','support')
        self.bot.admin_tools.add_owner(999,'OWNER_ID')
        # the configured owner id is unreachable, the real owner did start the bot
        with self.store.db:
            self.store.db.execute("INSERT INTO members(user_id,username) VALUES (888,'support_fox')")
        self.bot.admin_tools.add_owner(888,'@support_fox')
        order={'id':1,'tracking':'1234','user_id':11,'username':'u','contact':'@u','group_link':'https://splus.ir/x',
               'days':30,'amount':120000,'coupon':None,'receipt_file_id':'f','created_at':0,
               'status':'pending','customer_sent':1,'owner_sent':0,'status_sent':0}
        self.bot.shop.send_owner_order(order)
        self.assertIn(888,[u for u,_ in self.bot.api.sent])
        self.assertTrue(any('OWNER_ID' in t and u==888 for u,t in self.bot.api.sent))
        # the unreachable id is skipped when picking owners
        self.assertEqual(self.bot.admin_tools.usable_owners(),[888])

    def test_ownerid_command_rewrites_env(self):
        import tempfile as _t
        from pathlib import Path as _p
        with _t.TemporaryDirectory() as tmp:
            self.bot.root = _p(tmp)
            (_p(tmp)/'.env').write_text('BOT_TOKEN=x\nOWNER_ID=71465693\nOWNER_USERNAME=osine1\n', encoding='utf-8')
            self.message(999,'/ownerid 70355588')
            text=(_p(tmp)/'.env').read_text(encoding='utf-8')
            self.assertIn('OWNER_ID=70355588',text)
            self.assertNotIn('71465693',text)
            self.assertIn('BOT_TOKEN=x',text)

if __name__=='__main__': unittest.main()
