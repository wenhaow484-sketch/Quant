"""无损格式兼容：锁定旧格式载荷及无列但有索引的边界。"""
import unittest

import numpy as np
import pandas as pd

from quant_core.codec import encode_frame,decode_frame,frame_metadata


class CodecCompatibilityTests(unittest.TestCase):
    def mixed_fixture(self):
        frame=pd.DataFrame({
            'integer':pd.Series([1,pd.NA],dtype='Int64'),
            'float32':pd.Series([1.1,np.nan],dtype='float32'),
            'flag':pd.Series([True,pd.NA],dtype='boolean'),
            'date':pd.to_datetime(['2025-01-02',None]).tz_localize('Asia/Shanghai'),
            'category':pd.Categorical(['a','b']),
            'object':[{'normal':('literal',None),'token':'fixture'},[np.int64(2),float('inf')]],
            'binary':[b'prefix-fixture-only-secret-suffix',b'plain'],
            'password':['fixture','fixture'],
        })
        frame.index=pd.MultiIndex.from_tuples([('first',1),('second',2)],names=['part','number'])
        return frame

    def test_mixed_dtypes_keep_legacy_payload_and_redaction(self):
        original=self.mixed_fixture()
        stored,metadata=encode_frame(original,secrets=('fixture-only-secret',))
        self.assertEqual(metadata['payload_sha256'],'2de834b8d7a3ebd79f97de52e683ef8b18fdd54ffd2bf0114c8b56f5a33011a7')
        self.assertEqual(metadata['dtypes'],{name:str(dtype) for name,dtype in original.dtypes.items()})
        self.assertEqual(metadata['index_names'],['part','number'])
        self.assertEqual(metadata['redacted_columns'],['password'])
        restored=decode_frame(stored,metadata)
        self.assertEqual(restored.index.tolist(),original.index.tolist())
        self.assertEqual(restored.binary.tolist(),[b'prefix-[REDACTED]-suffix',b'plain'])
        self.assertEqual(restored.password.tolist(),['[REDACTED]','[REDACTED]'])
        self.assertEqual(restored.object.iloc[0],{'normal':('literal',None),'token':'[REDACTED]'})
        for field in ('integer','float32','flag','date','category'):
            pd.testing.assert_series_equal(restored[field],original[field],check_exact=True)

    def test_zero_column_frame_preserves_nonempty_multiindex(self):
        original=pd.DataFrame(index=pd.MultiIndex.from_tuples([('a',1),('b',2)],names=['part','number']))
        stored,metadata=encode_frame(original)
        self.assertEqual(metadata['rows'],2)
        self.assertEqual(stored['__raw_payload'].tolist(),['[]','[]'])
        restored=decode_frame(stored,metadata)
        self.assertEqual(restored.shape,original.shape)
        self.assertEqual(list(restored.columns),[])
        pd.testing.assert_index_equal(restored.index,original.index)

    def test_hash_only_path_matches_complete_encoding(self):
        mixed = self.mixed_fixture()
        text = pd.DataFrame({'text':['沪深\n行情', '"\\', '🔎', 'trailing ']})
        for frame in (mixed, mixed.iloc[:0], text, pd.DataFrame(), mixed.iloc[:, :0]):
            for secrets in ((), ('fixture-only-secret',)):
                with self.subTest(shape=frame.shape, secrets=bool(secrets)):
                    _, full = encode_frame(frame, secrets)
                    self.assertEqual(frame_metadata(frame, secrets), full)


if __name__=='__main__':unittest.main()
