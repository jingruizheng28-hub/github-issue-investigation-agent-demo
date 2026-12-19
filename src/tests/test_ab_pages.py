from dataclasses import replace,asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
from tests.test_tools import ToolFixture
from agent.context import encode
from agent.exploration import ProgressPage,Source
from tests.fakes import SHA
from phase2_runtime.trace import request_projection
from environment.exploration.progress import Pages,Cursor,TTL
from environment.sandbox.model import Fault

class Progress(ToolFixture):
 async def test_bound(self):
  page=ProgressPage('one',SHA,tuple(Source('f%02d.py'%n) for n in range(20)),True,'1'*32,20,30)
  self.repo.list_repository_files=AsyncMock(return_value=page)
  self.repo.next_position=Mock(return_value='2'*32)
  for size in range(512,4001,10):
   self.executor._page=page
   self.executor._output=size
   if len(self.executor._bound([dict(source_type='listing',path=x.path) for x in page.items],'list_repository_files')[0])==8:break
  a=await self.call('list_repository_files',limit=20)
  self.assertEqual(len(a.data),8)
  self.assertEqual(self.repo.next_position.call_args.kwargs['kept'],8)
  self.assertLessEqual(len(encode(asdict(a))),size)
  self.assertNotIn('2'*32,repr(a))
  for alias,limit in ((a.invocation_id,10),('0'*16+'-1',20)):
   invalid=await self.call('list_repository_files',limit=limit,position=alias)
   self.assertFalse(invalid.success)
  self.assertEqual(self.repo.list_repository_files.call_count,1)
  self.repo.next_position.reset_mock()
  for bad in (replace(page,receipt='bad'),replace(page,total=False),replace(page,scanned=-1)):
   self.repo.list_repository_files.return_value=bad
   self.assertFalse((await self.call('list_repository_files',limit=20)).success)
  self.repo.next_position.assert_not_called()
 async def test_cut(self):
  page=ProgressPage('one',SHA,(Source('f.py',1,1,'x'*2000),),True,'3'*32,1,2)
  self.repo.search_code=AsyncMock(return_value=page)
  self.repo.next_position=Mock(return_value='4'*32)
  self.executor._output=512
  a=await self.call('search_code',query='x')
  self.assertTrue(a.truncated and 0<len(a.data[0]['text'])<2000)
  self.assertEqual(self.repo.next_position.call_args.kwargs['kept'],1)
  self.assertIn('next=',a.summary)
  self.assertFalse((await self.call('search_code',query='y',position=a.invocation_id)).success)
  self.assertEqual(self.repo.search_code.call_count,1)
  self.repo.next_position.return_value='bad'
  self.assertFalse((await self.call('search_code',query='x')).success)
 def test_expire(self):
  now=[0]
  store=Pages(SimpleNamespace(task_id='one',workspace_id='local',commit_id=SHA),lambda:now[0])
  key=store.key('search','needle',10)
  entry=store.preview(key,None,Cursor(),1000,10,'cached')
  store.publish(entry)
  pos=store.next_position(entry.batch.receipt,0)
  self.assertTrue(pos)
  now[0]=TTL+1
  with self.assertRaises(Fault):store.lookup(key,pos)
  with self.assertRaises(Fault):store.next_position(entry.batch.receipt,0)
 async def test_count20(self):
  from tests.phase2_runtime.support import Boundary
  from tests.phase2_runtime.test_boundaries import request
  b=Boundary(False);b.create()
  self.addCleanup(b.port.finish)
  b.repo.files={'file.py':'\n'.join('# x %02d '%(n+1)+'"'*182 for n in range(20))}
  a=await b.tool('search_code',query='x',limit=20)
  last=a.data[-1]
  c=await b.tool('search_code',query='x %02d'%last['start_line'],limit=20)
  old,new=a.evidence_ids[-1],c.evidence_ids[0]
  for size in (73,0):
   view=request(b,3)
   records=dict(b.ctx.evidence)
   self.assertNotIn(old,view['rows'][new]['ids'])
   records[new]=replace(records[new],excerpt=records[new].excerpt[:size])
   view['rows'][new]['excerpt']=records[new].excerpt
   self.assertEqual(request_projection(records[old],view,records=records)['retained_chars'],len(last['text']))
   self.assertEqual(request_projection(records[new],view,records=records)['retained_chars'],size)
   view['rows'][new]['excerpt']=records[old].excerpt
   self.assertFalse(request_projection(records[new],view,records=records)['source_matches'])
