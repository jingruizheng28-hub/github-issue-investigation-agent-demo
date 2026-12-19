import unittest
from environment.sandbox.protocol import Output

class Lines(unittest.TestCase):
    def test_progress(self):
        for ch in (b'O',b'E',b'o',b'e'):
            out=Output()
            out.append(ch,b'run-phase')
            out.append(ch,b'-ready\n-----BE')
            self.assertTrue(b'run-phase-ready\n' in out.out+out.err)
            self.assertFalse(b'-----BE' in out.out+out.err)

    def test_every_split(self):
        for ch in (b'O',b'E',b'o',b'e'):
            for end in (b'-----END RSA PRIVATE KEY-----\nsafe-end\n',b'-----EN'):
                data=b'safe-start\n-----bEgIn RSA PRIVATE KEY-----\nsynthetic_body\n'+end
                for i in range(len(data)+1):
                    out=Output(48)
                    for block in (data[:i],data[i:]):
                        out.append(ch,block)
                        self.assertFalse(b'synthetic_body' in out.out+out.err)
                    self.assertFalse('synthetic_body' in str(out.value()))

    def test_interleaved(self):
        out=Output()
        out.append(b'O',b'-----BEGIN PRIVATE KEY-----\nhidden-part\n')
        out.append(b'E',b'other-channel\n')
        out.append(b'O',b'-----END PRIVATE KEY-----\nend-ok\n')
        self.assertTrue(b'other-channel' in out.err and b'end-ok' in out.out)
        self.assertFalse(b'hidden' in out.out)
