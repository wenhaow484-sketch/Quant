"""Known interruption gap in V9 request accounting, using isolated receipts."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core.lake import sha256
from quant_core.ml_complete_receipts import request_totals


class V9MeterInterruptionTests(unittest.TestCase):
    def test_market_acquisition_counts_two_network_events_and_rejects_other_batches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = SimpleNamespace(raw=root / 'raw', warehouse=root, data_root=root)

            def output(name, value):
                path = root / name
                path.write_text(json.dumps(value), encoding='utf-8')
                return dict(path=name, sha256=sha256(path))

            batch = dict(batch_id='synthetic-batch', manifest_sha256='a' * 64)
            auth = dict(request_id='synthetic-auth', kind='authentication')
            business = dict(request_id='synthetic-business', kind='business')
            replay = output('replay.json', dict(results=[dict(record=batch, reused=True)], network_transfers=[]))
            market = output('market.json', dict(statistics=dict(requests=[auth]), outputs=dict(receipt=replay)))
            acquisition = output('acquisition.json', dict(results=[dict(record=batch, reused=False)],
                network_transfers=[auth, business]))
            directory = output('directory.json', dict(statistics=dict(requests=0, original_requests=4191)))
            pins = dict(market=market, directory=directory, market_acquisition=acquisition)
            totals = request_totals(settings, pins)
            self.assertEqual(totals['panda_http'], 2)
            self.assertEqual(totals['panda_business'], 1)
            self.assertEqual(totals['directory_http'], 4191)
            pins['market_acquisition'] = output('wrong.json', dict(results=[dict(record=dict(
                batch_id='another-batch', manifest_sha256='b' * 64))], network_transfers=[auth, business]))
            with self.assertRaisesRegex(ValueError, '批次不一致'):
                request_totals(settings, pins)

    def test_old_failed_receipt_must_not_hide_new_download_before_parsing(self):
        # Parser A recorded one failed request. Parser B subsequently fetched the
        # same URL with two attempts, saved its URL sidecar, then was interrupted
        # before writing its own parse receipt. Both network events must count.
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary)
            root = raw / 'official_filings' / 'ml_complete_v9'
            key = 'a' * 64
            old = root / 'documents' / 'parser-a' / 'receipts' / key[:2] / (key + '.json')
            new = root / 'pdf_by_url' / key[:2] / (key + '.json')
            old.parent.mkdir(parents=True)
            new.parent.mkdir(parents=True)
            old.write_text(json.dumps(dict(sid='000001.SZ', pub='2021-01-01',
                url='https://static.cninfo.com.cn/example.pdf', requests=1,
                received='2026-11-13T01:00:00+00:00',
                bytes=0, error='public_transport_error')), encoding='utf-8')
            new.write_text(json.dumps(dict(url='https://static.cninfo.com.cn/example.pdf',
                received='2026-11-13T02:00:00+00:00',
                document=dict(path='new.pdf', sha256='b' * 64),
                requests=2, bytes=100)), encoding='utf-8')
            with patch('quant_core.ml_complete_receipts.PublicationReader') as reader:
                reader.return_value.json.side_effect = [dict(statistics=dict(requests=0)), dict(statistics={})]
                totals = request_totals(SimpleNamespace(raw=raw), dict(directory={}, market={}))
            self.assertEqual(totals['pdf_http'], 3)
            self.assertEqual(totals['pdf_response_bytes'], 100)


if __name__ == '__main__':
    unittest.main()
