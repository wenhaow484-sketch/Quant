import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from quant_core.market_seams import KIND, collect, install, proof_coverage, read_index
from quant_core.post_open_core import BRIDGE_POLICY
from quant_core.published_experiments import PublicationReader


class MarketSeamCollectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        warehouse = Path(temp.name)
        self.settings = SimpleNamespace(warehouse=warehouse,reports=warehouse/'reports')
        self.reader = PublicationReader(self.settings)
        self.core = {p:dict(security_days=3,open_selection=p,base_core=p,coverage_complete=True)
                     for p in ('2019-05','2019-06','2019-07')}
        self.market = dict(sources=dict(early_plan='plan',open='open'),
                           months={p:dict(proofs=[]) for p in self.core})

    def test_multiple_window_receipts_count_one_original_batch(self):
        proof = dict(kind=BRIDGE_POLICY,periods=['2019-05','2019-06'],core_references=['2019-05','2019-06'],
                     symbols=['A'],expected_keys=6,verified_keys=6,
                     probe_reference=dict(record=dict(batch_id='batch',manifest_sha256='hash')))
        proof['pass'] = True
        reader = Mock()
        reader.json.side_effect = [proof,proof | {'calendar_hash':'other'}]
        self.assertTrue(proof_coverage(reader,self.core,'2019-05','2019-06',['one','two']))
        other = proof | {'probe_reference':dict(record=dict(batch_id='different',manifest_sha256='hash'))}
        reader.json.side_effect = [proof,other]
        with self.assertRaisesRegex(ValueError,'overlapping'):
            proof_coverage(reader,self.core,'2019-05','2019-06',['one','two'])

    def test_failed_edge_does_not_block_next_available_pair(self):
        blocked = dict(passed=False,stopped_reason='independent_price_conflict')
        passed = dict(passed=True,stopped_reason=None)
        self.settings.reports.mkdir()
        with (patch('quant_core.market_seams.market_batch',return_value=(
                self.reader,'version',self.market,self.core)),
              patch.object(self.reader,'json',side_effect=lambda ref:{'calendar_reference':'clock'}),
              patch('quant_core.market_seams.combined_calendar',return_value=[]),
              patch('quant_core.market_seams.verified_edge',side_effect=[blocked,passed]) as verify,
              patch('quant_core.market_seams.install',return_value='installed')):
            for info in self.core.values():
                info['price_plan'] = 'price'
            result = collect(self.settings)
        outcomes = self.reader.json(result)['outcomes']
        self.assertEqual(verify.call_count,2)
        self.assertEqual(outcomes['2019-05:2019-06']['state'],'blocked')
        self.assertEqual(outcomes['2019-06:2019-07']['seam'],'installed')

    def test_failed_install_keeps_pointer_and_accepted_pair_is_reused(self):
        folder = self.settings.reports / KIND
        folder.mkdir(parents=True)
        docs = {'certificate':dict(left='2019-05',right='2019-06',open_proofs=[{'sha256':'p'}],
                                   source_versions=['2019-05','2019-06'])}
        original = self.reader.json
        with (patch.object(self.reader,'json',side_effect=lambda r:docs[r] if isinstance(r,str) else original(r)),
              patch('quant_core.market_seams.certified_seam',return_value={'keys':6}) as certify):
            install(self.reader,'plan',self.core,'certificate')
            pointer = (folder/'current.json').read_bytes()
            self.assertEqual(read_index(self.reader,'plan')['seams'],{'2019-05:2019-06':'certificate'})
            install(self.reader,'plan',self.core,'certificate')
            self.assertEqual(pointer,(folder/'current.json').read_bytes())
            certify.return_value = {'keys':5}
            with self.assertRaisesRegex(ValueError,'incomplete'):
                install(self.reader,'plan',self.core,'certificate')
            self.assertEqual(json.loads(pointer),json.loads((folder/'current.json').read_bytes()))

    def test_validation_exception_has_a_durable_reason_and_other_pairs_continue(self):
        self.settings.reports.mkdir()
        with (patch('quant_core.market_seams.market_batch',return_value=(
                self.reader,'version',self.market,self.core)),
              patch('quant_core.market_seams.check_edge',side_effect=[
                  ValueError('identity_conflict'),dict(state='published',seam='other')])):
            receipt = self.reader.json(collect(self.settings))
        first = receipt['outcomes']['2019-05:2019-06']
        self.assertEqual(first['reason'],'source_validation_failed')
        self.assertEqual(self.reader.json(first['evidence'])['reason'],'identity_conflict')
        self.assertEqual(receipt['outcomes']['2019-06:2019-07']['state'],'published')
