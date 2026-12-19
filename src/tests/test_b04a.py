from dataclasses import replace
from agent.context import sanitize,project_source,InvestigationContext,ContextBuilder
from agent.investigation import understand
from agent.orchestrator import InvestigationOrchestrator
from agent.model import ModelResponse
from agent.report import _test
from tests.test_tools import ToolFixture
from tests.fake_model import FakeModel
from tests.fakes import SHA
from tests.phase1_acceptance.contract import setup
from phase2_runtime.lifecycle import result_view
from shared import TestCatalogEntry
M='DEMO_BODY_614'
class Continuations(ToolFixture):
    def safe(self,x):
        self.assertFalse(M in str(x))

    def test_fields(self):
        for name in 'Authorization Cookie Token password passwd secret credential api_key access_key_id private_key passphrase Ｔｏｋｅｎ'.split():
            for sep in [':\n','=\r\n\t',': |+\n  ',': >-\n\n  ']:
                with self.subTest(n=len(name),size=len(sep)):
                    text='"'+name+'"'+sep+M+'\n\n    '+M+'\nCSV delimiter'
                    for fn in (sanitize,project_source):
                        v=fn(text)
                        self.safe(v)
                        self.assertEqual(v.count('\n'),text.count('\n'))
                        self.assertTrue(v.endswith('CSV delimiter'))

    async def test_issue(self):
        t=self.task
        t.issue.title='Actual: Cookie:'
        t.issue.body=M+'\nExpected: CSV row'
        t.catalog.extend([TestCatalogEntry('Token:'+M,'bad','repository'),
                          TestCatalogEntry('clean','Authorization:\n'+M,'repository')])
        model=FakeModel(ModelResponse('ok'))
        await InvestigationOrchestrator(model).investigate(t)
        self.safe(model.requests)
        self.assertEqual(model.requests[0].tools[0].input_schema['properties']['test_id']['enum'],['parse','clean'])
        self.safe(understand(t.issue))
        self.safe(ContextBuilder().build(InvestigationContext(t)).messages)
        for length in (240,2000,12000):
            t.issue.body='Actual: '+'x'*(length-55)+'\nToken:\n'+M
            self.safe(understand(t.issue))
            self.safe(InvestigationContext(t).issue)

    async def test_tool(self):
        self.executor=self.bind(allow_tests=True)
        r=replace(setup()[2].value,task_id='one',commit_id=SHA,test_id='parse',
                  summary='Cookie:\n'+M+'\nfirst HTTP 422\nsecond HTTP 422')
        self.env.run_result=r
        item=(await self.call('run_registered_test',test_id='parse')).data[0]
        for v in [item,_test(self.task,self.context.history[0],item),ContextBuilder().build(self.context).messages,
                  result_view(r,'one','parse',SHA)]:
            self.safe(v)
            self.assertTrue(str(v).count('HTTP 422')>=2)
    async def test_loop_reports(self):
        from tests.investigation_cases import Run,plan,tool,stop
        from phase2_runtime.reports import render
        case=Run(plan('run_registered_test'),tool('run_registered_test',test_id='baseline'),stop(),
                 title='Cookie:',body=M+'\nActual: CSV delimiter')
        case.env.run_result=replace(case.env.run_result,summary='passphrase:\n'+M+'\nHTTP 422')
        result=await case.start(allow_tests=True)
        self.safe(case.model.requests)
        self.safe(result.issue)
        self.assertEqual(len(case.model.requests),3)
        _,files=render(case.task,result)
        for name in ('report.md','report.json'):
            self.safe(files[name])
            self.assertTrue(b'HTTP 422' in files[name])
