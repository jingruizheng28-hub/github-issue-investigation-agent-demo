"""Policy and accounting tests. No Docker, Git action or repository content reads."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from dataclasses import replace
import inspect
import random
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

from agent.exploration import Source, RepositoryExplorationPort, valid_path
from environment import WorkspaceConfig, WorkspaceManager
from environment.exploration import RepositoryExploration, ExplorationError, reader, scope
from environment.exploration.channel import reader_command
from environment.exploration.progress import CACHE_BYTES, CACHE_PAGES, TTL, Cursor, Hit, Pages
from environment.exploration.service import _Budget
from environment.registry import _SCHEMA, Registry
from environment.sandbox.docker import _command
from environment.sandbox.model import ExecutionPlan, Fault, validate
from environment.workspace import Manifest

from .fixture import Snapshot, issue
from .support import note


class Policy(unittest.TestCase):
    def test_R6_02_allowlist(self):
        good = ("src/k.py", "src/sub/data.pyi", "README.MD", "guide.rst", "notes.txt",
                "src/config.toml", "conf.json", "a.yaml", "b.yml", "x.ini", "x.cfg",
                "Makefile", "tools/Dockerfile", "中文/样例.md", "requirements-dev.txt")
        for name in good:
            self.assertTrue(valid_path(name) and reader.allowed(name))
        boundary = "src/" * 59 + "a.py"
        self.assertEqual(len(boundary), 240)
        self.assertTrue(valid_path(boundary) and reader.allowed(boundary))
        self.assertFalse(reader.allowed(boundary + "i"))
        bad = ("", "src/", "./x.py", "..", "/tmp/a.py", "D:\\data.py", "///evil.py",
               ".GiT/meta.txt", ".ENv.yaml", ".env.production.txt", "settings.env.test.ini",
               "user/credentials.json", "service-account.json", "oauth.json", "id_ecdsa.txt",
               "serviceAccountKey.json", "config/accessTokens.json", "aws-keys.yaml",
               "accounts/authData.json", "privatEkeys/foo.txt",
               "apikey.md", "foo.pem.txt", "info.secret.yaml", "ssh_private_key.cfg",
               ".venv/lib/x.py", ".nox/lib/x.py", "vendor/A.py", "node_modules/a.py",
               "third_party/o.py", "build/lib.py", "coverage/a.txt", "app.egg-info/foo.py",
               "benchmarks/trial.py", "project/ground_truth.json", "review/guide.md",
               "测评/验收答案.json", "expected_results.toml", "judge/c.py", "golden.json",
               "report.log", "file.py:alt", "aux.py", "nul.py", "LPT2.py", "first/../a.py",
               " bad.py", "src/evil.py ", "src/odd\u202ename.py", "src/Ｆ.py",
               "x" * 240 + ".py", "sk-" + "x" * 20 + ".txt", "ghp_" + "X" * 20 + ".md")
        accepted = [n for n in bad if reader.allowed(n)]
        note(positive=len(good), negatives=len(bad), unexpected_count=len(accepted))
        self.assertEqual(accepted, [])

    def test_R6_03_complete_masks(self):
        marker = "SYNTHETIC_PRIVATE_FIELD"
        # Values may appear on a later line or contain their own punctuation.
        samples = (
            "-----BEGIN RSA PRIVATE KEY-----\n{}\n-----END RSA PRIVATE KEY-----",
            "-----BEGIN OPENSSH PRIVATE KEY-----\n{}\nmore",
            'api_key = """x\n{}\n"""',
            "secret = '''\n{}\n'''",
            "password: >-\n  {}\n  second\nok: true",
            "token = \\\n  '{}'",
            '  "secret":\n    "{}",',
            '  "credentials": ["a",\n      "{}"]',
            'API_KEY = ("first" \n        "{}")',
            "secret = 'first' \\\n       '{}'",
            "auth_token = '{}'",
            "password = '{}'",
            "https://user:{}@example.test",
            "Bearer {}",
            "Set-Cookie: session={}",
            "key = 'github_pat_{}'",
            "path = 'C:\\Users\\{}\\config'",
            "/home/{}/src",
            "access_token_value = '{}'",
            'token: |\n    {}\n',
            "client_secret:\n   name: '{}'",
            'api-key = [\n  "{}",\n]',
            "authorization: basic {}",
            "authorization: Bearer\n{}",
            "[auth]\nvalue = {}\n[other]",
            "[profiles.credentials]\nvalue = {}",
            "apiTokenValue = '{}'",
            "session_id = '{}'",
            "auth = (\n    '{}')",
            "dbConnectionString: '{}'",
            "awsAccountKey: '{}'",
            "### API key\n" + chr(96) * 3 + "\n{}\n" + chr(96) * 3,
            "PASSWORD\n{}",
            "### Access Token\n{}",
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n{}\n-----END PGP PRIVATE KEY BLOCK-----",
        )
        exposed = []
        for i, example in enumerate(samples):
            text = "before\n" + example.format(marker) + "\nafter\n"
            lines = list(reader.visible_lines(text))
            self.assertEqual(len(lines), text.count("\n"))
            self.assertEqual(lines[0], "before")
            if marker in str(lines) or marker.lower() in str(reader.clues("test", text)):
                exposed.append(i)
            items = []
            reader._search(items, "demo.txt", lines, 1, "redacted", (), len(text))
            self.assertFalse(items)
        note(block_forms=len(samples), exposed_indices=exposed)
        self.assertEqual(exposed, [])

    def test_R6_03_line_stability(self):
        value = 'a\r\nsecret = "test"\nb\rc'
        lines = list(reader.visible_lines(value))
        self.assertEqual(lines, ["a", None, "b", "c"])
        self.assertEqual(reader._read("a.txt", lines, 2, 3)[0][1:5],
                         [2, 3, "[redacted]\nb", True])
        self.assertFalse(reader._read("a.txt", lines, 5, 6))
        items = []
        reader._search(items, "a.txt", lines, 1, "a\n\nb", (), len(value))
        self.assertFalse(items)
        reader._search(items, "a.txt", lines, 1, "b\nc", (), len(value))
        self.assertEqual(items[0][1:4], [3, 4, "b\nc"])

    def test_R6_04_literal_search_without_ast(self):
        self.assertEqual(reader._definitions("bad.py", ["def broken("], 11), {})
        with patch.object(reader.ast, "parse", side_effect=AssertionError):
            self.assertEqual(reader._definitions("ok.py", ["def parse(): pass"], 65537), {})
        with patch.object(reader.ast, "parse", side_effect=RecursionError):
            items = []
            reader._search(items, "ok.py", ["def parse(): pass"], 1, "parse", (), 20)
            self.assertEqual(items[0][1:4], [1, 1, "def parse(): pass"])
        literal = "$[]+^"
        text = "a" * 8192 + literal + "z" * 8192
        items = []
        reader._search(items, "a.txt", [text], 1, literal, (), len(text))
        self.assertIn(literal, items[0][3])
        self.assertEqual(len(items[0][3]), reader.EXCERPT)
        self.assertTrue(items[0][4])

    def test_R6_06_hints_do_not_change_scope(self):
        terms = reader.clues("Failure in Catalog_Client.py", "error HTTP 422\npassword=HIDDENWORD")
        self.assertIn("catalog_client.py", terms)
        self.assertIn("422", terms)
        self.assertNotIn("hiddenword", terms)
        self.assertEqual(reader.clues(None, 1), ())
        self.assertLessEqual(len(reader.clues("x", " ".join(f"hint{i}" for i in range(500)))), 24)
        self.assertGreater(reader.path_score("Catalog_Client.py", terms),
                           reader.path_score("docs/Catalog_Client.py/note.md", terms))
        self.assertFalse(reader.allowed("private_key.py"))

    def test_R6_07_partial_delivery_property(self):
        randomizer = random.Random(6107)
        for _ in range(25):
            snap = Manifest("a", "0" * 32, "a" * 40, ("src.py",))
            pages = Pages(snap, lambda: 0)
            limit = randomizer.randint(1, 20)
            key = pages.key("search", "needle", limit)
            count = randomizer.randint(1, 64)
            cursor = Cursor(1, 1, tuple(
                Hit(Source("src.py", i, i, "needle" + "a" * randomizer.randint(0, 350)))
                for i in range(1, count + 1)), found=True)
            position = None
            received = []
            while True:
                entry = pages.preview(key, position, cursor, 1, limit, "cached")
                pages.publish(entry)
                batch = entry.batch
                self.assertEqual(pages.lookup(key, position)[1], batch)
                self.assertLessEqual(sum(len(s.path) + len(s.text) for s in batch.page.items), 4000)
                kept = randomizer.randint(1, len(batch.page.items))
                received.extend(item.start_line for item in batch.page.items[:kept])
                position = pages.next_position(batch.receipt, kept)
                self.assertEqual(position, pages.next_position(batch.receipt, kept))
                if position is None:
                    break
                cursor, replay = pages.lookup(key, position)
                self.assertIsNone(replay)
            self.assertEqual(received, list(range(1, count + 1)))
        note(seed=6107, trials=25, skipped_lines=0)

    def test_R6_08_untrusted_receipts(self):
        data = dict(done=1, line=1, rows=[["a.py", 1, 1, "literal", False, 0]],
                    binary=0, gaps={}, reason="end")
        for changes in (dict(done=True), dict(line=0), dict(done=2), dict(done=0),
                        dict(gaps={"encoding": 2}), dict(binary=-1), dict(binary=1), dict(gaps={"encoding": 1}),
                        dict(reason="past_eof"), dict(rows=[], reason="time_slice"),
                        dict(rows=[], reason="hit_slice"), dict(rows=[], reason="line_slice"),
                        dict(rows=[["a.py", 1, 2, "literal\\nx", False, 0]]), dict(reason="not_found"),
                        dict(rows=[["b.py", 1, 1, "literal", False, 0]]),
                        dict(rows=[["a.py", 1, 1, "unrelated", False, 0]]),
                        dict(rows=[["a.py", 1, 101, "literal", False, 0]]),
                        dict(rows=data["rows"] * 2)):
            with self.assertRaises(Fault):
                scope.accept(dict(data, **changes), "search", ("a.py",), "literal", (), Cursor())
        result, _ = scope.accept(data, "search", ("a.py",), "literal", (), Cursor())
        self.assertEqual(result.scanned, 1)

    def test_R6_09_caps_and_replay(self):
        snap = Manifest("t", "0" * 32, "a" * 40, ("sample.py",))
        tick = [1]
        pages = Pages(snap, lambda: tick[0])
        cursor = Cursor(1, 1, (Hit(Source("sample.py", 1, 1, "found")),), found=True)
        first = None
        for n in range(100):
            key = pages.key("search", str(n), 1)
            entry = pages.preview(key, None, cursor, 2, 1, "file_slice")
            pages.publish(entry)
            if not n:
                first = pages.next_position(entry.batch.receipt, 1)
            self.assertLessEqual(pages._bytes, CACHE_BYTES)
            self.assertLessEqual(len(pages._entries), CACHE_PAGES)
        with self.assertRaises(Fault):
            pages.lookup(pages.key("search", "0", 1), first)
        for bad in (False, -1, 0, 1.5, 2):
            with self.assertRaises(Fault):
                pages.next_position(entry.batch.receipt, bad)
        tick[0] += TTL
        with self.assertRaises(Fault):
            pages.next_position(entry.batch.receipt, 1)
        self.assertFalse(pages._entries)
        self.assertEqual(pages._bytes, 0)

    def test_R6_10_execution_enum_image_and_command(self):
        with self.assertRaises(Fault):
            validate("t", "EXPLORE", "sha256:" + "1" * 64, ExecutionPlan(("sample",)), 5)
        row = {"operation": "EXPLORE", "group_id": None}
        self.assertEqual(_command(row, ()), reader_command())
        with self.assertRaises(Fault):
            _command(row, ("module",))
        with self.assertRaises(Fault):
            _command(dict(row, operation="shell"), ())
        with patch.object(Path, "read_text", return_value="print('changed')"):
            with self.assertRaisesRegex(Fault, "changed"):
                reader_command()
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(_SCHEMA)
        insert = """INSERT INTO sandbox_executions
            (execution_id, task_id, workspace_id, commit_id, engine_id, image_id,
             operation, group_id, phase, registered_at)
            VALUES (?,?,'workspace','commit','engine','image',?,?,'creating','now')"""
        for operation, group in (("SHELL", None), ("EXPLORE", "test_id")):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert, ("first", "t", operation, group))
        db.execute(insert, ("reader", "t", "EXPLORE", None))
        for op in ("EXPLORE", "RUN_TESTS", "DISCOVER"):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert, ("other", "two", op, None))
        db.execute("UPDATE sandbox_executions SET released_at='later' WHERE execution_id='reader'")
        db.execute(insert, ("second", "two", "RUN_TESTS", "group"))

    def test_R6_10_no_legacy_migration(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()
        db = tmp / "database" / "agent.db"
        db.parent.mkdir()
        old = _SCHEMA.replace(", 'EXPLORE'", "").replace(
            ",\n    CHECK (operation != 'EXPLORE' OR group_id IS NULL)", "")
        conn = sqlite3.connect(db)
        conn.executescript(old)
        conn.close()
        self.assertFalse(Registry(db).supports_exploration)
        manager = WorkspaceManager(WorkspaceConfig(data_dir=tmp))
        with patch("environment.exploration.service.check_images", side_effect=AssertionError):
            with self.assertRaisesRegex(ExplorationError, "REGISTRY_UNSUPPORTED"):
                RepositoryExploration(manager)
        with manager.registry.transaction() as db:
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name='sandbox_executions'").fetchone()[0]
            self.assertNotIn("EXPLORE", sql)

    def test_R6_11_monotonic_budget(self):
        tick = [1.0]
        allowance = [.25]
        manager = type("Clock", (), {"_clock": lambda _: tick[0], "_usable": lambda _, t: allowance[0]})()
        budget = _Budget(manager, "test", 20)
        self.assertLessEqual(budget.remaining(), 5)
        budget.tighten()
        self.assertLessEqual(budget.remaining(), .25)
        tick[0] += .125
        allowance[0] = 10
        budget.tighten()
        self.assertLessEqual(budget.remaining(), .125)
        tick[0] += .125
        with self.assertRaises(Fault):
            budget.check()
        invalid = (0, -1, True, "2", float("inf"), float("nan"), None)
        for seconds in invalid:
            with self.assertRaises(ExplorationError):
                _Budget(manager, "test", seconds)

    def test_R6_11_independent_queue_deadline(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()
        ws = WorkspaceManager(WorkspaceConfig(data_dir=tmp))
        with patch("environment.exploration.service.check_images", return_value={
                "general": SimpleNamespace(available=True, image_id="id")}):
            reader = RepositoryExploration(ws)
        sample = Snapshot({"x.txt": "text"})
        sample.prepare(ws, "pr6-queue")
        self.addCleanup(ws.cleanup_workspace, "pr6-queue")

        async def exercise():
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            release = threading.Event()
            occupied = loop.run_in_executor(None, release.wait, .9)
            start = time.monotonic()
            try:
                with reader.testing("pr6-queue"):
                    with self.assertRaises(TimeoutError):
                        await reader.list_batch("pr6-queue", sample.sha, timeout_seconds=.08)
            finally:
                elapsed = time.monotonic() - start
                release.set()
                await occupied
            note(allowance_ms=80, occupied_max_ms=900, observed_ms=round(elapsed * 1000))
            self.assertLess(elapsed, .6)

        asyncio.run(exercise())
        self.assertFalse(reader._running)
        self.assertIsNone(ws.registry.pending_execution(ws.registry.get("pr6-queue")))

    def test_R6_12_public_signature_and_direct_rejections(self):
        for method in ("list_repository_files", "search_code", "read_file"):
            actual = inspect.signature(getattr(RepositoryExploration, method)).parameters
            wanted = inspect.signature(getattr(RepositoryExplorationPort, method)).parameters
            self.assertEqual(tuple(actual), tuple(wanted))
            self.assertTrue(all(actual[k].kind == wanted[k].kind for k in actual))
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))).resolve()
        ws = WorkspaceManager(WorkspaceConfig(data_dir=tmp))
        with patch("environment.exploration.service.check_images", return_value={
                "general": SimpleNamespace(available=True, image_id="id")}):
            repo = RepositoryExploration(ws)
        snap = Snapshot({"a.txt": "safe"})
        ref = ("test", snap.sha)
        snap.prepare(ws, "test")
        self.addCleanup(ws.cleanup_workspace, "test")
        with self.assertRaises(ExplorationError):
            repo.bind_issue("test", replace(issue(), repository_full_name="other/name"))
        repo.bind_issue("test", issue("normal", "api_key = hidden"))
        self.assertNotIn("hidden", str(repo._states["test"].terms))
        with patch.object(ws.executions.engine, "identity", side_effect=AssertionError):
            for limit in (0, 21, True, 1.0, "1", None):
                with self.assertRaises(ExplorationError):
                    asyncio.run(repo.list_repository_files(*ref, limit=limit, timeout_seconds=5))
            for query in (None, 3, True, "", " ", "\0", "a" * 161, "\ud800"):
                with self.assertRaises(ExplorationError):
                    asyncio.run(repo.search_code(*ref, query=query, timeout_seconds=5))
            with self.assertRaises(TypeError):
                repo.search_code(*ref, query="a", position="untrusted", timeout_seconds=5)
            with self.assertRaises(TypeError):
                repo.read_file(*ref, path="a.txt", start_line=1, end_line=2, limit=1,
                               timeout_seconds=5)
            repo._images.clear()  # Loss after successful initialization.
            with self.assertRaisesRegex(ExplorationError, "IMAGE_UNAVAILABLE"):
                asyncio.run(repo.list_repository_files(*ref, timeout_seconds=1))
        self.assertIsNone(ws.registry.pending_execution(ws.registry.get("test")))
        note(direct_invalid_limits=6, invalid_queries=8, unsupported_fields=2,
             additional_public_fields=0)

    def test_R6_11_probe_guard(self):
        from environment.sandbox import images
        for mode in ("pending", "timeout", "lost", "metadata", "ok"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
                ws = WorkspaceManager(WorkspaceConfig(data_dir=Path(tmp)))
                engine = ws.executions.engine = Mock()
                engine.probe.return_value = dict(package="stub", scripts={}, python="stub",
                                                 versions={}, import_errors=[])
                if mode == "timeout":
                    engine.probe.side_effect = TimeoutError()
                if mode == "lost":
                    engine.probe.return_value = None

                def check(proxy, role, deadline):
                    if mode == "metadata" and role == "general":
                        raise Fault("IMAGE_UNAVAILABLE", "no metadata")
                    proxy.probe(role, role, deadline)
                    return images.Image(role, role)

                with patch.object(images, "_check", check):
                    if mode == "pending":
                        with patch.object(ws.registry, "transaction") as db:
                            db.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
                            with self.assertRaises(ExplorationError):
                                RepositoryExploration(ws)
                    elif mode in ("timeout", "lost"):
                        for _ in range(2):
                            with self.assertRaises(ExplorationError):
                                RepositoryExploration(ws)
                        self.assertIsNone(ws.exploration)
                    elif mode == "metadata":
                        with self.assertRaisesRegex(ExplorationError, "IMAGE_UNAVAILABLE"):
                            RepositoryExploration(ws)
                    else:
                        RepositoryExploration(ws)
                self.assertEqual(engine.probe.call_count, dict(pending=0, timeout=1, lost=1,
                                                               metadata=2, ok=3)[mode])

    def test_R6_10_approved_once(self):
        from environment.sandbox.images import Image
        for role in ("general", "data", "unknown"):
            with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
                ws = WorkspaceManager(WorkspaceConfig(data_dir=Path(tmp)))
                engine = ws.executions.engine = SimpleNamespace(allowed=frozenset(["id"]), probed=set(),
                                                               probe_unknown=False)
                def check(actual):
                    self.assertIs(actual, engine)
                    actual.probed.add("id")
                    actual.probe_unknown = role == "unknown"
                    name = "data" if role == "data" else "general"
                    return {name: Image(name, "id")}
                with patch("environment.sandbox.service.check_images", side_effect=check) as called:
                    if role == "general":
                        sandbox, exp = RepositoryExploration._with_approved_sandbox(ws)
                        self.assertIs(exp._images["general"], sandbox.images["general"])
                    else:
                        with self.assertRaises(ExplorationError):
                            RepositoryExploration._with_approved_sandbox(ws)
                        self.assertIsNone(ws.exploration)
                    called.assert_called_once()

    def test_R6_09_publication_expiry(self):
        for replay in (True, False):
            tick = [0]
            pages = Pages(Manifest("t", "0" * 32, "a" * 40, ("x.txt",)), lambda: tick[0])
            key = pages.key("search", "x", 1)
            first = pages.preview(key, None, Cursor(), 1, 1, "file_slice")
            pages.publish(first)
            pos = pages.next_position(first.batch.receipt, 0)
            tick[0] = TTL - .02
            cursor, batch = pages.lookup(key, None if replay else pos)
            entry = None if replay else pages.preview(key, pos, Cursor(1), 1, 1, "end")
            tick[0] += .05
            with self.assertRaises(Fault):
                pages.confirm(batch if replay else entry.batch, entry)
            self.assertEqual((len(pages._entries), pages._bytes), (0, 0))

    def test_R6_08_scale_pages(self):
        from .docker import check_scale_page

        def check(previous, scanned, reason, hit=False, **changes):
            items = [SimpleNamespace(path="file_0701.py", start_line=1)] if hit else []
            more = scanned < 1000
            batch = SimpleNamespace(total=1000, scanned=scanned, next_line=1, reason=reason,
                                    more_files=more, more_items=False, text_clipped=False,
                                    gaps=(), excluded_binary=0, no_match=False,
                                    page=SimpleNamespace(items=items, truncated=more))
            vars(batch).update(changes)
            check_scale_page(self, "target_701", previous, batch, "next" if more else None)

        for first in (300, 266, 132):
            check(0, first, "file_slice" if first == 300 else "time_slice")
            check(first, first + 300, "file_slice")
            check(first + 300, first + 600, "file_slice", hit=True)
            check(first + 600, 1000, "end")
        for args in [(0, 0, "time_slice"), (0, 266, "file_slice"), (0, 301, "time_slice"),
                     (0, 300, "end"), (600, 900, "file_slice"), (900, 1000, "end", True)]:
            with self.subTest(args=args), self.assertRaises(AssertionError):
                check(*args)
        with self.assertRaises(AssertionError):
            check(0, 266, "time_slice", no_match=True)

    def test_R6_08_complete_prefix(self):
        from .fixture import oid
        from environment.exploration import service
        for count, mutate in ((750, False), (1000, False), (750, "continue"), (750, "replay")):
            sample = Snapshot({f"d{i:04}.txt": "tail" if i == 701 and count == 1000 else "none"
                               for i in range(1, count + 1)})
            opens = []

            class Memory:
                pending = False
                execution = None

                def __init__(self, owner):
                    self.channel = self
                    opens.append(1)

                def start(self, row, repo, image, budget, recheck):
                    recheck()

                def verify(self, *args):
                    pass

                def check_registration(self, *args):
                    pass

                def finish(self, **kwargs):
                    pass

                def call(self, budget, **request):
                    def load(name, expected, remaining):
                        data = sample.files[name]
                        if oid(b"blob", data).hex() != expected:
                            raise Fault("INTEGRITY", "changed")
                        return data
                    with patch.object(reader, "_load", load):
                        return reader.scan(request, time.monotonic() + budget.remaining())

            async def exercise():
                position, hits, progress = None, [], []
                for step in range(5):
                    async def search():
                        return await exp.search_batch("scale", sample.sha, query="tail",
                                                      position=position, timeout_seconds=5)
                    if mutate and step == 1:
                        if mutate == "replay":
                            position = None
                        sample.files["d0001.txt"] = b"tail"
                        with self.assertRaisesRegex(ExplorationError, "INTEGRITY"):
                            await search()
                        note(changed="d0001.txt", action=mutate, result="INTEGRITY")
                        return
                    page = await search()
                    if step == 0:
                        exp.before_test("scale")
                    if step in (0, 2):
                        self.assertEqual(await search(), page)
                    hits.extend(item.path for item in page.page.items)
                    progress.append(page.scanned)
                    position = exp.next_position("scale", sample.sha, receipt=page.receipt,
                                                 kept=len(page.page.items))
                    if position is None:
                        break
                self.assertEqual(progress, list(range(300, count, 300)) + [count])
                self.assertEqual(hits, ["d0701.txt"] if count == 1000 else [])
                self.assertEqual(page.no_match, count == 750)
                self.assertEqual(len(opens), 2)
                note(files=count, progress=progress, hits=hits, no_match=page.no_match)

            with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp, \
                    patch.object(service, "ReaderContainer", Memory), \
                    patch.object(service, "check_images", return_value={
                        "general": SimpleNamespace(available=True, image_id="id")}):
                ws = WorkspaceManager(WorkspaceConfig(data_dir=Path(tmp)))
                exp = RepositoryExploration(ws)
                sample.prepare(ws, "scale")
                try:
                    asyncio.run(exercise())
                finally:
                    ws.cleanup_workspace("scale")
