import unittest,json
from dataclasses import replace
from agent.context import ContextBuilder,project_source,sanitize,test_row as row_for
from agent.report import _test,ReportError
from phase2_runtime.safety import unsafe
from phase2_runtime.lifecycle import result_view
from tests.test_tools import ToolFixture
from tests.phase1_acceptance.contract import setup
from tests.fakes import SHA

class Privacy(ToolFixture):
    def test_filters(self):
        risks=['qa@example.invalid','ｑａ＠ｅｘａｍｐｌｅ．ｉｎｖａｌｉｄ','sk-'+'q'*6,
               'Basic '+'Q'*12,'ASIA'+'Q'*16,'x\x01','x\u202e','x\ud800',
               '／tmp／demo','C:\\fixture','x\x7f','sk-abc','ｔｏｋｅｎ＝x']
        for n,risk in enumerate(risks):
            with self.subTest(index=n):
                self.assertTrue(sanitize(risk)=='[redacted]')
                self.assertTrue(project_source(risk)=='[redacted]')
        for head in ['ＰＲＩＶＡＴＥ ＫＥＹ','-----BEGIN DEMO-----','Traceback (most recent call last):']:
            self.assertTrue(project_source(head+'\nsynthetic_body')=='[redacted]')
        self.assertIn('page_size',project_source('r = client.get("/data", params={"page_size": page_size})'))

    async def test_projection(self):
        _,_,src=setup()
        self.executor=self.bind(allow_tests=True)
        summary='first HTTP 422\n'+'x'*290+' qa@example.invalid\nsecond HTTP 422\nCSV row delimiter'
        r=replace(src.value,task_id='one',test_id='parse',commit_id=SHA,
                  summary=summary,stdout='synthetic_stream')
        self.env.run_result=r
        result=await self.call('run_registered_test',test_id='parse')
        row=result.data[0]
        body=ContextBuilder().build(self.context).messages[1].content
        view=result_view(r,'one','parse',SHA)
        for value in (row['text'],body,view['citation_summary'],view['summary']):
            self.assertTrue('example.invalid' not in value and 'synthetic_stream' not in value)
            self.assertFalse(unsafe(value))
            self.assertGreaterEqual(value.count('HTTP 422'),2)
            self.assertIn('CSV row',value)
        self.assertEqual(view['citation_summary'],row['text'])
        e=self.context.history[0]
        self.assertEqual(_test(self.task,e,row).summary,row['text'])
        with self.assertRaises(ReportError):_test(self.task,e,dict(row,text='changed'))
        long=replace(r,summary='x'*500+'\nqa@example.invalid')
        self.assertEqual(row_for(long)[0]['text'],result_view(long,'one','parse',SHA)['citation_summary'])
