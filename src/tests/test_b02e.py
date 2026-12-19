"""AB02 independent checks. Never connects to an external service."""
from dataclasses import replace,asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch,Mock
import tempfile,unittest
from agent.exploration import ProgressPage,Source
from agent.context import encode
from agent.tools import ToolResult
from environment import WorkspaceConfig,WorkspaceManager
from environment.exploration import RepositoryExploration,ExplorationError
from environment.exploration.progress import Pages,Cursor,Hit
from environment.sandbox import images
from environment.sandbox.model import Fault
from phase2_runtime.trace import request_projection
from tests.exploration.fixture import Snapshot,issue
from tests.phase2_runtime.support import Boundary
from tests.phase2_runtime.test_boundaries import request
from tests.test_tools import ToolFixture
from tests.fakes import SHA

class Host(unittest.IsolatedAsyncioTestCase):
 async def test_merged_different_contents(self):
  for count in (1,2,20):
   b=Boundary(False)
   b.create()
   self.addCleanup(b.port.finish)
   b.repo.files={'file.py':'\n'.join('# x %02d '%(n+1)+'"'*182 for n in range(count))}
   first=await b.tool('search_code',query='x',limit=20)
   second=await b.tool('search_code',query='x %02d'%first.data[-1]['start_line'],limit=20)
   a,z=first.evidence_ids[-1],second.evidence_ids[0]
   req=request(b,3)
   records=dict(b.ctx.evidence)
   self.assertEqual(records[a].fingerprint,records[z].fingerprint)
   for key in (a,z):
    self.assertEqual(request_projection(records[key],req,records=records)['visibility'],'retained')
   for n in (73,0):
    for primary,other in ((a,z),(z,a)):
     with self.subTest(count=count,size=n,primary=primary):
      changed={**records,a:replace(records[a],excerpt='x'*147),z:replace(records[z],excerpt='x'*n)}
      row=dict(req['rows'][primary],ids=[primary,other],excerpt=changed[primary].excerpt)
      fake=dict(req,rows={a:row,z:row})
      for k in (a,z):
       v=request_projection(changed[k],fake,records=changed)
       self.assertEqual(v['visibility'],'mismatch')
       self.assertFalse(v['source_matches'])
 async def test_public_forgery_before_dispatch(self):
  tmp=Path(self.enterContext(tempfile.TemporaryDirectory()))
  ws=WorkspaceManager(WorkspaceConfig(data_dir=tmp))
  with patch('environment.exploration.service.check_images',return_value={'general':SimpleNamespace(available=True,image_id='id')}):
   reader=RepositoryExploration(ws)
  s=Snapshot({'a.txt':'needle'})
  s.prepare(ws,'one')
  self.addCleanup(ws.cleanup_workspace,'one')
  reader.bind_issue('one',issue())
  with patch.object(ws.executions.engine,'create',side_effect=AssertionError) as dispatch:
   with self.assertRaisesRegex(ExplorationError,'INVALID_POSITION'):
    await reader.search_code('one',s.sha,query='needle',position='f'*32,timeout_seconds=5)
   with self.assertRaisesRegex(ExplorationError,'INVALID_POSITION'):
    await reader.list_repository_files('one',s.sha,position='f'*32,timeout_seconds=5)
   with self.assertRaises(TypeError):
    await reader.read_file('one',s.sha,path='a.txt',start_line=1,end_line=1,limit=1,timeout_seconds=5)
   dispatch.assert_not_called()
  self.assertIsNone(ws.registry.pending_execution(ws.registry.get('one')))
 def test_metadata_disconnect(self):
  for code in ('IMAGE_MISSING','IMAGE_UNAVAILABLE','TIME_LIMIT','ENGINE_OFFLINE','PROBE_UNKNOWN'):
   with self.subTest(code=code):
    engine=Mock()
    with patch.object(images,'_check',side_effect=[images.Image('general','id'),Fault(code,'offline'),images.Image('web','other')]) as calls:
     result=images.check_images(engine)
     known=code in ('IMAGE_MISSING','IMAGE_UNAVAILABLE')
     self.assertEqual(calls.call_count,3 if known else 2)
     self.assertEqual(result['general'].available,known)
     self.assertEqual(result['web'].available,known)

