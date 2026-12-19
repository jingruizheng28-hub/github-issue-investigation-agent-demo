import unittest
from tests.phase1_acceptance.judge import pinned,frozen_hashes
from tests.phase1_acceptance.samples import pagination,digest,FILES
class Pins(unittest.TestCase):
 def test_pins(self):
  for k in ('broken','fixed','wrong'):
   lf={n:digest(b) for n,b in pagination(k).items()}
   cr={n:digest(b.replace(b'\n',b'\r\n')) for n,b in pagination(k).items()}
   self.assertTrue(pinned(k,lf))
   self.assertTrue(pinned(k,cr))
   self.assertFalse(pinned(k,lf|{FILES[0]:cr[FILES[0]]}))
   self.assertFalse(pinned(k,lf|{FILES[1]:digest(b'changed')}))
   self.assertFalse(pinned(k,frozen_hashes('fixed' if k=='broken' else 'broken')))
