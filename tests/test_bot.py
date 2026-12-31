import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import bot


class FakeApi:
    def __init__(self):
        self.sent = []
        self.photos = []
        self.calls = []
    def send(self, chat_id, text, rows=bot.MAIN):
        self.sent.append((chat_id, text, rows))
    def send_inline(self, chat_id, text, markup):
        self.sent.append((chat_id, text, markup))
        return {"message_id": 400 + len(self.sent)}
    def edit_inline(self, chat_id, message_id, text, markup):
        self.sent.append((chat_id, text, markup))
        return {"message_id": message_id}
    def send_picture(self, chat_id, text, markup, **kwargs):
        self.sent.append((chat_id, text, markup))
        return {"message_id": 400 + len(self.sent)}
    def send_purchase_rules(self, chat_id):
        self.photos.append(chat_id)
        return {"message_id": len(self.photos) + 100}
    def call(self, method, payload):
        self.calls.append((method, payload))
        return True


def event(uid, text, *, chat_type="private", chat_id=None):
    return {"message": {"chat": {"id": uid if chat_id is None else chat_id, "type": chat_type},
                        "from": {"id": uid}, "text": text}}


class BotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = bot.Store(Path(self.temp.name) / "test.sqlite3")
        self.api = FakeApi()
        self.app = bot.Bot(self.api, self.store, 70355588, "osine1", "Aifox_bot")
        self.owner = 70355588
        self.user = 12345

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_menu_layout_and_contacts(self):
        self.app.handle(event(self.user, "/start"))
        self.assertEqual(self.api.sent[-1][2], [["خرید ربات", "کد تخفیف"], ["پشتیبانی", "ارتباط با سازنده"], ["پیگیری سفارش"]])
        self.app.handle(event(self.user, "پشتیبانی"))
        self.assertEqual(
            self.api.sent[-1][1],
            "ربات پشتیبانی: @Aifox_bot\n"
            "پشتیبانی مجموعه روباه : @support_fox",
        )
        self.app.handle(event(self.user, "ارتباط با سازنده"))
        self.assertIn("@osine1", self.api.sent[-1][1])
        self.app.handle(event(self.user, "خرید ربات"))
        self.assertEqual(self.api.photos, [self.user])
        self.assertTrue(self.store.is_rules_pending(self.user, 101))

    def test_format_and_escaping(self):
        self.assertEqual(bot.styled('سلام <test> & "x"'), '<b>سلام &lt;test&gt; &amp; "x"</b>')
        class API(bot.Api):
            def call(self, method, payload=None, **kwargs):
                self.data = method, payload
        api = API("unused")
        api.send(12, "hello")
        self.assertEqual(api.data[0], "sendMessage")
        self.assertEqual(api.data[1]["parse_mode"], "HTML")
        self.assertEqual(len(api.data[1]["reply_markup"]["keyboard"]), 3)

    def test_permission_discount_lifecycle_and_restart(self):
        self.app.handle(event(self.user, "/admin"))
        self.assertIn("فقط برای مالک", self.api.sent[-1][1])
        self.app.handle(event(self.user, "ساخت کد تخفیف"))
        self.app.handle(event(self.user, "ABC درصد ۲۰ ۳"))
        self.assertIsNone(self.store.code("ABC"))
        self.app.handle(event(self.owner, "/admin"))
        self.assertEqual(self.api.sent[-1][2], bot.ADMIN)
        self.app.handle(event(self.owner, "ساخت کد تخفیف"))
        self.app.handle(event(self.owner, "ABC درصد ۲۰ ۳"))
        self.assertEqual(self.store.code("ABC"), ("percent", 20, 3, 0, 1))
        self.app.handle(event(self.user, "کد تخفیف"))
        self.assertEqual(self.api.sent[-1][1], "فعلا کد تخفیفی موجود نیست")
        self.assertIsNone(self.store.user(self.user)[1])
        self.app.handle(event(self.owner, "غیرفعال‌سازی کد"))
        self.app.handle(event(self.owner, "abc"))
        self.assertEqual(self.store.code("ABC")[4], 0)
        self.store.set_offset(104)
        path = self.store.db.execute("PRAGMA database_list").fetchone()[2]
        self.store.db.close()
        self.store = bot.Store(path)
        self.assertEqual(self.store.offset(), 104)
        self.assertEqual(self.store.code("ABC")[4], 0)

    def test_discount_validation(self):
        self.assertEqual(bot.parse_discount("OFF مبلغ ۵۰۰۰ نامحدود"), ("OFF", "fixed", 5000, None))
        for raw in ("X درصد 101 3", "X درصد 0 3", "X مبلغ -1 2", "X مبلغ 4 0", "bad! درصد 5 2", "X درصد 5"):
            with self.assertRaises(ValueError):
                bot.parse_discount(raw)

    def test_non_private_and_sender_mismatch_ignored(self):
        self.app.handle(event(self.owner, "/admin", chat_type="group"))
        self.app.handle(event(self.owner, "/admin", chat_id=self.user))
        self.assertEqual(self.api.sent, [])

    def test_offset_reset_after_prolonged_inactivity(self):
        with patch("bot.time.time", return_value=1000):
            self.store.set_offset(500)
        with patch("bot.time.time", return_value=1000 + 6 * 86400):
            self.assertIsNone(self.store.offset())

    def test_api_failure_does_not_leak_token(self):
        with patch("urllib.request.urlopen", side_effect=OSError("sensitive-token")):
            with self.assertRaises(bot.ApiError) as ctx:
                bot.Api("sensitive-token").call("getMe")
        self.assertNotIn("sensitive-token", str(ctx.exception))

