import unittest
from environment.sandbox.protocol import Output,Transcript
from environment.results import _texts,convert
from tests.sandbox.test_results import execute,fixture
M='CANARY_FICTION_933'
class Streams(unittest.TestCase):
    def test_all_splits(self):
        for head in ['Token:', '"Cookie" =','passphrase:', 'access_key_id:','Bearer','Basic','Ｔｏｋｅｎ：','secret: |+']:
            raw=(head+'\r\n\n  '+M+'\n    '+M+'\nHTTP 422 retained\n').encode()
            for split in range(len(raw)+1):
                out=Output()
                for ch in (b'O',b'E',b'o',b'e'):
                    out.append(ch,raw[:split])
                for ch in (b'e',b'o',b'E',b'O'):
                    out.append(ch,raw[split:])
                facts=out.value()
                self.assertFalse(M in str(facts))
                self.assertFalse(facts['truncated'])
                self.assertEqual(facts['stdout'].count('HTTP 422 retained'),2)
                self.assertEqual(facts['stderr'].count('HTTP 422 retained'),2)

    def test_bytes(self):
        for head in ['Token:\n', 'Bearer\r\n','password=\n\n', 'api_key: >-\n  ']:
            out=Output()
            for b in (head+M).encode():out.append(b'O',bytes([b]))
            out.append(b'E',b'CSV retained\n')
            self.assertFalse(M in str(out.value()))
            self.assertTrue(b'CSV retained' in out.err)
            self.assertFalse(M in str(_texts('ok',[],{'stdout':head+M},False,4000)))

    def test_pem(self):
        text='Token: known\nHTTP 422\n-----BEGIN PRIVATE KEY-----\n'+M
        out=Output()
        for b in text.encode():out.append(b'o',bytes([b]))
        raw=out.value()
        self.assertFalse(M in str(raw))
        self.assertTrue('HTTP 422' in raw['stdout'])

    def test_detail(self):
        for text in ['[redacted] '+M,'Token:\n'+M,'passphrase: '+M]:
            t=Transcript('RUN_TESTS')
            t._report(dict(kind='detail',test='x',category='failures',reason=text),1)
            self.assertFalse(M in str(t.facts))

    def test_scoped(self):
        s=fixture(['fail','fail'])
        def bad(self):self.fail('Cookie:\n'+M)
        type(list(s)[0]).test_000=bad
        call,t=execute(s)
        result=convert(call,call.receipt)
        self.assertFalse(M in str(t.facts) or M in str(result))
        self.assertTrue('expected 42' in result.summary)
        self.assertEqual(result.tests_run,2)
