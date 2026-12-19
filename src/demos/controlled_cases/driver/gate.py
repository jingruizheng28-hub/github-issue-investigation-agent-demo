"""Local-only policy and durable one-shot sequence. No resolver for external grants here."""
from time import monotonic
import boot
from boot import check, save
from controlled import scope as scope_id
from wire import intent


def require_external(scope, review, approval):
    # Offline entry always refuses. No external grant is interpreted here.
    check(scope == scope_id() and review is not None and approval is not None)
    check(False)


class Journal:
    """Exclusive start and one durable intention per turn. No reopen/recovery to a runnable state."""
    def __init__(self, run, deadline):
        self.run, self.deadline = run, deadline
        self.next, self.pending = 1, None
        self.scope = scope_id()
        save(run / "sequence.lock", dict(scope=self.scope, local_synthetic=True, offline=boot.NOTICE is None))

    def begin(self, n, body, deadline):
        check(type(n) is int and n == self.next <= 8 and self.pending is None and
              monotonic() < deadline <= self.deadline and deadline-monotonic() <= 30)
        self.pending = n
        save(self.run / f"{n}.intent.json", intent(n, body, deadline))

    def finish(self, n, visible):
        check(self.pending == n and self.next == n and monotonic() < self.deadline)
        save(self.run / f"{n}.done.json", dict(turn=n, evidence_count=visible, dispatch=int(boot.NOTICE is not None),
                                               status="accepted"))
        self.pending, self.next = None, n+1
