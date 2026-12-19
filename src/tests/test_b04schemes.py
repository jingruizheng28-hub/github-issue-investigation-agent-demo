import unittest
from agent.context import sanitize,project_source
from shared.display import streams
from environment.sandbox.protocol import Output

class Schemes(unittest.TestCase):
    def test_existing_block(self):
        for scheme in ('Basic','Bearer'):
            t='Token:\n'+scheme+'\nfiction932\nHTTP 422\nCSV delimiter'
            for fn in sanitize,project_source:
                self.assertTrue(fn(t)=='[redacted]')
            o=Output()
            for ch in o.pending:o.append(ch,t.encode())
            d=o.value()
            for text in (streams(t),d['stdout'],d['stderr']):
                self.assertTrue('fiction932' not in text and 'HTTP 422' in text)
