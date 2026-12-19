import unittest
from dataclasses import replace
from agent.loop import AgentLoopResult
from unittest.mock import patch
from tests.phase2_runtime.support import test_result as fixture
from tests.phase2_runtime.test_records import ProjectionData
from shared import ExecutionStatus,TestOutcome

class Missing(unittest.TestCase):
    def test_required(self):
        def refused(**kw):
            return fixture(**kw,execution_status=ExecutionStatus.REJECTED,started=False,
                           tests_run=0,exit_code=None,rejection_reason='denied',
                           test_outcome=TestOutcome.INCONCLUSIVE)
        def stopped(state, status, reason, trace, *args):
            # This fixture normally models a completed test. A refusal is an
            # observation only, never a confirmed finding.
            return AgentLoopResult(state,status,reason,replace(trace,findings=()),*args)

        for key in ('summary','citation_summary'):
            with self.subTest(key=key):
                with patch('tests.phase2_runtime.support.test_result',refused), patch('tests.phase2_runtime.test_records.AgentLoopResult',stopped):
                    data=ProjectionData()
                before=data.assess()['checks']
                self.assertTrue(before['settlement'] and before['provenance'])
                request=data.audit['tests'][0]
                self.assertEqual(request['charge'],0)
                for source in (request,data.rows[0]['origin']):
                    for field in ('b_result','saved'):
                        source[field].pop(key,None)
                after=data.assess()['checks']
                self.assertTrue(any(ok is True and after[name] is False for name,ok in before.items()))
