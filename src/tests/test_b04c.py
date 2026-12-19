import unittest
from unittest.mock import patch
from environment.exploration import reader as r, channel

class Pages(unittest.TestCase):
    def test_split(self):
        for i,h in enumerate(['Basic','Bearer','?????','"Cookie":','"Token" =','Authorization:','secret: |+']):
            with self.subTest(index=i):
                m='FictionMarker774'
                lines=list(r.visible_lines(('ordinary\r\n'*(r.SLICE-1))+h+'\r\n  '+m+'\r\n    '+m))
                n=r.SLICE+1
                row=r._read('demo.py',lines,n,n)[0]
                hits=[]
                r._search(hits,'demo.py',lines,n,m,[],0)
                self.assertEqual(row[1:3],[n,n])
                self.assertFalse(m in row[3] or bool(hits))
    def test_control(self):
        lines=list(r.visible_lines('secret: |\n  hidden\nCSV delimiter'))
        self.assertTrue(r._read('demo.py',lines,3,3)[0][3]=='CSV delimiter')
    def test_binding(self):
        channel.reader_command()
        with patch.object(channel.Path,'read_text',return_value='changed'):
            with self.assertRaises(channel.Fault):channel.reader_command()
