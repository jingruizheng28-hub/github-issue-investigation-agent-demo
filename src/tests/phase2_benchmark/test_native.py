from pathlib import Path
from unittest import TestCase
from tempfile import TemporaryDirectory

from phase2_runtime import runner, admission, verification, safety, SCHEMA_VERSION
from phase2_runtime.lifecycle import BudgetLink
from tests.phase2_runtime.support import RID, TID, CONTROL
from tests.fakes import SHA
from phase2_benchmark import records
from phase2_benchmark.storage import Invalid


class Native(TestCase):
    def test_environment_failure(self):
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            path = Path(tmp) / RID
            path.mkdir()
            repo = 'https://github.com/' + CONTROL.repository
            target = admission.Target(repo, repo + '/issues/7', SHA, False)
            start = dict(run_id=RID, task_id=TID, schema_version=SCHEMA_VERSION,
                         issue_number=7, approved_commit=SHA, allow_tests=False)
            safety.put(path, 'started.json', safety.encode(start))
            versions = admission.versions()
            versions.update(pr6=CONTROL.pr6, pr7=CONTROL.pr7, source_sha256='a'*64,
                            dependency_sha256=admission.dependency_files())
            runner._record(path, start, target, CONTROL, versions, BudgetLink(TID),
                           None, None, None, [], [], [], None, None, {}, 'environment_setup', None)
            self.assertEqual(verification.verify(path)['outcome'], 'incomplete')
            before = verification.verified_snapshot(path)
            bundle = records.import_record(path)
            self.assertEqual(bundle.run['failure_stage'], 'environment_setup')
            self.assertIsNone(bundle.report)
            self.assertEqual(before, verification.verified_snapshot(path))
            from phase2_benchmark import journal, plan, engine, native
            from .test_serial import unopened_config
            batch = Path(tmp) / "batch"
            frozen = plan.prepare(batch, unopened_config())
            slot = frozen["slots"][0]
            ticket = batch / "pr7" / slot["ticket"]
            entry = journal.start(batch, frozen, slot)
            ticket.mkdir()
            path = path.rename(ticket / RID)
            self.assertEqual(native.capture_ticket(ticket), (before, {}))
            journal.finish(batch, slot, entry, ticket, "returned")
            _, rows = engine.evaluate(batch)
            self.assertEqual(len(rows), 10)
            self.assertFalse(any(r["actual"] for r in rows))
            self.assertIn("native_custody_missing", rows[0]["reasons"])
            self.assertTrue(engine.blocks_successor(rows[0]))
            safety.put(path, 'extra.json', b'{}')
            with self.assertRaises(Invalid):
                records.import_record(path)
            self.assertIn("record_changed", engine.evaluate(batch)[1][0]["reasons"])

    def test_disabled_host(self):
        import asyncio
        from phase2_benchmark import plan, dispatch
        from .test_serial import unopened_config
        from phase2_benchmark.storage import fingerprint
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            root = Path(tmp)
            batch = root / "draft"
            p = plan.prepare(batch, unopened_config())
            slot = p["slots"][0]
            grant = dispatch.Grant(fingerprint(p), slot["ticket"], slot["input_sha256"],
                                   True, True, True, True)
            entry = dispatch.NativeHost(Path("phase2_runtime/control.example.json").absolute(),
                                        root, root, root, root)
            with self.assertRaisesRegex(Invalid, "missing_environment_permitted"):
                asyncio.run(dispatch.dispatch_one(batch, entry, grant))
            self.assertFalse(list((batch / "journal").iterdir()))
            self.assertFalse(list((batch / "pr7").iterdir()))
            dispatch._claim(root, batch, p, slot)
            with self.assertRaisesRegex(Invalid, "host_release_unverified"):
                dispatch._claim(root, batch, p, p["slots"][1])

    def test_registration(self):
        from phase2_benchmark import native, samples
        card = samples.cards()["cards"]["csv"]
        for key in ("adapter_csv", "adapter_csv_002"):
            selected = ["plain", "quoted_comma"]
            plan = dict(entry="csv_parser.decode", modules=[], selected=selected,
                        source="csv_parser.py", source_hash=samples.manifest("csv")["csv_parser.py"],
                        kind="builtin_template")
            audit = dict(plans={key: plan}, catalog=dict(entries=[dict(test_id=key)]))
            target = dict(catalog=[dict(test_id=key, entry=plan["entry"], cases=selected.copy())])
            self.assertEqual(native.catalog("csv", card, target, audit)[key]["cases"], selected)
            selected.reverse()
            with self.assertRaises(Invalid):
                native.catalog("csv", card, target, audit)

    def test_actual_scope(self):
        from phase2_benchmark.native import check_execution
        group = dict(cases=["plain", "quoted_comma"])
        t = dict(test_id="group", execution_id="one", saved=dict(test_outcome="passed"), b_result=None)
        receipt = dict(test_id="group", attributed=True, execution_id="one",
                       plan=dict(selected=group["cases"]), ran=group["cases"].copy(),
                       status="completed", scope_verified=True, final_cases=2,
                       cases=[dict(test=k, category="passed") for k in group["cases"]])
        self.assertEqual(len(check_execution(t, receipt, group)), 2)
        receipt["ran"].reverse()
        with self.assertRaisesRegex(Invalid, "native_case_order"):
            check_execution(t, receipt, group)
        receipt["ran"].reverse()
        receipt["cases"][0]["category"] = "failures"
        with self.assertRaisesRegex(Invalid, "native_assertion"):
            check_execution(t, receipt, group)



