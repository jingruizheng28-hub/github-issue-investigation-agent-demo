import hashlib
from pathlib import Path
import secrets
import unittest

from environment.exploration import reader
from shared.display import diagnostic, streams


class Display(unittest.TestCase):
    def test_anchor(self):
        from environment.exploration.channel import READER_SHA256
        source = Path(reader.__file__).read_text(encoding="utf-8")
        self.assertEqual(hashlib.sha256(source.encode()).hexdigest(), READER_SHA256)
        self.assertEqual(READER_SHA256,
                         "f35718afa8481eb53634cc54d991e6def9e6dd71ffaaa152a2c792407266a055")

    def test_matrix(self):
        keys = (
            "auth authentication cookie cookies cookie_header cookie_jar cookie_value "
            "cookie_string cookie_data account_key session_key session_string connection_id "
            "connection_key connection_string auth_key refresh_token access_token token "
            "authorization client_key private_key passwd api.key password secret_key_id "
            "credential access_key_id session_id passphrase 密钥 密码 令牌 私钥 凭证"
        ).split()
        forms = (
            "{k}: {v}", "{k}={v}", "{k}:\n  {v}", "{k}=\r\n {v}",
            "**{k}**: {v}", "\x60{k}\x60:\n {v}", '"{k}": |-\n  {v}',
            '{{"{k}":"{v}"}}', 'obj["{k}"] = "{v}"', r'{{\"{k}\": \"{v}\"}}',
            "{k}:\n  field: {v}", "'{k}': '{v}'", "{k}： {v}", "- **{k}:**\n  {v}",
        )
        self.assertEqual(len(keys) * len(forms), 490)
        value = secrets.token_hex(8)
        for key in keys:
            for form in forms:
                raw = form.format(k=key, v=value) + "\nHTTP 422"
                self.assertFalse(any(value in (line or "") for line in reader.visible_lines(raw)))
                self.assertFalse(value in streams(raw))
                self.assertTrue(diagnostic(" ".join(raw.splitlines())) == "[redacted]")

    def test_variants(self):
        for sep in "._- ":
            for key in ("Cookies_Data", "SESSION_KEY", "Connection_Id", "Auth_Key"):
                raw = "obj['*" + key.replace("_", sep) + "*'] ="
                self.assertTrue(diagnostic(raw) == "[redacted]")
                self.assertTrue(streams(raw + "\n  ok\nHTTP 422") == "**\n**\nHTTP 422")
        self.assertTrue(streams('authentication: {\nnext\nHTTP 422') == "**\n**\n**")
        for raw in ("HTTP 422 missing limit", "name,status\nlimit,422", "test_page: passed",
                    "cookie" + " " * 65536 + "!"):
            self.assertTrue(streams(raw) == raw)
            self.assertTrue(diagnostic(raw) == raw)
