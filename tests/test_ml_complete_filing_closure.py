import unittest

from quant_core.ml_complete_filing_closure import document_links


class AdditionalFilingLinks(unittest.TestCase):
    def setUp(self):
        self.source=dict(symbol='000001.SZ',announced_on='2022-04-05',quarter='2021q4',
                         url='https://static.cninfo.com.cn/finalpage/2022-04-05/9000000000.PDF')
        self.field=dict(report_period='2022-03-31',term='assets',part='2020-12-31',lo='2022-04-29',
                        hi='2022-05-06',days=4,eligible=2)
        self.target=dict(security_id=self.source['symbol'],part='2021-12-31',pub='2022-04-05',
                         documents=[self.source],fields=[self.field])

    def test_repeat_does_not_double_count_and_a_comparative_keeps_its_period(self):
        bundle={'targets':[self.target]}
        docs,links=document_links([bundle,bundle])
        self.assertEqual((len(docs),len(links)),(1,1))
        self.assertEqual((links[0]['part'],links[0]['report_period'],links[0]['weight']),('2020-12-31','2022-03-31',2))
        self.assertEqual(document_links([{'targets':[]}]),({},[]))

    def test_future_and_mismatched_report_are_rejected(self):
        target=dict(self.target,fields=[dict(self.field,hi='2022-04-05')])
        for invalid in (target,dict(self.target,part='2022-03-31'),dict(self.target,security_id='000002.SZ')):
            with self.subTest(target=invalid),self.assertRaises(ValueError):
                document_links([{'targets':[invalid]}])
