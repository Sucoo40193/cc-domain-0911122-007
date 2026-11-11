import tempfile,unittest,json,urllib.request,http.client,urllib.error
from pathlib import Path
from lab.portal import serving
class PortalSource(unittest.TestCase):
    def test_unknown_submission_result_is_queryable(self):
        with tempfile.TemporaryDirectory() as d,serving(Path(d)/'portal.sqlite3') as (url,portal):
            token=portal.login();p={'request_id':'r1','party':'customer-a','cutoff':'2026-11-01','source_digest':'a'*64,'rows':[{'key':'i1','currency':'CNY','amount':'12.50','difference':True,'reason':'金额需复核'}]};portal.drop_next=True
            req=urllib.request.Request(url+'/submit',data=json.dumps(p).encode(),headers={'Cookie':'portal='+token})
            with self.assertRaises(http.client.RemoteDisconnected):urllib.request.urlopen(req,timeout=3)
            with urllib.request.urlopen(url+'/receipt?request_id=r1') as r:self.assertTrue(json.load(r)['exists'])
            old=portal.lookup('r1');self.assertTrue(portal.save(p)['reused']);self.assertEqual(old,portal.lookup('r1'))
    def test_precision_and_conditional_fields(self):
        with tempfile.TemporaryDirectory() as d,serving(Path(d)/'portal.sqlite3') as (_,portal):
            p={'request_id':'r1','party':'customer-a','cutoff':'2026-11-01','source_digest':'a'*64,'rows':[{'key':'i1','currency':'JPY','amount':'12.50','difference':False,'reason':''}]}
            with self.assertRaises(ValueError):portal.save(p)
            p['rows'][0].update(currency='CNY',difference=True)
            with self.assertRaises(ValueError):portal.save(p)