class NativeRead(TestCase):
    def test_projection(self):
        from dataclasses import asdict, replace
        from agent.context import EvidenceRecord, digest
        from phase2_benchmark import samples
        from phase2_benchmark.evidence import _source_proof

        path = "catalog_service.py"
        lines = samples.public_file("api", "repo/" + path).splitlines()
        card = {"locations": {str(n): dict(path=path, lines=[n]) for n in (11, 22, 23)}}
        for start, end in ((9, 12), (9, 23), (10, 23)):
            text = "\n".join(lines[start - 1:end])
            source = digest(dict(source_type="file", path=path, start_line=start,
                                 end_line=end, text=text))
            size = len(text)
            clipped = size > 512
            display = text[:501] + "[truncated]" if clipped else text
            e = EvidenceRecord("read.0", TID, "example/repo", SHA, "read_file", "read",
                               "file", path, start, end, None, None, display, "",
                               digest(["example/repo", SHA, "read_file", source, None]))
            origin = dict(matches=True, sanitized=False, source_sha256=source, raw_chars=size,
                          original_chars=size, tool_chars=size, text_shortened=False)
            row = dict(asdict(e), origin=origin, truncated=clipped,
                       projection_clipped=clipped, tool_excerpt_chars=size)
            _, facts = _source_proof("api", e, row, card)
            self.assertEqual(set(facts), {"11", "22"} if clipped else {"11"})
            for change in (dict(projection_clipped=not clipped), dict(tool_excerpt_chars=size-1),
                           dict(start_line=start+1), dict(origin=dict(origin, matches=False)),
                           dict(origin=dict(origin, source_sha256="0"*64)),
                           dict(origin=dict(origin, original_chars=size+1)),
                           dict(origin=dict(origin, sanitized=True))):
                with self.subTest(start=start, end=end, keys=list(change)), self.assertRaises(Invalid):
                    _source_proof("api", e, dict(row, **change), card)
            if clipped:
                with self.assertRaises(Invalid):
                    _source_proof("api", e, dict(row, truncated=False), card)
                for bad in ("!" + display[1:], display[:-1], text[1:502] + "[truncated]"):
                    with self.assertRaises(Invalid):
                        _source_proof("api", replace(e, excerpt=bad), dict(row, excerpt=bad), card)
