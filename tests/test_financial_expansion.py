import json
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from collections import Counter

import numpy as np
import pandas as pd

from quant_core.factor_diagnostics import diagnostic_publication_summary, evaluate_factor_day
from quant_core import financial_diagnostics
from quant_core.financial_factors import FACTORS
from quant_core.financial_coverage import COUNTS, longest_run, reduce_pool, stages
from quant_core.financial_disclosure import paired_period_row, read_statements, value_columns
from quant_core.financial_evidence_core import discrepancy
from quant_core.financial_expansion_evidence import resolve_documents
from quant_core.financial_filing_campaign import classify_title, date_evidence, selected
from quant_core.financial_exchange_directory import exchange_directory
from quant_core.financial_publication_index import official_copies
from quant_core.financial_page_checks import page_column


class FinancialPublicationTests(unittest.TestCase):
    def evaluate(self, frame, names, directory):
        daily = pd.DataFrame([evaluate_factor_day(frame, name)[0] for name in names])
        return diagnostic_publication_summary(
            daily, directory, {'factor_ids': names}, {'daily': {'rows': len(daily)}}
        )

    def test_all_missing_immature_constant_or_fewer_than_twenty_pairs_block(self):
        for n, observed, values, flag in [
            (24, 24, np.full(24, np.nan), 'insufficient_factor_samples'),
            (24, 0, np.arange(24), 'insufficient_observed_pairs'),
            (24, 24, np.ones(24), 'constant_factor_or_label_in_pairs'),
            (24, 19, np.arange(24), 'insufficient_observed_pairs'),
        ]:
            with self.subTest(flag=flag, observed=observed), tempfile.TemporaryDirectory() as tmp:
                frame = pd.DataFrame(
                    dict(
                        trade_date=pd.Timestamp('2024-02-01'),
                        f=values,
                        observed=np.arange(n) < observed,
                        label_open_post_20=np.arange(n),
                    )
                )
                self.assertIn(flag, evaluate_factor_day(frame, 'f')[0]['status'])
                with self.assertRaisesRegex(ValueError, '无可评价日期'):
                    self.evaluate(frame, ['f'], Path(tmp))
                receipt = json.loads((Path(tmp) / 'blocked.json').read_text(encoding='utf8'))
                self.assertEqual(receipt['computation_status'], 'complete')
                self.assertEqual(receipt['summary']['f']['evaluation_status'], 'insufficient_data')
                self.assertIn('daily', receipt['outputs'])
                self.assertFalse((Path(tmp) / 'report.json').exists())

    def test_partial_results_preserve_unevaluable_factor(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = pd.DataFrame(
                dict(
                    trade_date=pd.Timestamp('2024-02-01'),
                    f=np.arange(24),
                    g=np.nan,
                    observed=True,
                    label_open_post_20=np.arange(24),
                )
            )
            result = self.evaluate(frame, ['f', 'g'], Path(tmp))
            self.assertEqual(result['f']['valid_days'], 1)
            self.assertEqual(result['g']['evaluation_status'], 'insufficient_data')
            self.assertFalse((Path(tmp) / 'blocked.json').exists())

    def test_financial_adapter_publishes_only_when_common_pool_has_evaluation(self):
        day = '2025-01-06'
        factor = next(iter(FACTORS))
        for valid in (False, True):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as tmp, ExitStack() as mocks:
                root = Path(tmp)
                frame = pd.DataFrame(
                    dict(
                        trade_date=pd.Timestamp(day),
                        entry_candidate=True,
                        scorable=True,
                        stage='diagnostic',
                        observed=True,
                        label_open_post_valid_20=True,
                        label_open_post_20=np.arange(24),
                        label_open_post_available_at_20=pd.Timestamp(day, tz='Asia/Shanghai'),
                    )
                )
                for key in FACTORS:
                    frame[key] = np.arange(24) if valid and key == factor else np.nan
                    frame[key + '_status'] = 'valid' if valid and key == factor else 'unverified_version'
                request = dict(
                    start=day,
                    end=day,
                    stage='diagnostic',
                    source_id='frozen',
                    source={},
                    financial_mart={'path': 'mart.json'},
                    groups=5,
                    min_samples=20,
                    factor_ids=list(FACTORS),
                    implementation='fixture',
                )
                inputs = {'acceptance': {}}
                mart = dict(inputs=inputs, cutoff=day, partition={}, dependencies={'core': {}})
                reader = MagicMock(inputs={})
                plan = SimpleNamespace(inputs=inputs, dates={'signal_start': day, 'signal_end': day})
                study = SimpleNamespace(plan=plan, reference={}, reader=reader)
                scope = SimpleNamespace(inputs=inputs, months={day[:7]: 'samples'}, reader=reader)
                for name, result in dict(
                    financial_request=request,
                    read_mart=(mart, 'events'),
                    PublishedStudy=study,
                    HistoricalScope=scope,
                    frozen_history_inputs=(None, None, None, [], {}),
                    audit_sample_times=None,
                    classify_samples=frame,
                    join_signals=frame,
                    implementation_record={'files_sha256': 'fixture'},
                ).items():
                    mocks.enter_context(patch.object(financial_diagnostics, name, return_value=result))
                db = mocks.enter_context(patch.object(financial_diagnostics, 'duckdb'))
                con = db.connect.return_value.__enter__.return_value
                con.execute.return_value.df.side_effect = [pd.DataFrame(), frame]
                args = (SimpleNamespace(warehouse=root), request, root, lambda _: None)
                if valid:
                    financial_diagnostics.compute_financial_diagnostic(*args)
                else:
                    with self.assertRaisesRegex(ValueError, '无可评价日期'):
                        financial_diagnostics.compute_financial_diagnostic(*args)
                self.assertEqual((root / 'report.json').exists(), valid)
                self.assertEqual((root / 'blocked.json').exists(), not valid)
                receipt = json.loads((root / ('report.json' if valid else 'blocked.json')).read_text('utf8'))
                self.assertEqual(
                    receipt['evaluation_status'], 'partially_evaluated' if valid else 'insufficient_data'
                )
                self.assertEqual(receipt['summary'][factor]['valid_days'], int(valid))
                self.assertEqual(receipt['outputs']['daily']['rows'], len(FACTORS))
                self.assertEqual(receipt['outputs']['reasons']['rows'], len(FACTORS))
                self.assertTrue(all((root / ref['path']).is_file() for ref in receipt['outputs'].values()))


class FilingCampaignTests(unittest.TestCase):
    def test_split_heading_and_bank_half_year_require_real_column_evidence(self):
        rows = [(0, x) for x in ['单位：元', '2023 年前三季度     2022 年前三季度', '项目', '（1-9月） （1-9月）',
                                  '一、营业总收入', '2022年半年度 2023年半年度']]
        self.assertEqual(paired_period_row(rows, 2023), '2023年前三季度2022年前三季度')
        self.assertIsNone(paired_period_row([(0, '公司2023年与2022年符合规定')], 2023))

        class Page:
            def get_text(self, sort=False):
                return ('合并利润表\n截至2023年6月30日止六个月期间\n'
                        '（金额单位均为人民币百万元）\n本集团\n附注三   2022年   2023年\n'
                        '一、营业收入\n三、净利润     17    -8')

        item = dict(symbol='000001.SZ', quarter='2023q2', sha256='a', url='sample', announced_on='2023-08-22')
        facts = read_statements([Page()], item, core_fields=['net_profit'], diagnostics={})
        self.assertEqual({r['column']: r['amount_cny'] for r in facts},
                         {'current': -8_000_000, 'comparative': 17_000_000})

    def test_second_pdf_reader_locates_signed_period_column_by_header(self):
        self.assertEqual(
            page_column('2023年前三季度2022年前三季度项目(1-9月)(1-9月)', '合并利润表',
                        'net_profit', '2023q3', '2022q3', 'comparative', 2), 1
        )
        self.assertEqual(
            page_column(
                '项目2022年1-9月2023年1-9月2022年7-9月2023年7-9月',
                '合并利润表',
                'net_profit',
                '2023q3',
                '2023q3',
                'current',
                4,
            ),
            1,
        )
        self.assertEqual(
            page_column(
                '项目2023年1月1日2023年9月30日',
                '合并资产负债表',
                'total_assets',
                '2023q3',
                '2023q3',
                'current',
                2,
            ),
            1,
        )
        self.assertIsNone(
            page_column(
                '项目2023年9月30日2023年1月1日',
                '合并资产负债表',
                'total_assets',
                '2023q3',
                '2022q4',
                'comparative',
                2,
            )
        )
        self.assertIsNone(
            page_column(
                '项目本期发生额上期发生额', '合并利润表', 'net_profit', '2023q3', '2023q3', 'current', 2
            )
        )

    def test_explicit_current_and_ytd_columns_can_be_reversed(self):
        self.assertEqual(value_columns('项目2022年度2023年度', 2023, 4, 'income', False), (1, 0))
        self.assertEqual(value_columns('项目2023年半年度2022年半年度一、营业总收入'
                                       '42公司2023年半年度报告全文', 2023, 2, 'income', False), (0, 1))
        self.assertIsNone(value_columns('项目2023年2022年2023年', 2023, 2, 'income', False))
        self.assertEqual(
            value_columns('项目2022年1-9月2023年1-9月2022年7-9月2023年7-9月', 2023, 3, 'income', True), (1, 0)
        )
        self.assertIsNone(value_columns('项目2023年7-9月2022年7-9月其他两列', 2023, 3, 'income', True))

    def test_exchange_total_counts_groups_with_multiple_attachments(self):
        date = '2020-04-28'

        def row(id, title):
            return dict(
                SECURITY_CODE='600001',
                SSEDATE=date,
                TITLE=title,
                ORG_BULLETIN_ID=id,
                URL=f'/disclosure/listedinfo/announcement/c/{date}/{id}.pdf',
            )

        groups = [
            [row('a', '2020年第一季度报告'), row('b', '2020年第一季度报告正文')],
            [row('c', '董事会决议')],
        ]
        with patch('quant_core.financial_exchange_directory.requests.Session') as new:
            resp = new.return_value.__enter__.return_value.get.return_value
            resp.status_code, resp.content = 200, b'{}'
            resp.json.return_value = {'pageHelp': {'total': 2, 'data': groups}}
            result = exchange_directory(
                '600001.SH', dict(disclosure_from=date, disclosure_to=date), Counter(), classify_title
            )
        self.assertEqual((result['scans'][0]['total_groups'], len(result['entries'])), (2, 3))

    def test_two_cached_catalogues_keep_full_and_body_distinct(self):
        day = '2020-04-28'
        items = [
            dict(
                symbol='600001.SH',
                announced_on=day,
                quarter='2020q1',
                kind='report',
                announcement_id=str(i),
                title='公司2020年第一季度报告' + suffix,
            )
            for i, suffix in enumerate(('', '正文'))
        ]
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / 'issuer.json').write_text('["org"]', encoding='utf8')
            rows = [i | dict(title=i['title'][2:], url='sample' + i['announcement_id']) for i in items]
            (cache / (day + '_' + day + '_periodic.json')).write_text(json.dumps(rows), encoding='utf8')
            results = official_copies(
                '600001.SH',
                items,
                dict(disclosure_from=day, disclosure_to=day),
                cache,
                Counter(),
                classify_title,
                lambda p: json.loads(p.read_text(encoding='utf8')),
            )
        self.assertEqual([results[str(i)]['url'] for i in range(2)], ['sample0', 'sample1'])

    def test_january_opening_does_not_become_previous_december(self):
        class Page:
            def get_text(self, sort=False):
                return (
                    '证券代码：000001 2023年第三季度报告\n合并资产负债表\n2023年09月30日\n'
                    '单位：人民币元\n项目 2023年9月30日  2023年1月1日\n资产总计   120.0   80.0'
                )

        item = dict(
            symbol='000001.SZ', quarter='2023q3', sha256='sample', url='local', announced_on='2023-10-25'
        )
        diag = {}
        result = read_statements([Page()], item, core_fields=['total_assets'], diagnostics=diag)
        self.assertEqual(
            [(r['column'], r['report_period'], r['amount_cny']) for r in result],
            [('current', '2023q3', 120.0)],
        )
        self.assertEqual(diag['opening_comparisons_excluded'], [1])

    def test_classification_and_window(self):
        cfg = dict(report_from='2020q1', report_to='2023q4', report_types=['half', 'q3', 'correction'])
        for title, q, kind, included in [
            ('某公司：2023年半年度报告', '2023q2', 'report', True),
            ('某公司2023年第三季度报告（更正版）', '2023q3', 'corrected_report', True),
            ('关于2023年第三季度报告的更正公告', '2023q3', 'correction_notice', True),
            ('关于前期会计差错更正的公告', None, 'unassigned_correction', True),
            ('2023年半年度报告摘要', '2023q2', 'excluded_related', False),
            ('2022年年度报告', '2022q4', 'report', False),
            ('2019年第三季度报告全文', '2019q3', 'report', False),
        ]:
            self.assertEqual(classify_title(title), (q, kind))
            self.assertEqual(selected(dict(quarter=q, kind=kind), cfg), included)

    def test_storage_directory_never_advances_official_disclosure(self):
        item = dict(
            url='https://disc.static.szse.cn/disc/finalpage/2023-08-24/a.PDF', announced_on='2023-08-25'
        )
        self.assertEqual(date_evidence(item), 'official_disclosure_day_after_pdf_storage')
        self.assertIsNone(date_evidence(item | dict(announced_on='2023-08-23')))
        self.assertIsNone(date_evidence(item | dict(announced_on='2023-08-26')))

    def test_q3_ytd_and_parent_are_separate_and_yuan_scale_keeps_sign(self):
        class Page:
            def get_text(self, sort=False):
                return (
                    '证券代码：000001 2024年第三季度报告\n保证季度报告中财务信息的真实、准确、完整\n'
                    '合并利润表\n单位：人民币千元\n项目  本期发生额  上期发生额\n净利润     2.0    1.0\n'
                    '合并年初到报告期末利润表\n单位：人民币千元\n项目 本期发生额 上期发生额\n净利润    -5.0    3.0\n'
                    '母公司利润表\n净利润     9.0    8.0'
                )

        item = dict(quarter='2024q3', symbol='000001.SZ', sha256='s', url='test', announced_on='2024-10-23')
        diag = {}
        cells = read_statements([Page()], item, core_fields=['net_profit'], diagnostics=diag)
        self.assertEqual(
            [(r['report_period'], r['amount_cny']) for r in cells], [('2024q3', -5000), ('2023q3', 3000)]
        )
        self.assertTrue(diag['domestic_quarter_template'])
        self.assertIn([1, 'income', 'period_columns_unverified'], diag['rejected_headers'])

    def test_basis_needs_earlier_evidence_from_same_issuer(self):
        fields = ['net_profit']

        def example(day, q, doc, standard, issuer='issuer'):
            explicit = standard == 'PRC_CAS'
            item = dict(
                symbol=issuer,
                quarter=q,
                announced_on=day,
                kind='report',
                sha256=doc,
                url='https://example.invalid/',
            )
            cell = dict(
                stock_code=issuer,
                report_period=q,
                disclosure_date=day,
                field='net_profit',
                document_sha256=doc,
                pdf_page=1,
                column='current',
                amount_cny=-7,
                accounting_standard=standard,
                currency_confirmation='explicit' if explicit else 'needs_prior_cny',
            )
            return dict(
                item=item,
                observations=[cell],
                diagnostics=dict(
                    explicit_cas=explicit, alternative_basis=False, domestic_quarter_template=True
                ),
            )

        prior = example('2024-03-20', '2023q4', 'annual', 'PRC_CAS')
        quarter = example('2024-04-20', '2024q1', 'quarter', 'unspecified')
        checks, _, _ = resolve_documents([quarter, prior], [], fields)
        self.assertEqual(checks[-1]['prior_basis_document'], 'annual')
        for annual in [
            example('2024-04-20', '2023q4', 'later', 'PRC_CAS'),
            example('2024-03-20', '2023q4', 'other', 'PRC_CAS', 'other'),
        ]:
            checks, _, _ = resolve_documents([quarter, annual], [], fields)
            self.assertFalse(any(r['document_sha256'] == 'quarter' for r in checks))

    def test_mismatches_remain_signed_and_categorized(self):
        base = dict(reason='amount_mismatch', amount_cny=-10, native_amount=10)
        self.assertEqual(discrepancy(base, []), 'opposite_sign_observed')
        self.assertEqual(discrepancy(base | dict(native_amount=-10000), []), 'unit_scale_candidate')
        self.assertEqual(
            discrepancy(base | dict(native_amount=40), [-10]), 'different_supplier_version_matches_amount'
        )
        self.assertEqual(base['amount_cny'], -10)

    def test_month_denominator_stages_and_consecutive_quarters(self):
        dates = dict(
            train_start='2021-01-01T00:00+08:00',
            validation_start='2024-01-01T00:00+08:00',
            diagnostic_start='2025-01-01T00:00+08:00',
            diagnostic_end='2026-11-01T00:00+08:00',
        )
        frame = pd.DataFrame(
            dict(
                security_id=['a', 'b', 'a'],
                trade_date=pd.to_datetime(['2023-12-28', '2023-12-28', '2023-12-29']),
                earliest_decision_at=pd.to_datetime(['2023-12-29', '2023-12-29', '2024-01-02']).tz_localize(
                    'Asia/Shanghai'
                ),
                report_period=['2023q3', None, '2023q3'],
                usable_from=pd.Timestamp('2023-10-25'),
            )
        )
        for key in COUNTS:
            frame[key] = [True, False, True]
        frame['original_rows'] = 1
        self.assertEqual(stages(frame, dates).tolist(), ['train', 'train', 'validation'])
        summary, _ = reduce_pool(frame, '2023-12', 'frozen', 'all', pd.DataFrame({'security_id': ['a']}))
        self.assertEqual(
            (summary['original_rows'], summary['joint_valid'], summary['joint_issuers']), (3, 2, 1)
        )
        self.assertAlmostEqual(summary['daily_mean_joint'], 0.75)
        self.assertAlmostEqual(summary['daily_p10_joint'], 0.55)
        empty, daily = reduce_pool(frame.iloc[:0], '2023-12', 'common', 'all', pd.DataFrame({'security_id': []}))
        self.assertEqual((empty['original_rows'], empty['joint_valid'], len(daily)), (0, 0, 0))
        self.assertTrue(pd.isna(empty['daily_mean_joint']))
        self.assertEqual(longest_run(['2021q4', '2022q1', '2022q3']), (2, '2021q4', '2022q1'))
