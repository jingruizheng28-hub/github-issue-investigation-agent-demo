import unittest
from pathlib import Path

from environment.exploration import reader
from environment.exploration.channel import reader_command
from shared.display import Fields, diagnostic, streams


class Dev19(unittest.TestCase):
    def test_multiline(self):
        for mark in ("_", "__", "___", "*", "**"):
            for name in ("auth", "session_id", "密码"):
                for sep in (":", "="):
                    for label in (mark + name + sep + mark, mark + name + mark + sep):
                        for suffix, pad in (("", ""), ("", "  "), (" |", "  "), (" >-", "  ")):
                            head = label + suffix
                            value = pad + "synthetic"
                            text = "\n".join((head, value, "next"))
                            state = Fields()
                            self.assertTrue(state.mask(head))
                            self.assertTrue(state.mask(value))
                            self.assertFalse(state.mask("next"))
                            self.assertEqual(diagnostic(text), "[redacted]")
                            self.assertEqual(streams(text), "**\n**\nnext")
                            self.assertEqual(list(reader.visible_lines(text)), [None, None, "next"])

    def test_normal(self):
        for line in ("total = left * right + __offset__", "__标题:__", "**summary**:"):
            text = line + "\nnext"
            self.assertEqual(streams(text), text)
            self.assertEqual(diagnostic(text), text)
            self.assertEqual(list(reader.visible_lines(text)), [line, "next"])

    def test_reader_command(self):
        source = Path(reader.__file__).read_text(encoding="utf-8")
        self.assertEqual(reader_command(), ["-I", "-B", "-S", "-u", "-c", source])