class Partial(ToolFixture):
 async def test_zero_text_does_not_consume_tail(self):
  pages=Pages(SimpleNamespace(task_id='one',workspace_id='ws',commit_id=SHA),lambda:0)
  key=pages.key('search','target',10)
  hits=(Hit(Source('a.py',1,1,'z'*180+'target')),Hit(Source('b.py',1,1,'x'*70+'target')))
  kept=[]
  async def search(task,commit,*,query,limit,timeout_seconds,position=None):
   self.assertEqual(query,'target')
   cursor,replay=pages.lookup(key,position)
   if not position:cursor=Cursor(2,1,hits,found=True)
   entry=pages.preview(key,position,cursor,2,10,'cached')
   pages.publish(entry)
   b=entry.batch
   return ProgressPage(task,commit,b.page.items,b.page.truncated,b.receipt,2,2)
  def advance(*ids,receipt,kept):
   return pages.next_position(receipt,kept)
  self.repo.search_code=search
  self.repo.next_position=Mock(side_effect=advance)
  inv=self.context.next_id
  rows=[dict(source_type='match',path=h.source.path,start_line=1,end_line=1,text=h.source.text) for h in hits]
  rows[1]['text']=''
  size=len(encode(asdict(ToolResult('search_code',inv,SHA,tuple(rows),'x'*56,(inv+'.0',inv+'.1'),False))))
  self.assertGreaterEqual(size,512)
  self.executor._output=size
  first=await self.call('search_code',query='target')
  self.assertEqual([x['path'] for x in first.data],['a.py'])
  self.assertEqual(self.repo.next_position.call_args.kwargs['kept'],1)
  self.assertTrue(first.truncated)
  self.assertIn('next='+inv,first.summary)
  second=await self.call('search_code',query='target',position=inv)
  self.assertEqual(second.data[0]['path'],'b.py')
  self.assertEqual(second.data[0]['text'],hits[1].source.text)
  self.assertNotIn('next=',second.summary)
  for result in (first,second):
   self.assertLessEqual(len(encode(asdict(result))),size)

class NativeProbe(unittest.TestCase):
 def test_data_lost_revokes_general(self):
  from environment.sandbox.service import Sandbox,_Request
  from tests.phase2_runtime.test_binding import IDS
  import hashlib,time
  root=Path(__file__).resolve().parents[1]/'sandbox_images'
  scripts={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*.py')}
  versions=dict(line.split()[0].split('==') for line in (root/'general.lock').read_text().splitlines())
  def meta(tag,deadline):
   role=tag.split('/')[-1].split(':')[0]
   return dict(Id=IDS[role],Os='linux',Architecture='amd64',Config=dict(Labels={images.ROLE:role}))
  valid=dict(package='_issue_agent_runtime',scripts=scripts,versions=versions,python='3.12.10',import_errors=[])
  for failure in (TimeoutError(),OSError(),None,Fault('ENGINE_OFFLINE','lost')):
   with self.subTest(mode=type(failure).__name__):
    engine=Mock()
    engine.image.side_effect=meta
    engine.probe.side_effect=[valid,failure,valid]
    manager=SimpleNamespace(executions=SimpleNamespace(engine=engine,clock=time.monotonic))
    sandbox=Sandbox(manager)
    self.assertEqual([c.args[0] for c in engine.probe.call_args_list],['general','data'])
    self.assertEqual(engine.image.call_count,2)
    self.assertFalse(any(image.available for image in sandbox.images.values()))
    with self.assertRaises(Fault):
     _Request(manager,sandbox.images)._image(IDS['general'],None)
    engine.create.assert_not_called()
