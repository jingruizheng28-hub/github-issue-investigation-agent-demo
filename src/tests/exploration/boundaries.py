"""Additional opt-in checks on owned, disposable copies, all serial."""
import asyncio
from dataclasses import replace
import os
import threading
import time
from unittest.mock import patch

from environment import WorkspaceManager
from environment.exploration import ExplorationError
from environment.exploration.channel import Attachment
from environment.sandbox.model import Fault

from .fixture import issue
from .support import OBSERVATIONS, RealCase, note, scenario, vacant


class BoundaryChecks(RealCase):
    @scenario
    async def test_R6_01_live_proof(self):
        ref, repo = self.prepare({"a.txt": "term\n" * 25})
        first = await self.reader.search_batch(*ref, query="term", timeout_seconds=5)
        pos = self.advance(ref, first)
        with self.assertRaises(ExplorationError):
            await self.reader.search_batch(ref[0], "a" * 40, query="term",
                                           timeout_seconds=5, position=pos)
        after = await self.reader.search_batch(*ref, query="term", timeout_seconds=5, position=pos)
        self.assertEqual(after.page.items[0].start_line, 11)
        self.assertEqual(len(self.ledger()), 1)
        # An equal-looking but independently constructed manifest has no lease.
        with patch.dict(self.ws._manifests, {ref[0]: replace(self.ws.manifest(ref[0]))}):
            with self.assertRaises(ExplorationError):
                await self.reader.list_batch(*ref, timeout_seconds=5)
        self.assertTrue(self.ledger()[-1]["released_at"])

        again = await self.reader.list_batch(*ref, timeout_seconds=5)
        self.assertEqual(len(again.page.items), 1)
        head = repo / ".git" / "HEAD"  # Synthetic detached marker. No Git database.
        old = head.stat()
        head.write_bytes(("e" * 40 + "\n").encode())
        os.utime(head, ns=(old.st_atime_ns, old.st_mtime_ns))
        with self.assertRaises(ExplorationError):
            await self.reader.list_batch(*ref, timeout_seconds=5)
        self.assertTrue(self.ledger()[-1]["released_at"])
        with self.assertRaises(ExplorationError):
            self.reader.before_test("no-such-task")
        note(preserved_on_wrong_commit=11, equal_manifest_denied=True,
             wrong_detached_marker_denied=True, unknown_handoff_denied=True)

    @scenario
    async def test_R6_02_hardlink_and_reparse(self):
        ref, repo = self.prepare({"src/demo.py": "ordinary"})
        self.assertTrue(repo.resolve().is_relative_to(self.tmp))
        alias = repo / "alias.py"
        original = repo / "src/demo.py"
        os.link(original, alias)
        try:
            with self.assertRaises(ExplorationError):
                await self.reader.list_repository_files(*ref, timeout_seconds=5)
            self.assertFalse(self.ledger())
        finally:
            self.assertTrue(alias.samefile(original) and not alias.is_symlink())
            alias.unlink()
        if os.name != "nt":
            # Adding/removing a hard link changes ctime on Linux.
            self.ws.cleanup_workspace(ref[0])
            ref, repo = self.prepare({"src/demo.py": "ordinary"}, "pr6-link")
        first = await self.reader.list_repository_files(*ref, timeout_seconds=5)
        self.assertEqual(first.items[0].path, "src/demo.py")
        live, backup = repo / "src", repo / "held"
        alternate = repo / "alternate"
        alternate.mkdir()
        (alternate / "demo.py").write_bytes(b"forbidden")
        self.assertEqual(live.resolve().parent, repo.resolve())
        self.assertFalse(backup.exists())
        live.rename(backup)
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(alternate), str(live))
                self.assertTrue(live.is_junction())
            else:
                live.symlink_to(alternate, target_is_directory=True)
            with patch.object(Attachment, "call", side_effect=AssertionError) as channel:
                with self.assertRaises(ExplorationError):
                    await self.reader.read_file(*ref, path="src/demo.py", start_line=1,
                                                end_line=1, timeout_seconds=5)
                channel.assert_not_called()
            self.assertTrue(self.ledger()[-1]["released_at"])
        finally:
            if live.is_junction() or live.is_symlink():
                self.assertEqual(live.resolve(), alternate.resolve())
                if live.is_junction():
                    live.rmdir()
                else:
                    live.unlink()
            self.assertFalse(live.exists())
            self.assertEqual(backup.resolve().parent, repo.resolve())
            backup.rename(live)
        note(hardlink="rejected before registration", after_first_read="rejected before attach",
             redirection="junction" if os.name == "nt" else "symlink")

    @scenario
    async def test_R6_03_masked_ranking(self):
        marker = "syntheticvalue"
        samples = {
            "a.txt": 'visible\ntoken = "ignored"\n',
            "b.txt": 'visible\n"credentials": ["one",\n   "' + marker + '"]',
            "c.py": 'visible\nAPI_KEY = ("one"\n   "' + marker + '")',
            "d.py": "visible\naccess_token_value = '" + marker + "'",
            "e.ini": "visible\npassword: |\n  " + marker + "\n",
            "f.json": '{"visible":true,\n"Cookie":\n  "' + marker + '",\n"label":"ordinary"}',
        }
        hints = 'api_key = "' + marker + '"\n{"cookie":\n "' + marker + '"}'
        ref, _ = self.prepare(samples, hints=issue(hints))
        self.assertFalse(self.reader._states[ref[0]].terms)
        for name in tuple(samples)[1:]:
            n = 2 if name == "d.py" else 3
            read = await self.reader.read_batch(*ref, path=name, start_line=n, end_line=n,
                                                timeout_seconds=5)
            self.assertEqual(read.page.items[0].text, "[redacted]")
            self.assertTrue(read.text_clipped)
        batch = await self.reader.search_batch(*ref, query=marker, limit=1, timeout_seconds=5)
        self.assertTrue(batch.no_match)
        self.assertIsNone(self.advance(ref, batch))
        ordinary = await self.reader.search_batch(*ref, query="ordinary", timeout_seconds=5)
        self.assertEqual([(x.path, x.start_line) for x in ordinary.page.items], [("f.json", 4)])
        self.assertIsNone(self.advance(ref, ordinary))
        # Compare every visible item, rank and page count to a clean expectation.
        order, position, pages = [], None, 0
        while True:
            current = await self.reader.search_batch(*ref, query="visible", limit=2,
                                                      position=position, timeout_seconds=5)
            pages += 1
            order.extend((x.path, x.start_line) for x in current.page.items)
            position = self.advance(ref, current)
            if position is None:
                break
            self.assertLess(pages, 4)
        self.assertEqual(order, [(name, 1) for name in sorted(samples)])
        self.assertEqual(pages, 3)
        self.assertNotIn(marker, str(OBSERVATIONS))
        note(rank=order, pages=pages, hidden_matches=0, hidden_following=False,
             redacted_reads=len(samples) - 1, hidden_issue_terms=0, ordinary_line=4)

    @scenario
    async def test_R6_08_hits_and_bytes(self):
        files = {"a.py": "match\n" * 136, "b.py": "match\n"}
        ref, _ = self.prepare(files)
        position = None
        found, boundaries = [], []
        for _ in range(20):
            batch = await self.reader.search_batch(*ref, query="match", limit=20,
                                                     position=position, timeout_seconds=5)
            boundaries.append([batch.scanned, batch.next_line, batch.more_items, batch.more_files])
            found.extend((s.path, s.start_line) for s in batch.page.items)
            position = self.advance(ref, batch)
            if not position:
                break
        self.assertIsNone(position)
        self.assertEqual(found, [("a.py", i) for i in range(1, 137)] + [("b.py", 1)])
        self.assertEqual(boundaries[0], [0, 65, True, True])
        self.assertIn([0, 129, False, True], boundaries)
        self.assertEqual(boundaries[-1], [2, 1, False, False])
        self.ws.cleanup_workspace(ref[0])
        # Four exact-MiB excluded blobs still consume the 4 MiB batch allowance.
        files = {f"a{i}.txt": b"\0" * (1 << 20) for i in range(4)}
        files["last.md"] = "match"
        ref, _ = self.prepare(files, "pr6-bytes")
        batch = await self.reader.search_batch(*ref, query="match", timeout_seconds=5)
        self.assertEqual((batch.reason, batch.scanned, batch.excluded_binary), ("byte_slice", 4, 4))
        self.assertTrue(batch.more_files and not batch.no_match)
        complete = await self.reader.search_batch(*ref, query="match", position=self.advance(ref, batch),
                                                  timeout_seconds=5)
        self.assertEqual(complete.page.items[0].path, "last.md")
        note(unique_hits=len(found), boundaries=boundaries, byte_limit=4 << 20, counted_binary=4,
             resumed_path="last.md")

    @scenario
    async def test_R6_09_revalidate_empty(self):
        ref, repo = self.prepare({"hello.py": "initial"})
        empty = await self.reader.search_batch(*ref, query="absent", timeout_seconds=5)
        self.assertTrue(empty.no_match)
        file = repo / "hello.py"
        old = file.stat()
        file.write_bytes(b"absent!")
        os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(old.st_size, file.stat().st_size)
        with self.assertRaisesRegex(ExplorationError, "INTEGRITY"):
            await self.reader.search_batch(*ref, query="absent", timeout_seconds=5)
        self.assertTrue(self.ledger()[-1]["released_at"])
        self.assertFalse(self.reader._states[ref[0]].pages._entries)
        note(empty_replay_after_mutation="denied", same_size_mtime=True, entries_after=0)

    @scenario
    async def test_R6_11_cold_handshake_and_interrupted_create(self):
        ref, _ = self.prepare({"x.py": "print('sample')"})
        real_create = self.engine.create
        created = []

        def lost_ack(*args):
            created.append(real_create(*args))
            raise Fault("CREATE_UNKNOWN", "Simulated lost acknowledgement")

        # The actual container exists but both the create reply and the first
        # lookup are unavailable. No start request was made.
        with patch.object(self.engine, "create", side_effect=lost_ack), \
             patch.object(self.engine, "locate", return_value=None):
            with self.assertRaisesRegex(ExplorationError, "RELEASE_PENDING"):
                await self.reader.list_batch(*ref, timeout_seconds=5)
            row, = self.ledger()
            self.assertEqual((row["started"], row["create_pending"], row["released_at"]),
                             (0, 1, None))
            self.assertEqual(row["cleanup_error"], "CREATE_UNCONFIRMED")
            self.assertFalse(vacant())
            with self.assertRaises(ExplorationError):
                self.reader.before_test(ref[0])
            self.assertFalse(self.ledger()[0]["released_at"])
        self.reader.before_test(ref[0])
        recovered, = self.ledger()
        self.assertEqual(recovered["container_id"], created[0])
        self.assertTrue(recovered["released_at"] and not recovered["create_pending"])
        self.assertTrue(vacant())

        original = Attachment._receive

        def wrong_hello(channel, budget):
            message = original(channel, budget)
            self.assertIn("ready", message)
            return {"ready": "different-program"}

        with patch.object(Attachment, "_receive", wrong_hello):
            with self.assertRaisesRegex(ExplorationError, "READER_START"):
                await self.reader.list_batch(*ref, timeout_seconds=5)
        latest = self.ledger()[-1]
        self.assertTrue(latest["released_at"] and latest["started"] is None)
        self.assertTrue(vacant())
        note(lookup="denied while create unresolved", recovered_by_nonce=created[0],
             invalid_hello="rejected", unknown_start=True, recovered=True)

    @scenario
    async def test_R6_11_loss_and_recovery(self):
        ref, repo = self.prepare({"q.py": "term\n" * 32}, "pr6-loss")
        batch = await self.reader.search_batch(*ref, query="term", timeout_seconds=5)
        state = self.reader._states[ref[0]]
        connection = state.container.channel
        connection.close()
        self.assertIsNotNone(connection.process.poll())
        with self.assertRaisesRegex(ExplorationError, "READER_LOST"):
            await self.reader.search_batch(*ref, query="term", timeout_seconds=5)
        self.assertTrue(self.ledger()[-1]["released_at"])
        with self.assertRaisesRegex(ExplorationError, "INVALID_POSITION"):
            self.advance(ref, batch)
        restored = await self.reader.search_batch(*ref, query="term", timeout_seconds=5)
        self.assertEqual(restored.page, batch.page)
        self.assertNotEqual(restored.receipt, batch.receipt)
        # Simulate process death by dropping the pipe and OS lease, leaving
        # the genuine, still-unreleased SQLite record and Docker container.
        state.container.channel.close()
        self.assertFalse(vacant())
        old_id = self.ledger()[-1]["execution_id"]
        self.ws._live.pop(ref[0]).close()
        recovered = WorkspaceManager(self.ws.config)
        rows = self.ledger()
        self.assertTrue(rows[-1]["released_at"])
        self.assertFalse(recovered.registry.current())
        self.assertFalse(repo.exists())
        self.assertTrue(vacant())
        self.assertEqual((rows[-1]["execution_id"], rows[-1]["error_code"]), (old_id, "INTERRUPTED"))
        # Forget the original process's now-stale object only after the second
        # manager proved both physical release and archival.
        with self.assertRaises(ExplorationError):
            self.advance(ref, restored)
        self.reader._states.pop(ref[0])
        self.ws.cleanup_workspace(ref[0])
        note(lost_attachment="rejected", old_receipt="revoked",
             restarted_execution=old_id, startup_status="INTERRUPTED", repo_removed=True)

    @scenario
    async def test_R6_11_queue_cleanup_and_reserve(self):
        ref, repo = self.prepare({"normal.py": "line\n" * 32})
        with self.reader.testing(ref[0]):
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                await self.reader.list_batch(*ref, timeout_seconds=.06)
            waited = time.monotonic() - start
            self.assertTrue(.04 <= waited < .6)
        self.assertFalse(self.ledger())
        with patch.object(self.ws, "_remaining", return_value=20), \
             patch.object(self.ws, "_usable", return_value=90):
            with self.assertRaises(TimeoutError):
                await self.reader.list_batch(*ref, timeout_seconds=5)
        self.assertFalse(self.ledger())

        first = await self.reader.search_batch(*ref, query="line", timeout_seconds=5)
        seen = threading.Event()
        receive = Attachment._receive

        def hold(channel, budget):
            receive(channel, budget)
            seen.set()
            while True:
                time.sleep(.005)
                budget.check()

        with patch.object(Attachment, "_receive", hold):
            job = asyncio.create_task(self.reader.read_file(*ref, path="normal.py",
                                                            start_line=1, end_line=10,
                                                            timeout_seconds=5))
            self.assertTrue(await asyncio.to_thread(seen.wait, 3))
            await asyncio.to_thread(self.ws.cleanup_workspace, ref[0])
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertFalse(repo.exists())
        self.assertTrue(self.ledger()[-1]["released_at"])
        self.assertFalse(self.reader._states)
        with self.assertRaises(ExplorationError):
            self.advance(ref, first)
        note(queue_ms=round(waited * 1000), consumed_reserve=False,
             cleanup_during_active_read=True, result_discarded=True, stale_receipt_denied=True)

    @scenario
    async def test_R6_11_active_cutoff(self):
        files = {"a.txt": "term\n" * 21, "z.txt": "abcdefg\n" * 120000}
        ref, _ = self.prepare(files, "pr6-cutoff")
        # A small warm-up read uses the same live process.
        first = await self.reader.read_batch(*ref, path="a.txt", start_line=1, end_line=1,
                                             timeout_seconds=5)
        sent = threading.Event()
        start = []
        call = Attachment.call
        send = Attachment._send

        def confirm(channel, frame):
            send(channel, frame)
            sent.set()

        def shrink(channel, budget, **request):
            # Simulate the trusted task clock reporting 40 ms left immediately
            # before the actual frame. No artificial delay or fake reply.
            with patch.object(budget, "provider", return_value=.040):
                budget.tighten()
                start.append(time.monotonic())
                return call(channel, budget, **request)

        with patch.object(Attachment, "call", shrink), patch.object(Attachment, "_send", confirm):
            with self.assertRaises(TimeoutError):
                await self.reader.search_batch(*ref, query="no_match_here", timeout_seconds=5)
        elapsed = round((time.monotonic() - start[0]) * 1000)
        self.assertTrue(sent.is_set())
        row, = self.ledger()
        self.assertEqual((row["status"], row["error_code"]), ("timed_out", "TIME_LIMIT"))
        self.assertTrue(row["released_at"] and vacant())
        self.assertEqual(list(self.reader._states[ref[0]].pages._entries), [first.receipt])
        note(remaining_on_send_ms=40, real_request_sent=True, elapsed_with_cleanup_ms=elapsed,
             previous_receipt_preserved=True, unconfirmed_results=0, slot_empty_after=True)

    @scenario
    async def test_R6_11_recheck_mount_policy_and_registration(self):
        ref, _ = self.prepare({"a.txt": "known"})
        await self.reader.list_batch(*ref, timeout_seconds=5)
        locate = self.engine.locate
        seen = []

        def altered_report(execution, deadline):
            info = locate(execution, deadline)
            if not seen:
                seen.append(info["Id"])
                # Only the inspection result is altered. Actual permissions stay fixed.
                info["HostConfig"]["ReadonlyRootfs"] = False
            return info

        with patch.object(self.engine, "locate", side_effect=altered_report), \
             patch.object(Attachment, "call", side_effect=AssertionError) as pipe:
            with self.assertRaisesRegex(ExplorationError, "ISOLATION_ERROR"):
                await self.reader.list_batch(*ref, timeout_seconds=5)
            pipe.assert_not_called()
        self.assertTrue(self.ledger()[-1]["released_at"])

        real_pending = self.ws.registry.pending_execution
        call = Attachment.call
        after_reply = threading.Event()

        def delivered(channel, budget, **request):
            result = call(channel, budget, **request)
            after_reply.set()
            return result

        def altered_ledger(row):
            active = real_pending(row)
            if active and after_reply.is_set():
                return {**active, "commit_id": "a" * 40}
            return active

        with patch.object(self.ws.registry, "pending_execution", side_effect=altered_ledger), \
             patch.object(Attachment, "call", delivered):
            with self.assertRaisesRegex(ExplorationError, "REGISTRATION_CHANGED"):
                await self.reader.search_batch(*ref, query="known", timeout_seconds=5)
        self.assertTrue(after_reply.is_set())
        self.assertTrue(self.ledger()[-1]["released_at"])
        self.assertFalse(self.reader._states[ref[0]].pages._entries)
        note(changed_running_policy="blocked before request",
             changed_registration="blocked after real reply", revoked_pages=True)


class PureReadChecks(RealCase):
    use_catalog = False

    @scenario
    async def test_R6_10_no_catalog_or_discovery(self):
        self.assertIsNone(self.ws.catalog)
        ref, _ = self.prepare({"src/module.py": "def compute():\n    return 1",
                               "sitecustomize.py": "raise RuntimeError('never load me')",
                               "os.py": "raise SystemExit(100)",
                               "check_auto.py": "raise SystemExit(100)"},
                              hints=issue("compute", "Please run everything"))
        self.assertFalse(self.ledger())
        page = await self.reader.search_code(*ref, query="compute", timeout_seconds=5)
        self.assertEqual([(s.path, s.start_line) for s in page.items], [("src/module.py", 1)])
        row, = self.ledger()
        self.assertEqual((row["operation"], row["group_id"]), ("EXPLORE", None))
        self.assertEqual(row["image_id"], self.reader._images["general"].image_id)
        self.reader.before_test(ref[0])
        self.assertTrue(self.ledger()[-1]["released_at"])
        note(catalog=False, discovery=False, loaded_project=False, selected_role="general",
             images={role: dict(id=img.image_id, available=img.available, python=img.python)
                     for role, img in self.reader._images.items()})
