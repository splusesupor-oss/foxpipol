import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import Bot, Store
from shop import CUSTOMER_FAILURE_MESSAGE, NO_DISCOUNT_MESSAGE, PLANS, group_link, phone_number


class MockApi:
    def __init__(self):
        self.sent=[]; self.calls=[]; self.next_id=100; self.fail_owner=False; self.fail_edit=False
    def send(self, chat_id, text, *args):
        self.sent.append(('text',chat_id,text,None)); self.next_id+=1
        return {'message_id':self.next_id}
    def send_inline(self, chat_id, text, markup):
        self.sent.append(('inline',chat_id,text,markup)); self.next_id+=1
        return {'message_id':self.next_id}
    def edit_inline(self, chat_id, mid, text, markup):
        self.sent.append(('edit',chat_id,text,markup)); return {'message_id':mid}
    def edit_picture_caption(self, chat_id, mid, text, markup):
        if self.fail_edit: raise RuntimeError('offline')
        self.sent.append(('edit_photo',chat_id,text,(mid,markup)))
        return {'message_id':mid}
    def send_picture(self, chat_id, text, markup, **kwargs):
        if self.fail_owner and chat_id==999: raise RuntimeError('offline')
        self.sent.append(('photo',chat_id,text,(markup,kwargs))); self.next_id+=1
        return {'message_id':self.next_id}
    def send_purchase_rules(self, chat_id):
        self.next_id+=1; return {'message_id':self.next_id}
    def call(self, method, payload, **kwargs):
        self.calls.append((method,payload)); return True


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.store=Store(Path(self.temp.name)/'db.sqlite3')
        self.api=MockApi(); self.bot=Bot(self.api,self.store,999,'owner','support'); self.nextmsg=500
    def tearDown(self):
        self.store.db.close(); self.temp.cleanup()
    def message(self,uid,text=None,*,username=None,photo=None):
        self.nextmsg+=1
        message={'chat':{'id':uid,'type':'private'},'from':{'id':uid},'message_id':self.nextmsg}
        if username is not None: message['from']['username']=username
        if text is not None: message['text']=text
        if photo is not None: message['photo']=[{'file_id':photo}]
        self.bot.handle({'message':message})
        return message
    def cb(self,uid,mid,data):
        self.bot.handle({'callback_query':{'id':'q123','from':{'id':uid},'data':data,'message':{'message_id':mid,'chat':{'id':uid,'type':'private'}}}})
    def prepare(self,uid=111,username='buyer'):
        self.message(uid,'خرید ربات',username=username)
        self.cb(uid,self.api.next_id,'rules:accept:v1')
        self.message(uid,'https://splus.ir/example_group',username=username)
        if not username: self.message(uid,'۰۹۱۲۱۲۳۴۵۶۷')
        return self.bot.shop.draft(uid)['plan_message']
    def discount(self,uid,planmid,username='buyer'):
        # Discounts are disabled: clicking the coupon button only
        # informs the user that no discount code is currently available.
        self.cb(uid,planmid,'shop:coupon')
        self.assertEqual(self.api.sent[-1][2],NO_DISCOUNT_MESSAGE)
        self.assertEqual(self.bot.shop.draft(uid)['stage'],'plan')
        self.assertFalse(self.bot.shop.draft(uid)['coupon'])
    def receipt(self,uid,planmid,days,username='buyer'):
        self.cb(uid,planmid,f'shop:plan:{days}')
        draft=self.bot.shop.draft(uid); self.assertEqual(draft['stage'],'pay')
        self.cb(uid,draft['payment_message'],'shop:receipt')
        return self.message(uid,username=username,photo='valid-photo-id')
    def test_end_to_end_receipt_owner_approval_and_tracking(self):
        pm=self.prepare()
        self.discount(111,pm)
        shown=[a for a in self.api.sent if a[0]=='inline' and a[1]==111][-1]
        for expected in ('5 روزه » 15,000','10 روزه » 30,000','15 روزه » 40,000','20 روزه » 55,000','30 روزه » 88,000','37 روزه » 100,000','40 روزه » 130,000'):
            self.assertIn(expected,shown[2])
        self.assertEqual(len(shown[3]['inline_keyboard']),9)
        receipt=self.receipt(111,pm,30)
        order=self.bot.shop.order(1)
        self.assertEqual((order['days'],order['amount'],order['coupon'],order['status']),(30,88000,None,'pending'))
        self.assertRegex(order['tracking'],r'^\d{4}$')
        self.bot.shop.flush()
        customer=[a for a in self.api.sent if a[0]=='inline' and a[1]==111 and 'سفارش شما ثبت شد' in a[2]]
        owner=[a for a in self.api.sent if a[0]=='photo' and a[1]==999]
        self.assertEqual(len(customer),1);self.assertEqual(len(owner),1)
        self.assertEqual(owner[0][3][1]['photo_id'],'valid-photo-id')
        self.assertEqual(len(owner[0][3][0]['inline_keyboard']),2)
        self.bot.handle({'message':receipt}); self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_orders').fetchone()[0],1)
        self.cb(111,777,'shop:approve:1'); self.assertEqual(self.bot.shop.order(1)['status'],'pending')
        self.cb(999,777,'shop:approve:1'); self.assertEqual(self.bot.shop.order(1)['status'],'approved')
        self.bot.shop.flush(); self.assertTrue(any('حداقل تا 5 دقیقه' in x[2] for x in self.api.sent))
        self.message(111,'پیگیری سفارش'); self.message(111,order['tracking'])
        self.assertIn('تأیید شده',self.api.sent[-1][2])
        self.message(112,'پیگیری سفارش'); self.message(112,order['tracking'])
        self.assertIn('پیدا نشد',self.api.sent[-1][2])
    def test_reject_persists_outbox(self):
        pm=self.prepare(); self.discount(111,pm); self.receipt(111,pm,37)
        self.api.fail_owner=True; self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],0)
        self.api.fail_owner=False; self.bot.shop.flush(); self.assertEqual(self.bot.shop.order(1)['owner_sent'],1)
        self.cb(999,777,'shop:reject:1');self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['status'],'rejected')
        self.assertTrue(any('نامعتبر بودن' in x[2] for x in self.api.sent))
        self.message(111,'پیگیری سفارش');self.message(111,self.bot.shop.order(1)['tracking'])
        self.assertIn('لغو شده',self.api.sent[-1][2])
    def test_coupon_button_and_menu_show_no_discount_message(self):
        pm=self.prepare(111,'buyer')
        self.discount(111,pm)
        # The main-menu discount button gives the same message.
        self.message(111,'کد تخفیف',username='buyer')
        self.assertEqual(self.api.sent[-1][2],NO_DISCOUNT_MESSAGE)
        # Typing the old code does not apply anything; draft stays on plan stage.
        self.message(111,'FOXPOLIBOT',username='buyer')
        self.assertEqual(self.bot.shop.draft(111)['stage'],'plan')
        self.assertFalse(self.bot.shop.draft(111)['coupon'])
    def test_all_plans_charge_list_price(self):
        self.assertEqual(PLANS,{5:15000,10:30000,15:40000,20:55000,30:88000,37:100000,40:130000})
        pm=self.prepare();self.discount(111,pm);self.receipt(111,pm,5)
        row=self.bot.shop.order(1)
        self.assertEqual(row['amount'],15000); self.assertIsNone(row['coupon'])
    def test_no_username_phone_and_invalid_receipt(self):
        pm=self.prepare(111,None)
        self.assertEqual(self.bot.shop.draft(111)['contact'],'09121234567')
        self.cb(111,pm,'shop:plan:10'); payment=self.bot.shop.draft(111)['payment_message']
        self.cb(111,payment,'shop:receipt');self.message(111,'این عکس نیست')
        self.assertIn('عکس رسید',self.api.sent[-1][2])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_orders').fetchone()[0],0)
    def test_copy_outputs_are_private_and_scoped(self):
        pm=self.prepare();self.receipt(111,pm,10); self.bot.shop.flush()
        self.cb(112,777,'shop:copy:tracking:1')
        self.assertIn('دسترسی مجاز نیست',self.api.calls[-1][1]['text'])
        self.cb(111,777,'shop:copy:tracking:1');self.assertEqual(self.api.sent[-1][2],self.bot.shop.order(1)['tracking'])
        self.cb(999,777,'shop:copy:group:1');self.assertEqual(self.api.sent[-1][2],'https://splus.ir/example_group')
    def test_owner_notification_survives_customer_delivery_failure(self):
        pm=self.prepare(); self.receipt(111,pm,10)
        original=self.api.send_inline
        def fail_user(chat_id,text,markup):
            if chat_id==111: raise RuntimeError('offline')
            return original(chat_id,text,markup)
        self.api.send_inline=fail_user
        self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['customer_sent'],0)
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],1)

    def test_start_does_not_abandon_payment(self):
        pm=self.prepare(); self.discount(111,pm); self.cb(111,pm,'shop:plan:30')
        before=self.bot.shop.draft(111)
        self.message(111,'/start',username='buyer')
        self.assertEqual(self.bot.shop.draft(111)['payment_message'],before['payment_message'])
        self.message(111,'خرید ربات',username='buyer')
        self.assertEqual(self.bot.shop.draft(111)['payment_message'],before['payment_message'])

    def test_owner_status_updates_caption_and_buttons_for_both_decisions(self):
        for action, label in [('approve', 'تأیید شده'), ('reject', 'رد شده')]:
            with self.subTest(action=action):
                uid = 111 if action == 'approve' else 112
                pm=self.prepare(uid, 'buyer' + str(uid)); self.receipt(uid,pm,10)
                order_id=self.store.db.execute('SELECT MAX(id) FROM shop_orders').fetchone()[0]
                self.bot.shop.flush()
                mid=self.api.next_id
                self.cb(999,mid,f'shop:{action}:{order_id}')
                self.bot.shop.flush()
                edit=[x for x in self.api.sent if x[0]=='edit_photo' and x[3][0]==mid][-1]
                self.assertIn('وضعیت: '+label, edit[2])
                buttons=edit[3][1]['inline_keyboard']
                self.assertIn(label,buttons[0][0]['text'])
                self.assertEqual(buttons[0][0]['callback_data'],f'shop:status:{order_id}')
                self.assertEqual(len(buttons[1]),2)
                self.cb(999,mid,f'shop:status:{order_id}')
                self.assertIn(label,self.api.calls[-1][1]['text'])
                self.cb(999,mid,f'shop:reject:{order_id}')
                self.bot.shop.flush()
                self.assertEqual(self.bot.shop.order(order_id)['status'],'approved' if action=='approve' else 'rejected')

    def test_caption_edit_failure_replaces_message_with_final_buttons(self):
        pm=self.prepare(); self.receipt(111,pm,10); self.bot.shop.flush()
        self.api.fail_edit=True
        self.cb(999,777,'shop:approve:1')
        # No status toast: the button itself carries the final state.
        answers=[c for c in self.api.calls if c[0]=='answerCallbackQuery']
        self.assertNotIn('text',answers[-1][1])
        # Caption edit was rejected -> old message replaced by a fresh one
        # whose only button is the final ✅ تأیید شده.
        self.assertTrue(any(c[0]=='deleteMessage' and c[1]=={'chat_id':999,'message_id':777} for c in self.api.calls))
        photos=[a for a in self.api.sent if a[0]=='photo' and a[1]==999]
        self.assertTrue(any('وضعیت: تأیید شده' in a[2] and a[3][0]['inline_keyboard'][0][0]['text']=='✅ تأیید شده' and a[3][0]['inline_keyboard'][0][0]['callback_data']=='shop:status:1' for a in photos))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_owner_edits').fetchone()[0],0)
        self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['status_sent'],1)

    def test_caption_update_queue_survives_restart_when_replace_also_fails(self):
        pm=self.prepare(); self.receipt(111,pm,10); self.bot.shop.flush()
        self.api.fail_edit=True; self.api.fail_owner=True
        self.cb(999,777,'shop:approve:1')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_owner_edits').fetchone()[0],1)
        self.store.db.close()
        self.store=Store(Path(self.temp.name)/'db.sqlite3')
        self.bot=Bot(self.api,self.store,999,'owner','support')
        self.api.fail_edit=False; self.api.fail_owner=False
        self.bot.shop.flush()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_owner_edits').fetchone()[0],0)
        self.assertTrue(any(x[0]=='edit_photo' and x[3][0]==777 and 'تأیید شده' in x[2] for x in self.api.sent))

    def test_outbox_failure_is_logged_once_per_order(self):
        pm=self.prepare(); self.receipt(111,pm,10)
        self.api.fail_owner=True
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.bot.shop.flush()
            self.bot.shop.flush()
            self.bot.shop.flush()
        logged=out.getvalue()
        self.assertEqual(logged.count('ناموفق بود'),1)
        self.assertIn('#1',logged)
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],0)
        # A restart must not re-enable the spam: the marker lives in SQLite.
        self.store.db.close()
        self.store=Store(Path(self.temp.name)/'db.sqlite3')
        self.bot=Bot(self.api,self.store,999,'owner','support')
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.bot.shop.flush()
        self.assertEqual(out.getvalue(),'')
        # Once delivered, nothing is logged and the marker is pruned.
        self.api.fail_owner=False
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.bot.shop.flush()
        self.assertEqual(out.getvalue(),'')
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],1)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shop_outbox_notified').fetchone()[0],0)

    def test_customer_told_once_when_owner_delivery_fails(self):
        pm=self.prepare(); self.receipt(111,pm,10)
        self.api.fail_owner=True
        with contextlib.redirect_stdout(io.StringIO()):
            self.bot.shop.flush()
            self.bot.shop.flush()
        # Customer is told once, and gets no false "ثبت شد" confirmation yet.
        notices=[a for a in self.api.sent if a[0]=='text' and a[1]==111 and a[2]==CUSTOMER_FAILURE_MESSAGE]
        self.assertEqual(len(notices),1)
        order=self.bot.shop.order(1)
        self.assertEqual((order['customer_sent'],order['owner_sent']),(0,0))
        self.assertFalse(any(a[0]=='inline' and a[1]==111 and 'سفارش شما ثبت شد' in a[2] for a in self.api.sent))
        # Once the owner receives the receipt, the confirmation follows.
        self.api.fail_owner=False; self.bot.shop.flush()
        order=self.bot.shop.order(1)
        self.assertEqual((order['customer_sent'],order['owner_sent']),(1,1))
        self.assertEqual(len([a for a in self.api.sent if a[0]=='inline' and a[1]==111 and 'سفارش شما ثبت شد' in a[2]]),1)
        self.assertEqual(len([a for a in self.api.sent if a[0]=='text' and a[1]==111 and a[2]==CUSTOMER_FAILURE_MESSAGE]),1)

    def test_previous_owner_not_in_members_still_receives_order(self):
        # Owner 999 is a locally recorded member whose delivery fails;
        # owner 777 is known from a previous deployment but has not
        # talked to this instance (no members row, no new /start).
        self.message(999,'/start')
        self.bot.admin_tools.add_owner(777,'previous-instance')
        self.assertFalse(self.bot.admin_tools.reachable(777))
        pm=self.prepare(); self.receipt(111,pm,10)
        self.api.fail_owner=True  # delivery to 999 fails, others succeed
        self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],1)
        self.assertEqual(len([a for a in self.api.sent if a[0]=='photo' and a[1]==777]),1)

    def test_global_owner_support_fox_receives_all_order_paths(self):
        # @support_fox (555) has talked to this instance; he is the single
        # global owner, so every owner-bound path must end up at him only.
        self.message(555,'/start',username='support_fox')
        self.assertEqual(self.bot.shop.global_owner_id(),555)
        self.assertEqual(self.bot.admin_tools.owner_recipients(),[555])
        self.assertEqual(self.bot.shop.owners(),[555])
        self.bot.admin_tools.add_owner(777,'previous-instance')
        pm=self.prepare(); self.receipt(111,pm,10)
        self.api.fail_owner=True  # configured OWNER_ID (999) is unreachable; must not matter
        self.bot.shop.flush()
        self.assertEqual(self.bot.shop.order(1)['owner_sent'],1)
        self.assertEqual(len([a for a in self.api.sent if a[0]=='photo' and a[1]==555]),1)
        self.assertEqual(len([a for a in self.api.sent if a[0]=='photo' and a[1] in (999,777)]),0)
        # Approve as the global owner: caption edit and status notice go to him only.
        self.cb(555,777,'shop:approve:1')
        self.bot.shop.flush()
        edits=[a for a in self.api.sent if a[0]=='edit_photo']
        self.assertTrue(edits and all(a[1]==555 for a in edits))
        status_notes=[a for a in self.api.sent if a[0]=='text' and 'وضعیتش' in a[2]]
        self.assertTrue(status_notes and all(a[1]==555 for a in status_notes))

    def test_validation(self):
        self.assertIsNone(group_link('https://splus.ir.evil.com/x'))
        self.assertIsNone(group_link('http://splus.ir/x'))
        self.assertEqual(phone_number('۰۹۱۲۱۲۳۴۵۶۷'),'09121234567')
        self.assertIsNone(phone_number('1234'))


if __name__ == '__main__': unittest.main()
