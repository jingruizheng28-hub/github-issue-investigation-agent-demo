"""Exercise the pinned reader on in-memory, synthetic bytes only."""
import asyncio
from dataclasses import asdict
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from agent import TaskRuntime
from agent.context import InvestigationContext, encode
from agent.model import ModelResponse, ModelToolCall
from agent.orchestrator import InvestigationResult
from agent.tools import ToolExecutor
from environment.exploration import reader, scope
from environment.exploration.progress import Cursor, Pages
from environment.workspace import Manifest
from tests.fakes import ISSUE, REPO, SHA, FakeEnvironment, FakeIssueClient

from .support import note


class Fields(unittest.TestCase):
    marker = "ExampleOnlyCanary"
    path = "settings.json"

    def scan(self, text, mode, *, line=1, terms=(), **kwargs):
        request = dict(mode=mode, files=[(self.path, "a" * 40)], line=line, terms=terms, **kwargs)
        with patch.object(reader, "_load", return_value=text.encode("utf-8")):
            return reader.scan(request, float("inf"))

    def check_mask(self, text, number):
        result = self.scan(text, "read", first=number, last=number)
        row, = result["rows"]
        self.assertEqual(row[1:5], [number, number, "[redacted]", True])
        for query in ("Example", self.marker, "redacted"):
            self.assertFalse(self.scan(text, "search", query=query)["rows"])
        self.assertNotIn(self.marker.lower(), reader.clues("", text))
        self.assertNotIn(self.marker.lower(), reader.clues(text, ""))

    def test_R6_03_quoted_fields_and_normal_control(self):
        keys = ("cookie", "Cookie", "SET-COOKIE", "Cookies", "session_cookie",
                "authorization", "auth", "password", "apiKey", "client_secret")
        for key in keys:
            for quote in ("'", '"'):
                for sep in (": ", " :\r\n \t", "\n :\n\n "):
                    with self.subTest(field=key, quote=quote, lines=sep.count("\n") + 1):
                        text = "{" + quote + key + quote + sep + quote + self.marker + quote + "}"
                        self.check_mask(text, sep.count("\n") + 1)
        for header in ("Cookie: ", "Set-Cookie: ", "COOKIE = ", "'cookie' = "):
            self.check_mask(header + self.marker, 1)
        text = json.dumps({"label": self.marker})
        self.assertEqual(self.scan(text, "read", first=1, last=1)["rows"][0][3:5], [text, False])
        self.assertEqual(len(self.scan(text, "search", query="Example")["rows"]), 1)
        self.assertIn(self.marker.lower(), reader.clues("", text))
        note(quoted_forms=len(keys) * 6, headers=4, ordinary_hits=1)

    def test_R6_03_nested_fields_keep_ordinary_siblings(self):
        text = ('{\r\n  "prefix": "ordinary",\r\n  "cOoKiE": [\r\n'
                '    {"value": "' + self.marker + '", "extra": "a}b"},\r\n'
                '    "another"\r\n  ],\r\n  "label": "ordinary"\r\n}')
        self.check_mask(text, 4)
        self.assertEqual([r[1] for r in self.scan(text, "search", query="ordinary")["rows"]], [2, 7])
        self.assertNotIn("another", reader.clues("", text))
        self.assertIn("label", reader.clues("", text))
        self.assertFalse(self.scan(text, "search", query="another")["rows"])
        self.assertFalse(self.scan(text, "search", query='",\n\n')['rows'])
        # A valid sibling on the same physical line also remains evidence.
        text = r'{"co\u006fkie": "' + self.marker + '", "label": "ordinary"}'
        value = self.scan(text, "read", first=1, last=1)["rows"][0]
        self.assertTrue(value[4])
        self.assertIn("ordinary", value[3])
        self.assertNotIn(self.marker, value[3])
        self.assertNotIn(self.marker.lower(), reader.clues("", text))
        self.assertFalse(self.scan(text, "search", query="redacted")["rows"])
        self.assertFalse(self.scan(text, "search", query="Example")["rows"])
        hit, = self.scan(text, "search", query="ordinary")["rows"]
        self.assertIn("ordinary", hit[3])
        self.assertNotIn(self.marker, hit[3])
        self.assertNotIn("\0", hit[3])
        self.assertTrue(hit[4])

    def test_R6_03_continuation_and_slice_boundary(self):
        for block in ('"cookie": |\n    ', "'Cookie': >-\n  ", '"cookie" = """\n',
                      '{"cookie": [\n "first",\n "', 'Cookie:\n ', 'Set-Cookie:\n '):
            with self.subTest(lines=block.count("\n")):
                self.check_mask(block + self.marker, block.count("\n") + 1)
        text = ("ordinary\n" * (reader.SLICE - 1)
                + '{"cookie":\r\n  "' + self.marker + '"}\r\nlast line')
        self.check_mask(text, reader.SLICE + 1)
        first = self.scan(text, "search", query="Example")
        self.assertEqual((first["line"], first["done"]), (reader.SLICE + 1, 0))
        second = self.scan(text, "search", line=first["line"], query="Example")
        self.assertEqual((second["rows"], second["done"]), ([], 1))
        hit, = self.scan(text, "search", line=first["line"], query="last line")["rows"]
        self.assertEqual(hit[1:4], [reader.SLICE + 2, reader.SLICE + 2, "last line"])
        note(slice=reader.SLICE, resumed=first["line"], next_visible=hit[1])

    def test_R6_03_assignments_headers_and_escaped_quotes(self):
        for start, end in (
            ('headers["Cookie"] = "', '"'),
            ("headers['Set-Cookie'] = \\\n    '", "'"),
            (r'{\"cookie\": \"', r'\"}'),
            ('{"cookieHeader":\n "', '"}'),
            ('{"authentication":\n "', '"}'),
            ("Cookie: # continued\n", ""),
            ('"cookie": [\n  {"value": "', '"\n'),
        ):
            with self.subTest(prefix=start):
                text = start + self.marker + end
                self.check_mask(text, start.count("\n") + 1)
                self.assertEqual(len(list(reader.visible_lines(text))), len(text.splitlines()))
        for ordinary in ("cookiecutter template", "get_cookie()", "a cookie for everyone",
                         '{"label": "cookie"}', 'labels["theme"] = "light"'):
            self.assertEqual(list(reader.visible_lines(ordinary)), [ordinary])

    def test_R6_03_long_inline_sibling_has_real_excerpt(self):
        hidden = '"cookie":"' + self.marker + '",'
        text = "{" + hidden * 50 + '"label": "ordinary"}'
        hit, = self.scan(text, "search", query="ordinary")["rows"]
        self.assertIn("ordinary", hit[3])
        self.assertLessEqual(len(hit[3]), reader.EXCERPT)
        self.assertNotIn(self.marker, hit[3])
        self.assertFalse(self.scan(text, "search", query="redacted")["rows"])
        self.assertNotIn("redacted", reader.clues("", text))
        self.assertIn("ordinary", reader.clues("", text))
        self.assertFalse(self.scan(text, "search", query="Example")["rows"])

    def test_R6_03_field_and_block_both_have_to_end(self):
        text = ('{"cookie": ["-----BEGIN DATA-----",\n'
                '"-----END DATA-----",\n"' + self.marker + '"],\n'
                '"label":"ordinary"}')
        self.check_mask(text, 3)
        hit, = self.scan(text, "search", query="ordinary")["rows"]
        self.assertEqual(hit[1:3], [4, 4])
        # The enclosing field ends first. Dropping its opening boundary
        # must not make the following block body visible.
        self.check_mask('{"cookie": "-----BEGIN DATA-----"}\n' + self.marker, 2)
        self.check_mask('{"cookie": [\n "-----BEGIN DATA-----",\n'
                        ' "-----END DATA-----", "-----BEGIN NEXT-----"]}\n' + self.marker, 4)

    def test_R6_07_hidden_terms_do_not_rank_or_change_page_counts(self):
        # Independent of the hidden term, the visible candidate on line 1 stays first.
        orders = []
        for value in ("zulu", "alpha"):
            text = 'visible alpha\n{"cookie":\n "visible ' + value + '"}\nvisible zulu'
            terms = reader.clues("", '{"cookie":\n "' + value + '"}')
            self.assertFalse(terms)
            self.assertEqual(reader.path_score("zulu.py", terms), 0)
            result = self.scan(text, "search", query="visible", terms=terms)
            cursor, reason = scope.accept(result, "search", (self.path,), "visible", terms, Cursor())
            pages = Pages(Manifest("t", "a" * 32, "b" * 40, (self.path,)), lambda: 0)
            key = pages.key("search", "visible", 1)
            position, order = None, []
            for _ in range(3):
                entry = pages.preview(key, position, cursor, 1, 1, reason)
                pages.publish(entry)
                item, = entry.batch.page.items
                order.append(item.start_line)
                position = pages.next_position(entry.batch.receipt, 1)
                if position is None:
                    break
                cursor, replay = pages.lookup(key, position)
                self.assertIsNone(replay)
            self.assertIsNone(position)
            self.assertEqual(order, [1, 4])
            orders.append(order)
        note(page_orders=orders, terms_from_hidden=0)

    def test_R6_12_A11_receives_only_visible_fields(self):
        text = '{"cookie":\n "' + self.marker + '",\n "label":"ordinary"}'
        runtime = TaskRuntime(FakeEnvironment(), FakeIssueClient(), task_id_factory=lambda: "fields")
        task = runtime.create_task(REPO, ISSUE, SHA)
        context = InvestigationContext(task)
        pages = Pages(Manifest(task.task_id, "a" * 32, SHA, (self.path,)), lambda: 0)
        calls = []

        def page(mode, value, **kwargs):
            result = self.scan(text, mode, **kwargs)
            cursor, reason = scope.accept(result, mode, (self.path,), value, (), Cursor())
            entry = pages.preview(pages.key(mode, value, 10), None, cursor, 1, 10, reason)
            self.assertNotIn(self.marker, str(entry))
            return entry.batch.page

        # Only the transport is a double. The real A wrapper receives B's
        # verified rows and page objects. No discovery or target code runs.
        port = SimpleNamespace(list_repository_files=AsyncMock(return_value=page("list", None)),
                               read_file=AsyncMock(return_value=page("read", (self.path, 2, 2),
                                                                   first=2, last=2)),
                               search_code=AsyncMock(side_effect=[page("search", q, query=q)
                                                                  for q in ("Example", "ordinary")]))
        executor = ToolExecutor(runtime, task, port, context)

        async def call(name, **args):
            proposal = InvestigationResult(task.task_id, SHA, ModelResponse("", (ModelToolCall(name, args),)))
            result = await executor.execute(proposal)
            self.assertIsNone(result.error)
            wire = encode(asdict(result))
            self.assertLessEqual(len(wire), 4000)
            self.assertNotIn(self.marker, wire)
            calls.append(dict(tool=name, invocation=result.invocation_id, retained=len(result.data),
                              clipped=result.truncated, chars=len(wire)))
            return result

        async def exercise():
            listing = await call("list_repository_files")
            self.assertEqual(listing.data[0]["path"], self.path)
            read = await call("read_file", path=self.path, start_line=2, end_line=2)
            self.assertTrue(read.truncated)
            self.assertEqual((read.data[0]["text"], read.data[0]["start_line"]), ("[redacted]", 2))
            self.assertFalse((await call("search_code", query="Example")).data)
            ordinary = await call("search_code", query="ordinary")
            self.assertEqual(ordinary.data[0]["start_line"], 3)
            self.assertIn("ordinary", ordinary.data[0]["text"])

        asyncio.run(exercise())
        for method in (port.list_repository_files, port.read_file, port.search_code):
            for args, kwargs in method.await_args_list:
                self.assertEqual(args, (task.task_id, SHA))
                self.assertTrue(0 < kwargs["timeout_seconds"] <= 5)
        self.assertEqual(len(context.history), 4)
        self.assertNotIn(self.marker, str(context.history))
        self.assertEqual(task.budget.consumed_test_runs, 0)
        note(A_calls=calls, synthetic_commit=SHA, hidden_line=2, ordinary_line=3, model_calls=0)

    def test_R6_03_cookie_exports(self):
        for path in ("cookies.txt", "data/cookies.json", "cfg/browser-cookies.json"):
            self.assertFalse(reader.allowed(path))
        self.assertTrue(reader.allowed("docs/cookieless.md"))

    def test_R6_03_cookie_tables(self):
        for section in ("[cookies]", "[[cookies]]", "[http.cookies] # export"):
            text = f"ordinary=1\n{section}\nvalue='Example'\n[public]\nordinary=2"
            self.assertFalse(self.scan(text, "search", query="Example")["rows"])
            self.assertNotIn("example", reader.clues("", text))
            self.assertEqual(self.scan(text, "read", first=3, last=3)["rows"][0][3], "[redacted]")
            self.assertEqual([r[1] for r in self.scan(text, "search", query="ordinary")["rows"]], [1, 5])

    def test_R6_04_terminators(self):
        for text, query, end in (("one\r\ntwo", "one\r\ntwo", 2), ("one\n", "one\n", 1),
                                 ("one\r\n", "one\r\n", 1), ("one\ntwo", "one\n", 1)):
            with self.subTest(end=end, length=len(text)):
                row, = self.scan(text, "search", query=query)["rows"]
                self.assertEqual(row[1:3], [1, end])
                self.assertIn(query, row[3])
        self.assertFalse(self.scan("one", "search", query="one\n")["rows"])
