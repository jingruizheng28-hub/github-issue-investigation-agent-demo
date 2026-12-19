"""Exercise the installed PR6 binding with local engine replies only."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from environment.exploration.service import ExplorationError, RepositoryExploration
from environment.sandbox import images
from environment.sandbox.docker import DockerEngine
from environment.sandbox.model import Fault
from phase2_runtime.runner import _services
from phase2_runtime.safety import Blocked
from .support import CONTROL, ISSUE, REPO, SHA, BudgetLink, Target, temporary

IDS = {role: "sha256:" + str(i) * 64 for i, role in enumerate(images.ROLES, 1)}


class BindingTests(TestCase):
    def start(self, roles=images.ROLES, mode="ok", tests=False):
        self.calls = []
        root = self.enterContext(temporary())
        base = Path(__file__).resolve().parents[2] / "sandbox_images"

        def image(engine, tag, deadline):
            role = tag.split("/")[-1].split(":")[0]
            if mode == "missing" and role == "general":
                raise Fault("IMAGE_MISSING", "missing")
            return dict(Id=IDS[role], Os="linux", Architecture="amd64",
                        Config=dict(Labels={images.ROLE: role}))

        def probe(engine, role, ident, deadline):
            self.calls.append((role, ident))
            if role == "general":
                if mode == "timeout":
                    raise Fault("TIME_LIMIT", "timeout")
                if mode == "unknown":
                    raise OSError
                if mode == "empty":
                    return None
            scripts = {p.relative_to(base).as_posix(): sha256(p.read_bytes()).hexdigest()
                       for p in base.rglob("*.py")}
            versions = dict(line.split()[0].split("==") for layer in dict.fromkeys(("general", role))
                            for line in (base / (layer + ".lock")).read_text("utf8").splitlines())
            return dict(package="_issue_agent_runtime", scripts=scripts, python="3.12.10",
                        versions=versions, import_errors=[])

        control = replace(CONTROL, images=tuple(IDS[r] for r in roles), tests_permitted=tests)
        with patch.object(DockerEngine, "identity", return_value="1"*40), \
                patch.object(DockerEngine, "image", image), patch.object(DockerEngine, "probe", probe), \
                patch.object(DockerEngine, "create") as create:
            try:
                return _services(Target(REPO, ISSUE, SHA, tests), control, BudgetLink("test"), Path(root))
            finally:
                create.assert_not_called()

    def test_read_only(self):
        for roles in (images.ROLES, ("general",)):
            with self.subTest(roles=roles):
                port, receipts = self.start(roles)
                self.assertEqual(self.calls, [(r, IDS[r]) for r in roles])
                self.assertIsNone(port.workspaces.catalog)
                self.assertIsNone(port.catalog)
                self.assertFalse(receipts.allow_tests)
                self.assertIs(receipts.sandbox.workspaces, port.workspaces)
                self.assertIs(port.exploration._images["general"], receipts.images["general"])
                self.assertEqual(set(port.exploration._images), {"general"})

    def test_catalog(self):
        port, receipts = self.start(tests=True)
        self.assertEqual(self.calls, list(IDS.items()))
        self.assertIs(port.catalog.sandbox, receipts)
        for role in IDS:
            self.assertIs(port.exploration._images[role], receipts.images[role])

    def test_no_general(self):
        for roles, mode in [(("data",), "ok"), (images.ROLES, "missing")]:
            with self.subTest(mode=mode), self.assertRaises((Blocked, ExplorationError)):
                self.start(roles, mode)

    def test_unknown_stops_dispatch(self):
        for mode in ("timeout", "unknown", "empty"):
            with self.subTest(mode=mode):
                with self.assertRaises((Blocked, ExplorationError)):
                    self.start(mode=mode)
                self.assertEqual(self.calls, [("general", IDS["general"])])

    def test_equal_copy_is_not_same_image(self):
        bind = RepositoryExploration._with_approved_sandbox

        def substitute(ws):
            sandbox, reader = bind(ws)
            reader._images["general"] = replace(reader._images["general"])
            return sandbox, reader

        with patch.object(RepositoryExploration, "_with_approved_sandbox", substitute), \
                self.assertRaises(Blocked):
            self.start()