class ApiDiagnosticsTests(unittest.TestCase):
    def test_network_errors_are_specific_and_secret_free(self):
        import socket
        import urllib.error
        errors = [
            (urllib.error.URLError(socket.gaierror('secret')), 'DNS'),
            (urllib.error.URLError(TimeoutError('secret')), 'زمان‌بر'),
        ]
        for err, expected in errors:
            with patch('urllib.request.urlopen', side_effect=err):
                with self.assertRaises(bot.ApiError) as result:
                    bot.Api('secret').call('getUpdates')
            self.assertIn('getUpdates', str(result.exception))
            self.assertIn(expected, str(result.exception))
            self.assertNotIn('secret', str(result.exception))

    def test_http_conflict_is_actionable_without_url(self):
        import urllib.error
        err = urllib.error.HTTPError('https://host/secret/getUpdates', 409, 'secret', {}, None)
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(bot.ApiError) as result:
                bot.Api('secret').call('getUpdates')
        self.assertIn('409', str(result.exception))
        self.assertIn('هم‌زمان', str(result.exception))
        self.assertNotIn('secret', str(result.exception))

    def test_api_response_error_and_retry_limit(self):
        from io import BytesIO
        from unittest.mock import MagicMock
        body = BytesIO(b'{"ok":false,"error_code":429,"description":"secret","parameters":{"retry_after":5000}}')
        cm = MagicMock()
        cm.__enter__.return_value = body
        with patch('urllib.request.urlopen', return_value=cm):
            with self.assertRaises(bot.ApiError) as result:
                bot.Api('secret').call('sendMessage')
        self.assertIn('429', str(result.exception))
        self.assertIn('sendMessage', str(result.exception))
        self.assertEqual(result.exception.retry_after, 300)
        self.assertNotIn('secret', str(result.exception))


