from dataclasses import replace
from tests.test_tools import ToolFixture
from tests.phase1_acceptance.contract import setup
from tests.fakes import SHA
from agent.context import ContextBuilder,project_source,sanitize
from agent.report import _test
from phase2_runtime.lifecycle import result_view

class Folded(ToolFixture):
    def test_schemes(self):
        for scheme in ['Basic','Bearer','Ｂａｓｉｃ','Ｂｅａｒｅｒ']:
            for gap in ['\n',' \r\n  ','\t\n\t','\n\n','\u2028']:
                text=scheme+gap+'Q'*12
                with self.subTest(index=len(gap)):
                    self.assertTrue(sanitize(text)=='[redacted]')
                    self.assertTrue(project_source(text)=='[redacted]')
        value='first HTTP 422\nsecond HTTP 422\nCSV row delimiter'
        self.assertEqual(sanitize(value),value)

    async def test_entire_projection(self):
        _,_,src=setup()
        self.executor=self.bind(allow_tests=True)
        body='SYNTHETIC_BODY'
        result=replace(src.value,task_id='one',test_id='parse',commit_id=SHA,
                       summary='Bearer\n'+body)
        self.env.run_result=result
        item=(await self.call('run_registered_test',test_id='parse')).data[0]
        event=self.context.history[0]
        view=result_view(result,'one','parse',SHA)
        for text in [item['text'],view['citation_summary'],view['summary'],
                     _test(self.task,event,item).summary]:
            self.assertTrue(text=='[redacted]')
        self.assertTrue(body not in ContextBuilder().build(self.context).messages[1].content)
