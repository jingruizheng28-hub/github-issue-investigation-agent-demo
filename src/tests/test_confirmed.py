from dataclasses import replace
from unittest.mock import Mock,patch
import unittest,json
from agent.context import project_source,sanitize,ContextBuilder
from agent.runtime import TestResultValidationError,_validate_result
from tests.phase1_acceptance.contract import setup,PAGE,NEGATIVES,NULLS,INTERRUPTED,TIMEOUTS
from shared import ExecutionStatus as S,TestOutcome as O
from tests.test_tools import ToolFixture
from tests.fakes import SHA
from agent.report import _test,ReportError
from phase2_runtime.trace import request_projection
from environment.sandbox.images import check_images,Image
from environment.sandbox.model import Fault

class Contract(unittest.TestCase):
 def test_untrusted(self):
  for key,changes in {**NEGATIVES,'string':dict(started=False,tests_run=0,execution_status='rejected',
       rejection_reason='denied',exit_code=None,test_outcome=O.INCONCLUSIVE),
       'foreign':dict(task_id='foreign',started=False,execution_status=S.ERROR,
       test_outcome=O.INCONCLUSIVE,tests_run=0,exit_code=None)}.items():
   with self.subTest(key=key):
    rt,t,src=setup()
    src.value=replace(src.value,**changes)
    if key in ('missing_field','missing_start'):delattr(src.value,'tests_run' if key=='missing_field' else 'started')
    def entered(*args):
     self.assertEqual((t.budget.reserved_test_slots,t.budget.consumed_test_runs),(0,1))
     return _validate_result(*args)
    with patch('agent.runtime._validate_result',side_effect=entered) as validate,self.assertRaises(TestResultValidationError):
     rt.run_registered_test(t,PAGE)
    validate.assert_called_once()
    self.assertEqual(t.test_results,[])
    self.assertEqual(t.budget.consumed_test_runs,1)
 def test_interrupted(self):
  for name,changes in {**NULLS,**INTERRUPTED,**TIMEOUTS}.items():
   with self.subTest(name=name):
    rt,t,src=setup()
    src.value=replace(src.value,**changes)
    returned=rt.run_registered_test(t,PAGE)
    self.assertIs(returned,src.value)
    self.assertEqual(t.test_results,[returned])
    self.assertEqual((t.budget.consumed_test_runs,t.budget.reserved_test_slots),(int(returned.started is not False),0))
 def test_source(self):
  line='r = client.get("/route", params={"page_size": page_size})'
  self.assertIn("'page_size': page_size",project_source(line))
  self.assertNotIn('/route',project_source(line))
  for text in ['PRIVATE KEY\nbody\n'+line,'Traceback (\nbody\n'+line,line.replace('/route','/tmp/local'),
               line.replace('page_size','api_key'),line+'; other()',line+' # injected',line.replace(': page_size',': value'),
               line.replace('page_size','secret'),line.replace('"/route"','"/etc/file"')]:
   self.assertEqual(project_source(text),sanitize(text))
 def test_probe_disconnect(self):
  for reason,expected in [('IMAGE_MISSING',3),('ENGINE_OFFLINE',2),('CREATE_UNKNOWN',2)]:
   with patch('environment.sandbox.images._check',side_effect=[Image('general','ok'),Fault(reason,'fixture'),Image('web','ok')]) as call:
    images=check_images(Mock())
    self.assertEqual(call.call_count,expected)
    self.assertEqual(images['general'].available,reason=='IMAGE_MISSING')

class Feedback(ToolFixture):
 async def test_visible_and_tampered(self):
  _,_,src=setup()
  self.executor=self.bind(allow_tests=True)
  self.env.run_result=replace(src.value,task_id='one',test_id='parse',commit_id=SHA,
    summary='HTTP 422 '+('a'*500),stdout='raw_stream')
  actual=await self.call('run_registered_test',test_id='parse')
  event=self.context.history[0]
  row=actual.data[0]
  self.assertTrue(actual.truncated)
  self.assertEqual(len(row['text']),300)
  self.assertEqual(_test(self.task,event,row).summary,row['text'])
  self.assertNotIn('raw_stream',str(actual))
  for e,r in [(replace(event,truncated=False),row),(replace(event,fingerprints=('0'*64,)),row),(event,dict(row,text='fake'))]:
   with self.assertRaises(ReportError):_test(self.task,e,r)
  record=self.context.evidence[actual.evidence_ids[0]]
  body=json.loads(ContextBuilder().build(self.context).messages[1].content)
  data=body['evidence'][0]
  for size in (0,64,len(record.excerpt)):
   req=dict(request_index=2,adapter_entered=True,sdk_entered=None,
            issue_http_status=['422'],rows={record.evidence_id:dict(data,excerpt=record.excerpt[:size])})
   view=request_projection(record,req,record.excerpt,tool_has_text=True)
   self.assertEqual(view['http_status'],['422'] if size==len(record.excerpt) else [])
  req['rows']={}
  self.assertFalse(request_projection(record,req,'HTTP 422')['http_status'])
 async def test_no_borrow(self):
  self.repo.files['file.py']='x'*147
  a=await self.call('read_file',path='file.py',start_line=1,end_line=1)
  first=self.context.history[0]
  for n in (73,0):
   row=dict(a.data[0],text='x'*n)
   inv=self.context.next_id
   self.context._record(replace(first,invocation_id=inv,evidence_ids=(inv+'.0',),rows=(json.dumps(row),),truncated=True))
  groups=json.loads(ContextBuilder().build(self.context).messages[1].content)['evidence']
  self.assertEqual(sorted(len(x['excerpt']) for x in groups),[0,73,147])
  self.assertTrue(all(len(x['ids'])==1 for x in groups))
