import unittest
from tests.sandbox.test_results import fixture,execute
from environment.sandbox.model import MAX_RECORD
from environment.sandbox.protocol import Transcript
from environment.sandbox.cases import ExecutionScope
from environment.sandbox import ExecutionPlan,RUN_TESTS

class Capacity(unittest.TestCase):
    def test_charge(self):
        for left in (0,4,10,11,55,56,512):
            with self.subTest(left=left):
                t=Transcript(RUN_TESTS)
                plan=ExecutionPlan(('suite',),'repo_001',relative_path='suite.py',
                                   selected_case_ids=('suite.Example.test_a',),source_hash='d'*64)
                t.scope=ExecutionScope(plan,t.facts)
                t.scope.text_size=MAX_RECORD-left
                t.facts['discovered']=1
                t._report(dict(kind='setup_blocked',fixture='setUpClass (suite.Example)',
                               category='errors',reason='Token:'+'x'*50),1)
                self.assertEqual(t.scope.text_size,MAX_RECORD-max(0,left-56))
                self.assertEqual(bool(t.facts.get('diagnostics_truncated')),left<56)
                self.assertFalse('xxx' in str(t.facts))
