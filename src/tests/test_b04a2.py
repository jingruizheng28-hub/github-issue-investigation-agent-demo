import unittest
from agent.context import sanitize,project_source

class Uncertain(unittest.TestCase):
    def test_unknown(self):
        for key in ['private_key','private-key','passphrase','token']:
            for value in ['"open',"'open",'"""open','[open','{','open\\','\n"open','\nfirst\\\nsecond\\']:
                with self.subTest(size=len(value)):
                    for fn in (sanitize,project_source):
                        self.assertFalse('VALUE_CANARY' in fn(key+'='+value+'\nVALUE_CANARY\nVALUE_CANARY'))
    def test_terminal(self):
        for fn in (sanitize,project_source):
            for header in ['token: "closed"','Cookie: |+\n  data','passphrase: [1,2]']:
                self.assertTrue(fn(header+'\nHTTP 422\nCSV').endswith('HTTP 422\nCSV'))
            self.assertFalse('VALUE_CANARY' in fn('-----BEGIN DEMO-----\nVALUE_CANARY'))
