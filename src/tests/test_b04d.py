import sys, threading, unittest
from unittest.mock import MagicMock, patch
from environment.discovery import scan

class Cutoff(unittest.TestCase):
    def exchange(self,late,status,kind):
        child=MagicMock()
        done=threading.Event()
        child.stdin.__exit__.side_effect=lambda *args: done.set()
        def read():
            if not done.wait(1): raise RuntimeError
            return iter(())
        child.stdout.__iter__.side_effect=read
        child.wait.return_value=status
        def clock():
            return 1.08-.08 if late and sys._getframe(1).f_code.co_name=='send' else 0
        with patch.object(scan.subprocess,'Popen') as pop:
            pop.return_value.__enter__.return_value=child
            data,why=scan._exchange('reader.py',b'fiction',clock,1.08,kind)
        self.assertTrue(done.is_set())
        self.assertEqual(child.stdin.write.call_count,int(not late))
        self.assertEqual(data,{})
        self.assertEqual(why,kind if late else 'PARSER_EXIT')
    def test_writer(self):
        for k in ('AST_TIMEOUT','DEPENDENCY_TIMEOUT'):
            for status in (0,1):
                with self.subTest(k=k,status=status):self.exchange(True,status,k)
    def test_timely(self):
        self.exchange(False,1,'AST_TIMEOUT')