class FormatFallbackTests(unittest.TestCase):
    def test_markdownv2_escaping_and_lines(self):
        self.assertEqual(bot.styled_markdown("سلام *خوب*\nA.B-C"),
                         "*سلام \\*خوب\\**\n*A\\.B\\-C*")

    def test_format_error_uses_documented_markdown_with_same_keyboard(self):
        class FakeApi(bot.Api):
            def __init__(self):
                self.calls = []
            def call(self, method, payload=None, **kwargs):
                self.calls.append((method, dict(payload)))
                if len(self.calls) == 1:
                    raise bot.api_failure(method, 400, description="Bad Request: can't parse entities")
                return {"message_id": 1}
        api = FakeApi()
        api.send(5, "سلام.\nخوبی؟")
        self.assertEqual([c[1]["parse_mode"] for c in api.calls], ["HTML", "MarkdownV2"])
        self.assertEqual(api.calls[1][1]["text"], "*سلام\\.*\n*خوبی؟*")
        self.assertEqual(api.calls[0][1]["reply_markup"], api.calls[1][1]["reply_markup"])

    def test_non_format_or_non_400_does_not_retry(self):
        for code, desc in ((400, "chat not found"), (500, "can't parse entities"), (400, "unknown")):
            class FailApi(bot.Api):
                def __init__(self): self.calls = 0
                def call(self, method, payload=None, **kwargs):
                    self.calls += 1
                    raise bot.api_failure(method, code, description=desc)
            api = FailApi()
            with self.assertRaises(bot.ApiError): api.send(1, "x")
            self.assertEqual(api.calls, 1)

    def test_http_json_description_classifies_without_leaking(self):
        import urllib.error
        from io import BytesIO
        description = b'{"ok":false,"description":"Bad Request: unsupported start tag secret"}'
        err = urllib.error.HTTPError('https://host/secret', 400, 'error', {}, BytesIO(description))
        with patch('urllib.request.urlopen', side_effect=err):
            with self.assertRaises(bot.ApiError) as result:
                bot.Api('secret').call('sendMessage')
        self.assertEqual(result.exception.category, 'format')
        self.assertNotIn('secret', str(result.exception))

    def test_both_format_failures_report_safe_separate_diagnostics(self):
        class FakeApi(bot.Api):
            def __init__(self): self.calls = 0
            def call(self, method, payload=None, **kwargs):
                self.calls += 1
                description = ("can't parse entities: Unsupported start tag \"blockquote\" at byte offset 0"
                               if self.calls == 1 else "can't parse entities: Character '>' is reserved secret")
                raise bot.api_failure(method, 400, description=description)
        api = FakeApi()
        with self.assertRaises(bot.ApiError) as result:
            api.send(1, "test")
        message = str(result.exception)
        self.assertIn("HTML", message)
        self.assertIn("blockquote", message)
        self.assertIn("MarkdownV2", message)
        self.assertIn("کاراکتر ویژه", message)
        self.assertNotIn("secret", message)
        self.assertEqual(api.calls, 2)

    def test_edit_photo_caption_and_not_modified_retry(self):
        class EditApi(bot.Api):
            def __init__(self): self.calls=[]
            def call(self, method, payload=None, **kwargs):
                self.calls.append((method,payload))
                raise bot.api_failure(method, 400, description='Bad Request: message is not modified')
        api=EditApi()
        keys={"inline_keyboard": [[{"text": "تأیید شده", "callback_data": "shop:status:1"}]]}
        self.assertTrue(api.edit_picture_caption(5,7,'وضعیت: تأیید شده',keys))
        method,payload=api.calls[0]
        self.assertEqual(method,'editMessageCaption')
        self.assertEqual(payload['message_id'],7)
        self.assertEqual(payload['reply_markup'],keys)
        self.assertIn('<b>',payload['caption'])

    def test_keyboard_and_chat_errors_are_classified(self):
        self.assertEqual(bot.classify_error('Bad Request: invalid reply_markup'), 'keyboard')
        self.assertEqual(bot.classify_error('Bad Request: chat not found'), 'chat')
        self.assertIsNone(bot.classify_error('Unknown failure'))


