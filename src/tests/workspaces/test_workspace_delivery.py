"""R2 checks the physical checkout once, before handing it to Runtime."""

import os
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from environment.checkout import Checkout, run_process
from .support import Clock, WorkspaceCase, git, note


class Delivery(WorkspaceCase):
    def test_R2_case_collisions(self):
        self.init()
        # Write both index entries without requiring a case-sensitive source filesystem.
        for same in (True, False):
            with self.subTest(same=same):
                task = "same" if same else "different"
                data = {"VERSION.txt": "V1", "version.txt": "V1" if same else "V2"}
                for name, content in data.items():
                    (self.source / "input").write_text(content)
                    blob = git(self.source, "hash-object", "-w", "input")
                    git(self.source, "-c", "core.ignorecase=false", "update-index",
                        "--add", "--cacheinfo", f"100644,{blob},{name}")
                git(self.source, "commit", "-m", task)
                sha = git(self.source, "rev-parse", "HEAD")
                self.assertEqual(set(git(self.source, "ls-tree", "--name-only", sha).splitlines()),
                                 set(data))
                # Probe the same volume on which the task folders are allocated.
                probe = self.root / "probe"
                probe.mkdir()
                for name, content in data.items():
                    (probe / name).write_text(content)
                names = {p.name for p in probe.iterdir()}
                for entry in probe.iterdir():
                    entry.unlink()
                probe.rmdir()
                note(same_content=same, tree=sorted(data), representable=names == set(data))
                if names == set(data):
                    repo = self.verified(self.prepare(task), sha)
                    self.assertEqual({k: (repo / k).read_text() for k in data}, data)
                    self.manager.cleanup_workspace(task)
                else:
                    with self.fails("VERSION_ERROR"):
                        self.prepare(task)
                    self.assertNotIn("ready", self.stages(task))
                    self.archived(task, "failed")
                self.assertFalse(list(self.root.iterdir()))

    def test_R2_whitespace_and_marker_in_source(self):
        self.init()
        directory = self.source / " leading folder"
        directory.mkdir()
        names = [" leading name.txt", "two words.txt", "中文.txt", ".workspace.json"]
        if os.name != "nt":
            names.extend(["trailing ", "new\nline"])
        for name in names:
            (directory / name).write_bytes(b"content")
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "whitespace")
        result = self.prepare()
        repo = self.verified(result, git(self.source, "rev-parse", "HEAD"))
        self.assertEqual({f.name for f in (repo / directory.name).iterdir()}, set(names))
        stages = self.stages()
        self.assertLess(stages.index("verify"), stages.index("manifest"))
        self.assertLess(stages.index("manifest"), stages.index("status"))
        self.assertLess(stages.index("status"), stages.index("ready"))
        self.manager.cleanup_workspace("task")
        self.archived()

    def test_R2_missing_extra_case_and_dirty(self):
        self.versions()
        original = Checkout._run
        for mode in ("missing", "extra", "case", "tracked", "staged"):
            def mutate(checkout, stage, args, timeout):
                result = original(checkout, stage, args, timeout)
                if stage == "verify":
                    file = checkout.repo / "version.txt"
                    if mode == "missing":
                        file.unlink()
                    elif mode == "extra":
                        (checkout.repo / "unexpected").write_bytes(b"extra")
                    elif mode == "case":
                        file.rename(file.with_name("temp")).rename(file.with_name("VERSION.txt"))
                    else:
                        file.write_bytes(b"changed bytes")
                        if mode == "staged":
                            git(checkout.repo, "add", "version.txt")
                return result

            with self.subTest(mode=mode), patch.object(Checkout, "_run", mutate):
                with self.fails("VERSION_ERROR"):
                    self.prepare(mode)
                self.assertNotIn("ready", self.stages(mode))
                row = self.archived(mode, "failed")
                stage = "status" if mode in ("tracked", "staged") else "manifest"
                self.assertIn(stage, row["error_message"])
                self.assertFalse(list(self.root.iterdir()))

    def test_R2_validation_command_errors_and_time(self):
        self.versions()
        for operation in ("ls-tree", "status"):
            for failure in ("exit", "step", "phase", "runtime"):
                clock = Clock()
                limit = 2 if failure == "runtime" else 100
                manager = self.new_manager(clock=clock, usable_seconds=lambda _: limit - clock())
                task = f"{operation}-{failure}"

                def intercept(args, cwd, env, remaining, sample):
                    if operation not in args:
                        return run_process(args, cwd, env, remaining, sample)
                    self.assertEqual(remaining(), min(limit, 3))
                    clock.seconds += {"exit": 0, "step": 3, "phase": 20, "runtime": 2}[failure]
                    return CompletedProcess(args, 128, b"", b"private-diagnostic")

                code = "GIT_ERROR" if failure == "exit" else "WORKSPACE_TIMEOUT"
                with self.subTest(task=task), patch("environment.checkout.run_process", intercept):
                    with self.fails(code):
                        self.prepare(task, manager=manager)
                    self.assertNotIn("ready", self.stages(task))
                    error = self.archived(task, "failed")["error_message"]
                    self.assertNotIn("private-diagnostic", error)
                    self.assertFalse(list(self.root.iterdir()))

    def test_R2_switch_to_another_clean_commit_before_status(self):
        first, second = self.versions()
        original = Checkout._run
        observed = []

        def switch(checkout, stage, args, timeout):
            if stage == "status":
                self.assertEqual(self.stages()[-1], "manifest")
                self.assertEqual(git(checkout.repo, "rev-parse", "HEAD"), first)
                git(checkout.repo, "checkout", "--quiet", "--detach", second)
                self.assertEqual((checkout.repo / "version.txt").read_text(), "V2")
                self.assertEqual(git(checkout.repo, "status", "--porcelain"), "")
            output = original(checkout, stage, args, timeout)
            if stage == "status":
                observed.append(output)
            return output

        with patch.object(Checkout, "_run", switch), self.fails("VERSION_ERROR"):
            self.prepare(version=first)
        self.assertEqual(len(observed), 1)
        self.assertIn("# branch.oid " + second, observed[0].splitlines())
        self.assertEqual(self.stages().count("verify"), 1)
        self.assertNotIn("ready", self.stages())
        event = self.events[-1]
        self.assertEqual((event["failed_stage"], event["expected"], event["actual"]),
                         ("status", first, second))
        row = self.archived(status="failed")
        self.assertIn("final HEAD", row["error_message"])
        self.assertEqual(row["commit_id"], second)
        self.assertFalse(list(self.root.iterdir()))
        note(selected=first, observed=second, clean=True, ready=False)

    def test_R2_unverifiable_final_status(self):
        _, latest = self.versions()
        oid = "# branch.oid " + latest + "\n"
        for task, report in (("missing", "# branch.head (detached)\n"),
                             ("short", "# branch.oid " + latest[:7] + "\n"),
                             ("initial", "# branch.oid (initial)\n"),
                             ("duplicate", oid + oid),
                             ("unexpected", oid + "unknown record\n")):
            def intercept(args, cwd, env, remaining, sample):
                if "status" in args:
                    return CompletedProcess(args, 0, report.encode(), b"")
                return run_process(args, cwd, env, remaining, sample)

            with self.subTest(task=task), patch("environment.checkout.run_process", intercept):
                with self.fails("VERSION_ERROR"):
                    self.prepare(task)
                self.assertNotIn("ready", self.stages(task))
                self.assertIn("[status]", self.archived(task, "failed")["error_message"])
                self.assertFalse(list(self.root.iterdir()))

    def test_R2_unsupported_git_entry(self):
        first, _ = self.versions()
        git(self.source, "update-index", "--add", "--cacheinfo", f"160000,{first},nested")
        git(self.source, "commit", "-m", "gitlink")
        with self.fails("VERSION_ERROR"):
            self.prepare()
        self.assertIn("manifest", self.archived(status="failed")["error_message"])
        self.assertFalse(list(self.root.iterdir()))

    def test_R4_read_does_not_repeat_delivery_checks(self):
        self.versions()
        result = self.prepare()
        (Path(result.workspace_path) / "version.txt").write_text("local change")
        with patch("environment.checkout.run_process") as process:
            with self.manager.use_workspace("task") as repo:
                self.assertEqual((repo / "version.txt").read_text(), "local change")
            process.assert_not_called()
        self.manager.cleanup_workspace("task")
