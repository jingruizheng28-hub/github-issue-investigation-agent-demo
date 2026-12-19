import json,subprocess,sys,unittest,tempfile
from pathlib import Path
from environment.discovery import reader

class LazyReader(unittest.TestCase):
    def test_charge_precedes_parser_import(self):
        # Isolated child only. Block the trusted parser import before any parse.
        script="""import runpy,sys
sys.modules['structure']=None
runpy.run_path(sys.argv[1],run_name='__main__')
"""
        with tempfile.TemporaryDirectory() as root:
            (Path(root)/'demo.py').write_bytes(b'x=1')
            for limit in [2,3]:
                with self.subTest(limit=limit):
                    req=dict(repo=root,files=[['ast','demo.py']],single=limit,total=10)
                    p=subprocess.run([sys.executable,'-I','-B','-S','-c',script,reader.__file__],
                        input=json.dumps(req).encode(),capture_output=True,timeout=5)
                    self.assertEqual(p.stdout.splitlines(),[b'[0,[0,"FILE_LIMIT"]]' if limit==2
                                                            else b'[0,[3,"AST_TIMEOUT"]]'])
                    self.assertEqual(p.returncode==0,limit==2)
