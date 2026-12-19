import json
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from agent.loop import AgentLoop, HypothesisStatus, StepStatus
from agent.orchestrator import _remember
from environment.sandbox import docker
from environment.sandbox.service import _Request


class Preflight(unittest.TestCase):
    def setUp(self):
        self.engine = docker.DockerEngine()
        self.request = NS(engine=self.engine, images={"role": NS(image_id="pin", available=True)})
        self.now = 0
        self.deadline = docker.Deadline(1, lambda: self.now)

    def query(self, **errors):
        barrier = threading.Barrier(2, timeout=3)
        workers = []
        finished = []

        def read(args, deadline, **kwargs):
            name = args[0]
            workers.append(threading.current_thread())
            try:
                self.assertIs(deadline, self.deadline)
                barrier.wait()
                if name in errors:
                    raise errors[name]
                if errors.get("expire"):
                    self.now = 2
                return b"a" * 36 if name == "info" else b'[{"Id":"pin"}]'
            finally:
                finished.append(name)

        with patch.object(docker, "_run", side_effect=read):
            try:
                return _Request._image(self.request, "pin", self.deadline)
            finally:
                self.assertCountEqual(finished, ["info", "image"])
                self.assertFalse(any(worker.is_alive() for worker in workers))

    def test_overlap(self):
        self.assertEqual(self.query(), "a" * 36)

    def test_priority_and_join(self):
        for failures, expected in [({"info": ValueError(), "image": LookupError()}, ValueError),
                                   ({"image": LookupError()}, LookupError)]:
            with self.assertRaises(expected):
                self.query(**failures)

    def test_expiry(self):
        with self.assertRaises(docker.Fault):
            self.query(expire=True)
        with patch.object(docker, "_run") as run, self.assertRaises(docker.Fault):
            _Request._image(self.request, "pin", self.deadline)
        run.assert_not_called()

    def test_invalid_identity_and_pin(self):
        for identity, image in [(b"invalid", b'[{"Id":"pin"}]'),
                                (b"a" * 36, b'[{"Id":"other"}]')]:
            def read(args, *rest, **kwargs):
                return identity if args[0] == "info" else image
            with patch.object(docker, "_run", side_effect=read), self.assertRaises(docker.Fault):
                _Request._image(self.request, "pin", self.deadline)

    def test_proxy_is_serial(self):
        proxy = self.request.engine = Mock(spec=docker.DockerEngine)
        proxy.identity.side_effect = ValueError()
        with self.assertRaises(ValueError):
            _Request._image(self.request, "pin", self.deadline)
        proxy.image.assert_not_called()
        proxy.preflight.assert_not_called()


class Evaluation(unittest.TestCase):
    def setUp(self):
        self.text = "x" * 450
        record = NS(source_type="file", excerpt=self.text, invocation_id="read")
        self.ctx = NS(plan=NS(steps=[NS(status=StepStatus.DONE)]), history=[],
                      evidence={"a": record, "b": record}, hypotheses=[])
        self.ctx.add = self.ctx.hypotheses.append
        executor = NS(context=self.ctx, bound_to=lambda task: True, definitions=lambda: [])
        self.loop = AgentLoop(NS(), self.ctx, None, executor, briefing={})

    def show(self, length):
        data = dict(evidence=[dict(ids=["a"], excerpt=self.text[:length])])
        _remember(self.ctx, NS(included_ids=("a",),
                               messages=[NS(role="user", content=json.dumps(data))]))

    def evaluate(self, name, key):
        self.loop._accept_hypothesis(NS(id=name, status=HypothesisStatus.OPEN,
                                       supporting=[key], contradicting=[], questions=[]))

    def test_stop_cannot_backfill(self):
        self.show(64)
        self.evaluate("first", "a")
        self.show(450)
        self.assertFalse(self.loop._sufficient())
        self.show(64)
        self.evaluate("second", "b")
        self.assertFalse(self.loop._sufficient())
        self.evaluate("first", "a")
        self.assertTrue(self.loop._sufficient())
        self.evaluate("first", "b")
        self.assertFalse(self.loop._sufficient())

    def test_reset_and_missing_binding(self):
        self.show(450)
        self.evaluate("first", "a")
        self.loop._reset_evaluations()
        self.assertFalse(self.loop.evaluated)
        self.assertFalse(self.loop._evaluated_support)
        self.loop.evaluated.add("first")
        self.assertFalse(self.loop._sufficient())
