import unittest
from agent.context import sanitize,project_source
from agent.investigation import understand
from environment.exploration import reader as r
from tests.investigation_cases import Run,plan,tool,stop
from phase2_runtime.reports import render
M='FictionMarker774'
HEADS=('**Token**:', '**Token:**',chr(96)+'Token'+chr(96)+':')
TAIL=M+'\nHTTP 422 first\nHTTP 422 second'
class Markup(unittest.IsolatedAsyncioTestCase):
    def test_read(self):
        for i,h in enumerate(HEADS+('\uff22\uff41\uff53\uff49\uff43','\uff22\uff45\uff41\uff52\uff45\uff52')):
            with self.subTest(index=i):
                n=r.SLICE+1
                lines=list(r.visible_lines('x\n'*(n-2)+h+'\r\n'+TAIL))
                hits=[]
                r._search(hits,'demo.py',lines,n,M,[],0)
                row=r._read('demo.py',lines,n,n)[0]
                self.assertFalse(hits or M in row[3])
                self.assertEqual(row[1:3],[n,n])
                if i<3:self.assertTrue(r._read('demo.py',lines,n+1,n+2)[0][3].count('HTTP 422')==2)
    async def test_issue(self):
        for h in HEADS:
            for f in sanitize,project_source:
                v=f(h+'\n'+TAIL)
                self.assertTrue(M not in v and v.count('HTTP 422')==2)
            case=Run(plan('list_repository_files'),tool('list_repository_files'),stop(),title=h,body=TAIL)
            result=await case.start(allow_tests=True)
            self.assertFalse(M in str(case.model.requests) or M in str(understand(case.task.issue)))
            for b in render(case.task,result)[1].values():
                self.assertFalse(M.encode() in b)
