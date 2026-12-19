from dataclasses import replace
import unittest
from agent.runtime import TestResultValidationError
from tests.phase1_acceptance.contract import setup,PAGE
from shared import ExecutionStatus as S,TestOutcome as O
from phase2_runtime.lifecycle import result_view
from phase2_runtime.verification import _settlement
from phase2_runtime.safety import Blocked

class Billing(unittest.TestCase):
    def exercise(self, changes, invalid=False):
        rt,t,src=setup()
        x=replace(src.value,started=False,tests_run=0,exit_code=None,
                  test_outcome=O.INCONCLUSIVE,execution_status=S.REJECTED,rejection_reason='denied')
        src.value=replace(x,**changes)
        if invalid:
            with self.assertRaises(TestResultValidationError):rt.run_registered_test(t,PAGE)
        else:
            rt.run_registered_test(t,PAGE)
        used=t.budget.consumed_test_runs
        self.assertEqual(used,int(invalid or src.value.started is not False))
        self.assertEqual(len(t.test_results),int(not invalid))
        b=result_view(src.value,t.task_id,PAGE,t.workspace.commit_id)
        run=dict(task_id=t.task_id,commit_id=t.workspace.commit_id,usage=dict(test_runs=used))
        row=dict(before=dict(saved=0,consumed=0,reserved=0),
                 after=dict(saved=len(t.test_results),consumed=used,reserved=t.budget.reserved_test_slots),
                 charge=used,environment_entered=True,dispatched=False,test_id=PAGE,
                 b_result=b,saved=None if invalid else b,test_result_index=0,runtime_outcome='returned')
        audit=dict(tests=[row],sandbox=[],saved_count=len(t.test_results))
        if invalid or src.value.started is None:
            with self.assertRaisesRegex(Blocked,'result_not_saved' if invalid else 'test_receipt'):
                _settlement(run,audit)
        else:
            self.assertIs(_settlement(run,audit),True)
            run['usage']['test_runs']=None
            self.assertIs(_settlement(run,audit),False)
        row['charge']=1-used
        with self.assertRaisesRegex(Blocked,'^settlement$'):_settlement(run,audit)

    def test_bad(self):
        for change in [dict(exit_code=1),dict(task_id='other'),dict(commit_id='other'),
                       dict(test_id='other'),dict(duration_ms=-1),dict(tests_run=False),
                       dict(summary='x'*4001),dict(execution_status='rejected'),
                       dict(test_outcome=O.FAILED),dict(rejection_reason=' '),
                       dict(started=0),dict(truncated=1),dict(execution_status=S.ERROR)]:
            with self.subTest(field=next(iter(change))):self.exercise(change,True)

    def test_known(self):
        self.exercise({})
        self.exercise(dict(execution_status=S.ERROR,rejection_reason=None))

    def test_unknown(self):
        self.exercise(dict(execution_status=S.ERROR,rejection_reason=None,started=None,tests_run=None))
    def test_tampered_projection(self):
        rt,t,src=setup()
        x=replace(src.value,started=False,tests_run=0,exit_code=None,
                  test_outcome=O.INCONCLUSIVE,execution_status=S.REJECTED,rejection_reason='denied')
        b=result_view(x,t.task_id,PAGE,t.workspace.commit_id)
        run=dict(task_id=t.task_id,commit_id=t.workspace.commit_id,usage=dict(test_runs=0))
        for change in [dict(stdout_chars=True),dict(text_chars=4001),dict(reason_supplied=False),
                       dict(rejected_because=1),dict(invalid_fields=[]),dict(identity_ok=False)]:
            forged=dict(b,**change)
            row=dict(before=dict(saved=0,consumed=0,reserved=0),after=dict(saved=1,consumed=0,reserved=0),
                     charge=0,environment_entered=True,dispatched=False,test_id=PAGE,
                     b_result=forged,saved=forged,test_result_index=0,runtime_outcome='returned')
            with self.assertRaises(Blocked):_settlement(run,dict(tests=[row],sandbox=[],saved_count=1))
