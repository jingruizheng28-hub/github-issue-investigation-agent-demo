from dataclasses import replace
from tests.test_tools import ToolFixture
from tests.fake_model import FakeModel
from tests.investigation_cases import Run,plan,tool,stop
from agent.context import sanitize,project_source,ContextBuilder,InvestigationContext
from agent.investigation import understand
from agent.model import ModelResponse
from agent.orchestrator import InvestigationOrchestrator
from phase2_runtime.reports import render
from shared.display import streams
from environment.sandbox.protocol import Output,MAX_FRAME

M='DEMO_BODY_614'
H='Cookie: harmless; Token:'
END='\nHTTP 422 first\nHTTP 422 second\nCSV delimiter'

class Proof(ToolFixture):
    def safe(self,v):
        self.assertFalse(M in str(v))

    def test_exact(self):
        for name in 'private_key private-key Authorization Cookie Token password passwd secret credential api_key access_key_id passphrase Ｔｏｋｅｎ'.split():
            for sep in [':\n','=\r\n\t',': |+\n  ',': >-\n\n  ']:
                t='"'+name+'"'+sep+M+'\n\n    '+M+'\nCSV delimiter'
                for f in sanitize,project_source:
                    if name.startswith('private'):
                        self.assertTrue(f(t)=='[redacted]')
                    else:
                        v=f(t+END)
                        self.safe(v)
                        self.assertTrue(v.endswith(END))

    async def test_paths(self):
        t=self.task
        t.issue.title=H
        t.issue.body=M+END
        fake=FakeModel(ModelResponse('ok'))
        await InvestigationOrchestrator(fake).investigate(t)
        self.safe(fake.requests)
        self.safe(understand(t.issue))
        case=Run(plan('run_registered_test'),tool('run_registered_test',test_id='baseline'),stop(),title=H,body=M+END)
        case.env.run_result=replace(case.env.run_result,summary=H+'\n'+M+END)
        result=await case.start(allow_tests=True)
        self.safe(case.model.requests)
        self.safe(result.issue)
        report,files=render(case.task,result)
        self.safe(report)
        for n in ('report.md','report.json'):
            self.safe(files[n])
            self.assertTrue(files[n].count(b'HTTP 422')>=2)

    def test_nested(self):
        for i,h in enumerate(['Cookie:\n  Token:', 'Token:\nBasic','Token:\nBearer',H,'Token:\nsecret:']):
            with self.subTest(index=i):
                t=h+'\n'+M+END
                for f in sanitize,project_source,streams:
                    v=f(t)
                    self.safe(v)
                    self.assertTrue(v.endswith(END))
                o=Output()
                for ch in o.pending:o.append(ch,t.encode())
                self.safe(o.value())

    def test_lengths(self):
        t=self.task
        t.issue.title='CSV delimiter'
        for n in (240,2000,12000):
            for j in (-1,0,1):
                s='Actual: CSV delimiter\n'
                prefix=s+'x'*(n+j-len(s)-8)+'\nToken:\n'
                self.assertEqual(len(prefix),n+j)
                t.issue.body=prefix+M
                for v in (understand(t.issue),InvestigationContext(t).issue,ContextBuilder().build(InvestigationContext(t)).messages):
                    self.safe(v)
                    self.assertTrue('CSV delimiter' in str(v))

    def test_overflow(self):
        for i,(prefix,tail) in enumerate([('Token: known ',' Cookie:\n'+M),('normal ','')]):
            with self.subTest(index=i):
                o=Output()
                t=(prefix+'a'*1100000+tail+'\nHTTP 422\n').encode()
                for j in range(0,len(t),16007):
                    o.append(b'O',t[j:j+16007])
                    self.assertLessEqual(len(o.pending[b'O']),2**20+MAX_FRAME)
                d=o.value()
                self.safe(d)
                self.assertTrue(d['truncated'] and 'HTTP 422' in d['stdout'])
