import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from quant_core.market_factor_follow import follow
from quant_core.market_factor_sources import certified_seam, seam_index_path
from quant_core.post_open_core import BRIDGE_POLICY


class MarketSeamInputsTests(unittest.TestCase):
    def setUp(self):
        self.left, self.right = '2019-06', '2019-07'
        self.months = {p:dict(base_core=p+'-core',open_selection=p+'-open') for p in (self.left,self.right)}
        raw = [dict(record=dict(batch_id=str(i))) for i in range(2)]
        versions = [self.months[p]['base_core'] for p in (self.left,self.right)]
        bridge = dict(source_versions=versions,expected_keys=4,symbols=['A','B'])
        self.docs = {
            'seam':dict(left=self.left,right=self.right,plan='history',source_versions=versions,
                        passed=True,bridge_plan='plan',close_bridge='close',open_proofs=['open0','open1']),
            'plan':bridge, 'close':dict(plan=deepcopy(bridge),raw_references=raw,pass_=True,
                aggregate_comparison={'pass':True,'equal_price_keys':4}),
        }
        self.docs['close']['pass']=self.docs['close'].pop('pass_')
        for i,symbol in enumerate(bridge['symbols']):
            self.docs[f'open{i}'] = dict(kind=BRIDGE_POLICY,periods=[self.left,self.right],
                core_references=[self.months[p]['open_selection'] for p in (self.left,self.right)],
                probe_reference=raw[i],verified_keys=2,expected_keys=2,symbols=[symbol],**{'pass':True})
        self.reader = Mock()
        self.reader.json.side_effect = self.docs.__getitem__

    def check(self):
        return certified_seam(self.reader,'seam','history',self.left,self.right,self.months)

    def test_complete_seam_is_bound_to_the_two_core_versions_and_exact_probes(self):
        result = self.check()
        self.assertEqual((result['batches'],result['symbols'],result['keys']),(2,2,4))
        self.docs['open1']['core_references'][1]='other_open'
        with self.assertRaises(ValueError):
            self.check()

    def test_incomplete_replayed_or_overlapping_proofs_cannot_admit_unverified_securities(self):
        for problem in ('missing','duplicate','overlapping_symbols','other_request','wrong_keys'):
            original = deepcopy(self.docs)
            with self.subTest(problem=problem):
                if problem=='missing':
                    self.docs['seam']['open_proofs'].pop()
                elif problem=='duplicate':
                    self.docs['seam']['open_proofs']=['open0','open0']
                elif problem=='overlapping_symbols':
                    self.docs['open1']['symbols']=['A']
                elif problem=='other_request':
                    self.docs['open1']['probe_reference']=dict(record=dict(batch_id='other'))
                else:
                    self.docs['open1'].update(expected_keys=1,verified_keys=1)
                with self.assertRaises(ValueError):
                    self.check()
            self.docs.clear()
            self.docs.update(original)

    def test_new_seam_triggers_sync_without_a_new_month(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = SimpleNamespace(reports=root/'reports',config_path=root/'config.toml',data_root=root)
            pointer = seam_index_path(settings)
            pointer.parent.mkdir(parents=True)
            calls = 0
            def wait(_):
                nonlocal calls
                calls+=1
                if calls==1:
                    pointer.write_text(json.dumps({'sha256':'new'}),encoding='utf-8')
                else:
                    raise StopIteration
            market = dict(months={},periods=['2019-07'],sources={'labels':None})
            with (patch('quant_core.infra.publication.PublicationReader') as reader,
                  patch('quant_core.market_factor_follow.current_market',return_value=({'sha256':'m'},market)),
                  patch('quant_core.market_factor_follow.subprocess.run',return_value=SimpleNamespace(returncode=0)) as sync,
                  patch('quant_core.market_factor_follow.time.sleep',side_effect=wait)):
                reader.return_value.json.return_value={'fingerprint':'plan'}
                with self.assertRaises(StopIteration):
                    follow(settings)
                self.assertEqual(sync.call_count,2)
                for call in sync.call_args_list:
                    self.assertTrue({'--write', '--source-updates-only'} <= set(call.args[0]))
