"""Corroborate reported YTD profit by its two explicit ownership components on a dated ordinary statement."""
from .ml_finance_history import SECTORS


def check_definitions(definitions):
    for code,name in [('B002000000','净利润'),('B002000101','归属于母公司所有者的净利润'),('B002000201','少数股东损益')]:
        item = definitions['csmar.FS_Comins.'+code]
        if item['name']!=name or item['unit']!='元' or not item['source_definitions']:
            raise ValueError('CSMAR profit ownership or currency definition changed for '+code)


def add_profit_identity_candidates(con, definitions):
    """Call after proposals() binds deduplicated consolidated ins, clean Panda, dates and all 16 sector tables."""
    check_definitions(definitions)
    # Reject a financial statement for that very fiscal period, including entities that change template.
    sector_periods = ' UNION ALL '.join(f"SELECT Stkcd,EndDate::DATE AS period FROM {prefix}{suffix} WHERE Typrep='A'"
                                        for prefix in SECTORS.values() for suffix in ('bas','ins','scfd','scfi'))
    con.execute('CREATE OR REPLACE TEMP TABLE ownership_sector_periods AS SELECT DISTINCT * FROM ('+sector_periods+')').fetchall()
    propose_amounts(con)


def propose_amounts(con):
    """The two observed amounts must be independently printed in CSMAR and match the same original supplier edition."""
    con.execute("""CREATE OR REPLACE TEMP TABLE profit_identity_checks AS WITH amounts AS (
            SELECT t.sid,t.part,t.term,d.pub,p.version_id,p.retrieved_at,d.member AS date_member,n.src_member,n.src_start,
                n.B002000000::DECIMAL(32,2) AS net,n.B002000101::DECIMAL(32,2) AS parent,
                n.B002000201::DECIMAL(32,2) AS minority,p.net_profit::DECIMAL(32,2) AS panda_net,
                p.parent_profit::DECIMAL(32,2) AS panda_parent
            FROM target t JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub<t.hi
            JOIN clean p ON (p.security_id,p.part,p.pub)=(t.sid,t.part,d.pub)
            JOIN ins n ON n.Stkcd=d.symbol AND n.Accper::DATE=t.part
            WHERE t.term IN ('profit','parent_profit') AND n.Typrep='A'
                AND p.stock_code=p.security_id AND p.if_adjusted=0 AND p.copies=1 AND p.balance_check='pass'
                AND p.reported_currency IN ('CNY','unspecified_by_supplier')
                AND p.reported_unit IN ('元','unspecified_by_supplier')
                AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
                AND p.same_day_contents=1 AND p.statement_package='balance_instant_income_and_cashflow_ytd_candidates'
                AND NOT EXISTS(SELECT 1 FROM ownership_sector_periods s WHERE s.Stkcd=n.Stkcd AND s.period=t.part)
                AND NOT EXISTS(SELECT 1 FROM dates prior WHERE prior.symbol=d.symbol AND prior.period=d.period AND prior.pub<d.pub))
        SELECT DISTINCT sid,part,term,pub,CASE WHEN term='profit' THEN net ELSE parent END AS amt,
            part AS carrier,'general_only' AS template,NULL::VARCHAR AS entity,'csmar_dated_profit_ownership' AS route,
            concat_ws('|',date_member,version_id,src_member||'@'||src_start::VARCHAR,
                 'FS_Comins.B002000000='||net::VARCHAR,'B002000101='||parent::VARCHAR,'B002000201='||minority::VARCHAR) witness,
            retrieved_at::VARCHAR received,NULL::DATE AS cutoff
        FROM amounts a WHERE net=parent+minority AND net=panda_net AND parent=panda_parent
        AND NOT EXISTS (SELECT 1 FROM candidates x WHERE (x.sid,x.part,x.term,x.pub,x.amt,x.template)=
            (a.sid,a.part,a.term,a.pub,CASE WHEN a.term='profit' THEN a.net ELSE a.parent END,'general_only'))""").fetchall()
    con.execute('INSERT INTO candidates BY NAME SELECT * FROM profit_identity_checks').fetchall()