class PurchaseRulesTests(BotTests):
    def callback(self, sender, chat_id, mid, data):
        return {"callback_query": {"id": "query", "from": {"id": sender}, "data": data,
                 "message": {"message_id": mid, "chat": {"id": chat_id, "type": "private"}}}}

    def test_accept_and_cancel_with_scoped_pending(self):
        self.app.handle(event(self.user, "خرید ربات"))
        self.app.handle(self.callback(self.user + 1, self.user, 101, "rules:accept:v1"))
        self.assertTrue(self.store.is_rules_pending(self.user, 101))
        self.assertIsNone(self.store.db.execute("SELECT * FROM rules_acceptances").fetchone())
        self.app.handle(self.callback(self.user, self.user, 101, "rules:accept:v1"))
        row = self.store.db.execute("SELECT user_id,version FROM rules_acceptances").fetchone()
        self.assertEqual(row, (self.user, bot.RULES_VERSION))
        self.assertIn("لینک گروه", self.api.sent[-1][1])
        self.assertFalse(self.store.is_rules_pending(self.user, 101))
        count = len(self.api.sent)
        self.app.handle(self.callback(self.user, self.user, 101, "rules:accept:v1"))
        self.assertEqual(len(self.api.sent), count)
        self.assertEqual(self.api.calls[-1][0], "answerCallbackQuery")
        self.assertIn("معتبر نیست", self.api.calls[-1][1]["text"])

        another = self.user + 2
        self.app.handle(event(another, "خرید ربات"))
        self.app.handle(self.callback(another, another, 102, "rules:cancel:v1"))
        self.assertIn("خرید لغو شد", self.api.sent[-1][1])
        self.assertFalse(self.store.is_rules_pending(another, 102))
        self.assertIsNone(self.store.db.execute("SELECT * FROM rules_acceptances WHERE user_id=?", (another,)).fetchone())

    def test_old_message_button_rejected_after_new_purchase(self):
        self.app.handle(event(self.user, "خرید ربات"))
        self.app.handle(event(self.user, "خرید ربات"))
        self.app.handle(self.callback(self.user, self.user, 101, "rules:accept:v1"))
        self.assertTrue(self.store.is_rules_pending(self.user, 102))
        self.assertIsNone(self.store.db.execute("SELECT * FROM rules_acceptances").fetchone())

    def test_photo_payload_and_documented_inline_buttons(self):
        from email import policy
        from email.parser import BytesParser
        class Capture(bot.Api):
            def __init__(self): self.args = None
            def call(self, method, payload=None, **kwargs):
                self.args = method, payload, kwargs
                return {"message_id": 5}
        api = Capture()
        api.send_purchase_rules(self.user)
        method, payload, kwargs = api.args
        self.assertEqual(method, "sendPhoto")
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(payload["caption"], bot.styled(bot.PURCHASE_RULES))
        self.assertLessEqual(len(bot.PURCHASE_RULES), 1024)
        self.assertEqual([b["text"] for b in payload["reply_markup"]["inline_keyboard"][0]], ["تأیید قوانین", "لغو"])
        image = kwargs["photo_file"].read_bytes()
        self.assertTrue(image.startswith(b"\xff\xd8"))
        body, content_type = bot.multipart_photo(payload, image)
        raw = ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode() + body
        form = BytesParser(policy=policy.default).parsebytes(raw)
        parts = {item.get_param("name", header="content-disposition"): item for item in form.iter_parts()}
        self.assertEqual(parts["photo"].get_payload(decode=True), image)
        self.assertEqual(parts["caption"].get_payload(decode=True).decode(), bot.styled(bot.PURCHASE_RULES))
        self.assertEqual(json.loads(parts["reply_markup"].get_payload(decode=True)), bot.RULES_KEYBOARD)

    def test_photo_uses_bold_markdown_if_html_rejected(self):
        class Capture(bot.Api):
            def __init__(self): self.calls = []
            def call(self, method, payload=None, **kwargs):
                self.calls.append((method, dict(payload), kwargs))
                if len(self.calls) == 1:
                    raise bot.api_failure(method, 400, description="can't parse entities")
                return {"message_id": 1}
        api = Capture()
        api.send_purchase_rules(self.user)
        self.assertEqual([a[1]["parse_mode"] for a in api.calls], ["HTML", "MarkdownV2"])
        self.assertEqual(api.calls[1][1]["caption"], bot.styled_markdown(bot.PURCHASE_RULES))
        self.assertEqual(api.calls[1][1]["reply_markup"], bot.RULES_KEYBOARD)


if __name__ == "__main__":
    unittest.main()
