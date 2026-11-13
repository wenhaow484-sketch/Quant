import unittest

import duckdb

from quant_core.ml_complete_repair_sources import add_repair_links
from quant_core.ml_complete_independent import (
    BASE_AMOUNTS, check_coverage, check_fix_sources, check_repair_fallbacks, check_repaired_earnings, check_reasons,
)
from quant_core.ml_complete_coverage_stats import coverage_rows
from quant_core.ml_finance_panel import FEATURE_NAMES


class RepairSourceTests(unittest.TestCase):
    def test_independent_coverage_exits_and_changes_do_not_cancel(self):
        with duckdb.connect() as con:
            # Row one drops BP, row two recovers it, row three changes a valid BP.
            for view,prices in [('b','(1,10),(2,NULL),(3,5)'),('a','(1,NULL),(2,10),(3,6)')]:
                columns = ','.join(('price' if k=='bp' else '1')+'::DOUBLE '+name for k,name in FEATURE_NAMES.items())
                con.execute(f'CREATE VIEW {view} AS SELECT id file_row_number,id<>3 price_volume_valid,{columns} '
                            f'FROM (VALUES {prices}) x(id,price)')
            published = coverage_rows(con)
            rows = [(0,2,False,1,1,0),(2,0,False,1,1,0),(0,0,False,1,0,2)]
            checked = check_coverage(rows,published,'test',True)
            self.assertEqual(1,checked['all','bp']['corrected'])
            self.assertEqual(1,checked['price_volume','all_eight']['exited'])
            for row in published:
                if (row['pool'],row['factor'])==('price_volume','all_eight'):
                    row.update(added=0,exited=0)
            with self.assertRaisesRegex(ValueError,'coverage added'):
                check_coverage(rows,published,'test',True)

    def test_reviewed_future_parent_quarantines_book_until_original_is_known(self):
        with duckdb.connect() as con:
            amounts = ','.join('12.0::DOUBLE '+col for col in BASE_AMOUNTS.values())
            columns = ','.join('1.0::DOUBLE '+col for col in FEATURE_NAMES.values())
            con.execute(f"""CREATE TABLE stage_inputs_audit AS SELECT 1 file_row_number,'S' security_id,'S' stock_code,
                DATE '2023-04-20' trade_date,DATE '2022-12-31' report_period,DATE '2023-04-18' first_disclosure,
                true price_volume_valid,12.0 vendor_positive_market_cap_cny,10.0 parent_profit_ttm_cny,
                9.0 consolidated_profit_ttm_cny,{amounts};
                CREATE TABLE inputs AS SELECT * REPLACE(NULL::DOUBLE AS ordinary_book_cny) FROM stage_inputs_audit;
                CREATE TABLE stage_f AS SELECT file_row_number,security_id,stock_code,trade_date,price_volume_valid,{columns}
                    FROM stage_inputs_audit;
                CREATE TABLE new_f AS SELECT * REPLACE(NULL::DOUBLE AS ordinary_book_to_vendor_market_cap) FROM stage_f;
                CREATE TABLE audited_money(ord INTEGER,old_net0 DOUBLE,old_net4 DOUBLE,old_net_fy DOUBLE,
                    old_parent0 DOUBLE,old_parent4 DOUBLE,old_parent_fy DOUBLE);
                CREATE TABLE independent9 AS SELECT security_id,report_period AS part,report_period,trade_date,'book' AS role,
                    'ordinary_book' term,12.0 old_amount,NULL::DOUBLE verified_amount,
                    'future_parent_in_ordinary_book_bridge' decision,first_disclosure AS public_day,trade_date AS valid_through,
                    'parent-equity-page' field_proof,NULL::VARCHAR book_proof,'report-url' url FROM inputs;
                CREATE TABLE signed9(sid VARCHAR,part DATE,term VARCHAR,pub DATE,last_day DATE,witness VARCHAR,
                    replaced_amount DOUBLE,amt DOUBLE);
                CREATE TABLE fixes AS SELECT file_row_number ord,security_id,stock_code,trade_date,report_period,
                    first_disclosure pub,trade_date cutoff,'book' AS role,12.0 old_cny,NULL::DOUBLE new_cny,
                    'parent-equity-page' witness FROM inputs;
                CREATE TABLE changes AS SELECT file_row_number ord,security_id,stock_code,trade_date,price_volume_valid,
                    report_period,'bp' factor FROM inputs""")
            check_fix_sources(con,'test')
            con.execute('UPDATE new_f SET ordinary_book_to_vendor_market_cap=1')
            with self.assertRaisesRegex(ValueError,'factor from dated inputs'):
                check_fix_sources(con,'test')
            con.execute('UPDATE new_f SET ordinary_book_to_vendor_market_cap=NULL')
            con.execute("UPDATE independent9 SET decision='original_unavailable_or_unresolved'")
            with self.assertRaisesRegex(ValueError,'original evidence'):
                check_fix_sources(con,'test')
            con.execute("UPDATE independent9 SET decision='future_parent_in_ordinary_book_bridge'")
            con.execute('DELETE FROM fixes')
            with self.assertRaisesRegex(ValueError,'original evidence'):
                check_fix_sources(con,'test')

    def test_dated_reason_checks_price_volume_membership_and_duplicates(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE gaps AS SELECT DATE '2023-04-20' trade_date,'bp' factor,
                'old_input_version_unresolved' reason,'evidence_unresolved' disposition,false price_volume_valid;
                CREATE TABLE daily_gaps AS SELECT trade_date,factor,reason,disposition,1 n,0 eligible FROM gaps""")
            check_reasons(con,'test')
            con.execute('UPDATE daily_gaps SET eligible=1')
            with self.assertRaisesRegex(ValueError,'daily missing reasons'):
                check_reasons(con,'test')
            con.execute('UPDATE daily_gaps SET eligible=0')
            con.execute('INSERT INTO daily_gaps FROM daily_gaps')
            with self.assertRaisesRegex(ValueError,'duplicate daily missing reason'):
                check_reasons(con,'test')

    def test_prior_ytd_repair_is_subtracted_from_ttm_and_unreproduced_total_is_quarantined(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE stage_inputs_audit AS SELECT 1 file_row_number,DATE '2023-06-30' report_period,
                90.0 parent_profit_ttm_cny,90.0 consolidated_profit_ttm_cny;
                CREATE TABLE inputs AS SELECT * REPLACE(93.0 AS parent_profit_ttm_cny) FROM stage_inputs_audit;
                CREATE TABLE audited_money AS SELECT 1 ord,20 old_parent0,100 old_parent_fy,30 old_parent4,
                    20 old_net0,100 old_net_fy,30 old_net4;
                CREATE TABLE fixes AS SELECT 1 ord,'parent4' AS role,30 old_cny,27 new_cny""")
            check_repaired_earnings(con,'test')
            con.execute('UPDATE inputs SET parent_profit_ttm_cny=87')
            with self.assertRaisesRegex(ValueError,'parent corrected TTM'):
                check_repaired_earnings(con,'test')
            con.execute('UPDATE audited_money SET old_parent_fy=101')
            with self.assertRaisesRegex(ValueError,'parent corrected TTM'):
                check_repaired_earnings(con,'test')
            con.execute('UPDATE inputs SET parent_profit_ttm_cny=NULL')
            check_repaired_earnings(con,'test')

    def test_active_fallback_checks_disclosure_day_and_component_period(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TEMP TABLE independent9(security_id VARCHAR,part DATE,term VARCHAR,public_day DATE,
                valid_through DATE,field_proof VARCHAR,book_proof VARCHAR,edition VARCHAR,future_edition VARCHAR,
                url VARCHAR,decision VARCHAR,old_amount DOUBLE,verified_amount DOUBLE);
                CREATE TEMP TABLE signed9(sid VARCHAR,part DATE,term VARCHAR,pub DATE,last_day DATE,witness VARCHAR,
                    replaced_amount DOUBLE,amt DOUBLE);
                INSERT INTO signed9 VALUES ('S','2021-09-30','assets','2023-01-01','2023-03-01','report-page',9,8);
                CREATE TEMP TABLE stage_ttm_fallbacks(security_id VARCHAR,trade_date DATE,ep_back_period DATE,
                    ep_back_tick DATE,ep_back_value DOUBLE,parent_roe_ttm_back_period DATE,parent_roe_ttm_back_tick DATE,
                    parent_roe_ttm_back_value DOUBLE,roa_ttm_back_period DATE,roa_ttm_back_tick DATE,roa_ttm_back_value DOUBLE);
                INSERT INTO stage_ttm_fallbacks VALUES('S','2023-01-01',NULL,NULL,NULL,NULL,NULL,NULL,
                    '2022-09-30','2022-10-15',.02)""").fetchall()
            check_repair_fallbacks(con)
            con.execute("UPDATE stage_ttm_fallbacks SET trade_date='2023-03-01'").fetchall()
            with self.assertRaisesRegex(ValueError,'previous_end.*report-page'):
                check_repair_fallbacks(con)
            con.execute("UPDATE stage_ttm_fallbacks SET trade_date='2023-03-02'").fetchall()
            check_repair_fallbacks(con)

    def test_correction_date_does_not_imply_regular_report_period(self):
        bundle = {'targets': [{
            'security_id': '600000.SH', 'part': '2022-03-31', 'pub': '2023-04-29',
            'documents': [{'symbol':'600000.SH','announced_on':'2023-04-29','quarter':None,
                'kind':'correction_notice','repair_target_part':'2022-03-31',
                'url':'https://static.cninfo.com.cn/finalpage/2023-04-29/0000000000.PDF'}],
            'fields':[{'report_period':'2023-03-31','term':'assets','lo':'2023-05-04',
                       'hi':'2023-05-10','days':5}]
        }]}
        with duckdb.connect() as con:
            con.execute("""CREATE TEMP TABLE documents(id VARCHAR,symbol VARCHAR,pub DATE,carrier DATE,
                correction DATE,kind VARCHAR,offer BOOLEAN,cached BOOLEAN);
                CREATE TEMP TABLE links(id VARCHAR,stock_code VARCHAR,report_period DATE,kind VARCHAR,
                term VARCHAR,part DATE,lo DATE,hi DATE,weight BIGINT,joint_weight BIGINT)""").fetchall()
            items = {}
            result = add_repair_links(con,items,bundle)
            self.assertEqual(result,add_repair_links(con,items,bundle))
            self.assertEqual((None,'2022-03-31'),con.execute('SELECT carrier,correction::VARCHAR FROM documents').fetchall()[0])
            self.assertEqual(1,con.execute('SELECT count(*) FROM links').fetchall()[0][0])
            bundle['targets'][0]['part'] = '2022-06-30'
            with self.assertRaisesRegex(ValueError,'frozen target'):
                add_repair_links(con,items,bundle)


if __name__=='__main__':
    unittest.main()
