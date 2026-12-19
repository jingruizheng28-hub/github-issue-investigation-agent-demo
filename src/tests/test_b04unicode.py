import unittest
from environment.exploration.reader import visible_lines
class Unicode(unittest.TestCase):
    def test_scheme(self):
        for h in ('\uff22\uff41\uff53\uff49\uff43','Bearer  '):
            self.assertTrue(list(visible_lines(h+'\r\nfiction'))==[None,None])
