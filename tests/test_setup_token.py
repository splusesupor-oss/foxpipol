import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import setup_token


class SetupTokenTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_first_run_saves_token_with_private_permissions(self):
        self.assertEqual(setup_token.ensure_token(self.root, prompt=lambda _: "123:abc_DEF"), 0)
        config = (self.root / '.env').read_text()
        self.assertIn("BOT_TOKEN=123:abc_DEF", config)
        self.assertIn("OWNER_ID=71465693", config)
        self.assertEqual((self.root / '.env').stat().st_mode & 0o777, 0o600)
        self.assertEqual(setup_token.ensure_token(self.root, prompt=lambda _: self.fail('prompted again')), 0)

    def test_empty_token_is_replaced_and_other_settings_preserved(self):
        (self.root / '.env').write_text("BOT_TOKEN=\nOWNER_ID=456\n")
        self.assertEqual(setup_token.ensure_token(self.root, prompt=lambda _: "22:ABC"), 0)
        content = (self.root / '.env').read_text()
        self.assertEqual(setup_token.token_in_text(content), '22:ABC')
        self.assertIn('OWNER_ID=456', content)
        self.assertEqual(content.count('BOT_TOKEN='), 1)

    def test_invalid_token_is_not_saved(self):
        self.assertEqual(setup_token.ensure_token(self.root, prompt=lambda _: 'invalid'), 1)
        self.assertFalse((self.root / '.env').exists())

    def test_existing_environment_token_needs_no_prompt(self):
        os.environ['BOT_TOKEN'] = '11:abc'
        self.assertEqual(setup_token.ensure_token(self.root, prompt=lambda _: self.fail('prompted')), 0)


if __name__ == '__main__':
    unittest.main()
