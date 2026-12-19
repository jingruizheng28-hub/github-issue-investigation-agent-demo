from dataclasses import replace
from subprocess import CompletedProcess
from unittest.mock import patch

from environment.checkout import Checkout, run_process
from environment.config import MB
from .support import FILES, PAGINATION, Clock, WorkspaceCase, git, note


class Integration(WorkspaceCase):
    def test_I01_pagination_source_only(self):
        original, sha = self.pagination()
        result = self.prepare()
        self.assertIsNone(result.requested_version)
        repo = self.verified(result, sha)
        self.assertEqual({p.name for p in repo.iterdir()}, {".git", *FILES})
        self.assertEqual({f: (repo / f).read_bytes() for f in FILES}, original)
        self.manager.cleanup_workspace("task")
        self.assertFalse(repo.parent.exists())
        self.assertEqual({f: (PAGINATION / f).read_bytes() for f in FILES}, original)
        self.archived()
        note(files=sorted(original), original_unchanged=True)

    def test_I02_history_in_real_shallow_clone(self):
        first, second = self.versions()
        result = self.prepare(version=first)
        repo = self.verified(result, first, "V1")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), second)
        self.assertEqual(git(repo, "rev-parse", "--is-shallow-repository"), "true")
        self.assertIn("fetch", self.stages())
        self.assertNotIn("full_clone", self.stages())
        self.assertEqual(self.stages().count("remote"), 1)
        self.manager.cleanup_workspace("task")
        self.archived()

    def test_I03_same_commit_independent_copies(self):
        _, second = self.versions()
        a = self.verified(self.prepare("a"), second, "V2")
        b = self.verified(self.prepare("b"), second, "V2")
        self.assertNotEqual(a.parent, b.parent)
        self.assertFalse((a / "version.txt").samefile(b / "version.txt"))
        self.assertFalse((a / ".git").samefile(b / ".git"))
        self.assertEqual(len(self.db.current()), 2)
        self.manager.cleanup_workspace("a")
        self.manager.cleanup_workspace("b")

    def test_I04_pinned_across_remote_updates(self):
        _, second = self.versions()
        after = self.prepare("after")
        real = Checkout._run
        updates = []

        def move(checkout, stage, args, timeout):
            if stage == "clone":
                updates.append(self.commit("V3"))
            return real(checkout, stage, args, timeout)

        with patch.object(Checkout, "_run", move):
            before = self.prepare("before")
        self.assertEqual(len(updates), 1)
        self.assertEqual(self.stages("before").count("remote"), 1)
        self.assertIn("fetch", self.stages("before"))
        self.verified(self.prepare("new"), updates[0], "V3")
        self.verified(after, second, "V2")
        self.verified(before, second, "V2")
        for task in ("after", "before", "new"):
            self.manager.cleanup_workspace(task)

    def test_I05_policy_fallback_with_original_limits(self):
        first, _ = self.versions()
        config = replace(self.config, max_workspace_size_mb=64 / 1024)
        clock = Clock()
        manager = self.new_manager(config, clock=clock, sleep=clock.sleep)

        for mode in ("allowed", "time", "space"):
            commands = []

            def restrict(args, cwd, env, remaining, sample):
                commands.append(args)
                if "fetch" in args:
                    if mode == "time":
                        clock.seconds += 20
                    elif mode == "space":
                        (cwd / "overflow").write_bytes(b"x" * int(config.max_workspace_size_mb * MB))
                    else:
                        clock.seconds += 7
                    return CompletedProcess(args, 128, b"",
                                            b"Server does not allow request for unadvertised object")
                if "clone" in args and "--depth" not in args:
                    self.assertEqual(remaining(), 13)
                return run_process(args, cwd, env, remaining, sample)

            with self.subTest(mode=mode), patch("environment.checkout.run_process", restrict):
                if mode == "allowed":
                    result = self.prepare(mode, first, manager)
                    path = self.verified(result, first, "V1")
                    self.assertEqual(git(path, "rev-parse", "--is-shallow-repository"), "false")
                    manager.cleanup_workspace(mode)
                    self.archived(mode)
                else:
                    with self.fails("WORKSPACE_TIMEOUT" if mode == "time" else "RESOURCE_ERROR"):
                        self.prepare(mode, first, manager)
                    self.archived(mode, "failed")
                full = [c for c in commands if "clone" in c and "--depth" not in c]
                self.assertEqual(len(full), int(mode == "allowed"))
                self.assertEqual(sum("fetch" in c for c in commands), 1)
                self.assertEqual(clock.waits, [])

    def test_I06_clean_one_preserves_other(self):
        first, second = self.versions()
        a = self.verified(self.prepare("a", first), first, "V1")
        other = self.prepare("b")
        b = self.verified(other, second, "V2")
        old = dict(self.db.get("b"))
        self.manager.cleanup_workspace("a")
        self.manager.cleanup_workspace("a")
        self.archived("a")
        self.assertFalse(a.parent.exists())
        self.assertEqual(self.verified(other, second, "V2"), b)
        self.assertEqual(old, dict(self.db.get("b")))
        note(a_absent=True, b_unchanged=True)
        self.manager.cleanup_workspace("b")
        self.archived("b")

    def test_I07_trusted_retention_and_explicit_release(self):
        _, second = self.versions()
        manager = self.retained_manager("debug")
        result = self.prepare("debug", manager=manager)
        path = self.verified(result, second, "V2")
        manager.cleanup_workspace("debug")
        self.assertTrue(self.db.get("debug")["retained_for_debug"])
        self.assertNotIn("debug", manager._live)
        with self.fails("FILESYSTEM_ERROR"):
            with manager.use_workspace("debug"):
                self.fail("retained workspace used")
        self.prepare("normal", manager=manager)
        manager.cleanup_workspace("normal")
        self.archived("normal")
        restarted = self.new_manager()
        restarted.cleanup_workspace("debug")
        self.assertEqual((path / "version.txt").read_text(), "V2")
        with self.fails("DUPLICATE_TASK"):
            self.prepare("debug", manager=restarted)
        restarted.release_retained("debug")
        self.assertFalse(path.parent.exists())
        self.archived("debug")
