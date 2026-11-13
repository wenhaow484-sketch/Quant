"""Reconcile a signed previous December close when Panda's comparative contains the opening balance."""


def opening_comparisons(con):
    """Bind proof to the candidate, precise witness and one supplier version.

    Call after candidates, clean, bal and dates are available. A matching row
    explains this single comparative observation. Other candidate disagreements,
    revisions, accounting guards and interval boundaries still apply.
    """
    con.execute("""CREATE OR REPLACE TEMP TABLE opening_comparisons AS
        WITH marked AS (
            SELECT DISTINCT sid,part,term,pub,carrier,amt,template,witness,
                try_cast(regexp_extract(witness,'[|]opening_cny=(-?[0-9]+(?:[.][0-9]+)?)[|]',1) AS DECIMAL(32,2)) opening,
                regexp_extract(witness,'[|]opening_col=([123])[|]',1) opening_col,
                regexp_extract(witness,'[|]previous_close_col=([123])$',1) close_col
            FROM candidates
            WHERE route='printed_comparative' AND template='general_only'
                AND term IN ('assets','liabilities','parent_equity') AND carrier>part AND pub>=carrier
                AND part=make_date(year(carrier)-1,12,31)
                AND regexp_matches(witness,'^[0-9a-f]{64}@[1-9][0-9]*[|](元|千元|万元|百万元)[|]consolidated[|]instant[|]')
                AND regexp_matches(witness,'[|]audited_columns[|]opening_cny=-?[0-9]+([.][0-9]+)?[|]opening_col=[123][|]previous_close_col=[123]$')
        ), exact AS (
            SELECT m.* FROM marked m WHERE opening<>amt AND opening_col<>close_col
            QUALIFY count(DISTINCT opening) OVER(PARTITION BY sid,part,term,pub)=1
        ), anchor AS (
            SELECT DISTINCT m.*,base.pub original_pub,base.version_id original_id,
                latest.version_id comparative_id,b.src_member,b.src_start
            FROM exact m
            JOIN clean latest ON (latest.security_id,latest.part,latest.pub)=(m.sid,m.part,m.pub)
                AND latest.if_adjusted=1
            JOIN clean base ON base.security_id=m.sid AND base.part=m.part AND base.if_adjusted=0 AND base.pub<m.pub
            JOIN dates d ON d.symbol=left(m.sid,6) AND d.period=m.part AND d.pub=base.pub
            JOIN bal b ON b.Stkcd=left(m.sid,6) AND b.Accper::DATE=m.part AND b.Typrep='A'
            WHERE latest.stock_code=m.sid AND base.stock_code=m.sid
                AND (b.IfCorrect='0' AND nullif(b.DeclareDate,'') IS NULL OR b.DeclareDate=base.pub::VARCHAR)
                AND m.amt=CASE m.term WHEN 'assets' THEN base.total_assets WHEN 'liabilities' THEN base.total_liabilities
                            ELSE base.parent_equity END::DECIMAL(32,2)
                AND m.opening=CASE m.term WHEN 'assets' THEN latest.total_assets WHEN 'liabilities' THEN latest.total_liabilities
                            ELSE latest.parent_equity END::DECIMAL(32,2)
                AND m.amt=CASE m.term WHEN 'assets' THEN b.A001000000 WHEN 'liabilities' THEN b.A002000000
                            ELSE b.A003100000 END::DECIMAL(32,2)
                AND NOT EXISTS (
                    SELECT 1 FROM ps other WHERE other.security_id=m.sid AND other.part=m.part AND other.if_adjusted=0
                    AND (other.pub IS NULL OR other.pub<=m.pub AND other.version_id IS DISTINCT FROM base.version_id))
        )
        SELECT *,concat_ws('|',witness,'PandaOriginal='||original_id,'PandaOpening='||comparative_id,
                      'CSMAR='||src_member||'@'||src_start::VARCHAR) resolution_witness
        FROM anchor WHERE original_id IS NOT NULL AND comparative_id IS NOT NULL AND src_member IS NOT NULL
            AND src_start IS NOT NULL
        QUALIFY count(*) OVER(PARTITION BY sid,part,term,pub,template,witness)=1""")


def explained_opening():
    """Match only observation o and printed candidate p inside the Panda conflict predicate."""
    return """EXISTS(SELECT 1 FROM opening_comparisons verified
        WHERE (verified.sid,verified.part,verified.term,verified.pub,verified.template,verified.witness,
               verified.amt,verified.opening,verified.comparative_id)=
              (p.sid,p.part,p.term,p.pub,p.template,p.witness,p.amt,o.amt,o.version_id)
          AND p.route='printed_comparative' AND o.copies=1 AND o.balance_check='pass')"""


def explained_opening_guard():
    """Match the old unresolved-close guard g to its one reinterpreted package."""
    return """EXISTS(SELECT 1 FROM opening_comparisons verified
        WHERE (verified.sid,verified.part,verified.term,verified.pub,verified.template,verified.witness,verified.amt)=
              (p.sid,p.part,p.term,p.pub,p.template,p.witness,p.amt)
          AND p.route='printed_comparative' AND g.stock_code=p.sid AND g.security_id=p.sid AND g.day=p.pub
          AND g.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR
          AND g.field=CASE p.term WHEN 'assets' THEN 'total_assets' WHEN 'liabilities' THEN 'total_liabilities'
                                 WHEN 'parent_equity' THEN 'parent_equity' END
          AND g.field_guard='comparative_close_basis_unresolved' AND g.repair_guard=g.field_guard
          AND g.v1_guard IS NULL AND g.native_value::DECIMAL(32,2)=verified.opening
          AND g.supplier_versions=[verified.comparative_id] AND g.supplier_flags=[1]
          AND g.balance_ok AND g.recognized AND g.supported AND NOT g.bad_date
          AND NOT g.same_day_conflict AND NOT g.partial)"""


def build_opening_policy(con):
    """Precompute both exemptions for the small, physically reconciled candidate set.

    Join opening_policy to candidates on sid, part, term, pub, carrier, template,
    witness, amt and route. Only the original observation and guard conflict tests
    may use these flags. Later version boundaries and other conflict tests still apply.
    """
    con.execute("""CREATE OR REPLACE TEMP TABLE opening_policy AS
        WITH verified AS MATERIALIZED (
            SELECT row_number() OVER () proof_id, *,
                year(part)::VARCHAR||'q'||quarter(part)::VARCHAR period_key,
                CASE term WHEN 'assets' THEN 'total_assets' WHEN 'liabilities' THEN 'total_liabilities'
                          WHEN 'parent_equity' THEN 'parent_equity' END field_key
            FROM opening_comparisons
        ), observation_checks AS (
            SELECT v.proof_id,
                count_if(o.pub IS NULL)=0 AND
                count_if(o.amt=v.opening AND o.version_id=v.comparative_id
                         AND o.copies=1 AND o.balance_check='pass')>0 AND
                count_if(o.copies<>1 OR (o.amt IS NOT NULL AND o.balance_check<>'pass') OR
                    (o.amt<>v.amt AND NOT coalesce(o.amt=v.opening AND o.version_id=v.comparative_id
                         AND o.copies=1 AND o.balance_check='pass',false)))=0 AS observation_ok
            FROM verified v JOIN observations9 o ON (o.sid,o.part,o.term)=(v.sid,v.part,v.term)
                AND (o.pub=v.pub OR o.pub IS NULL)
            GROUP BY v.proof_id
        ), guard_checks AS (
            SELECT v.proof_id,bool_and(coalesce(
                g.day=v.pub AND g.stock_code=v.sid AND g.field_guard='comparative_close_basis_unresolved'
                AND g.repair_guard=g.field_guard AND g.v1_guard IS NULL
                AND g.native_value::DECIMAL(32,2)=v.opening AND g.supplier_versions=[v.comparative_id]
                AND g.supplier_flags=[1] AND g.balance_ok AND g.recognized AND g.supported
                AND NOT g.bad_date AND NOT g.same_day_conflict AND NOT g.partial,false)) AS guard_ok
            FROM verified v JOIN guards g ON (g.security_id,g.report_period,g.field)=(v.sid,v.period_key,v.field_key)
                AND (g.day=v.pub OR g.day IS NULL) AND nullif(g.field_guard,'') IS NOT NULL
            GROUP BY v.proof_id
        )
        SELECT v.sid,v.part,v.term,v.pub,v.carrier,v.template,v.witness,v.amt,'printed_comparative' AS route,
            coalesce(o.observation_ok,false) AS observation_ok,coalesce(g.guard_ok,false) AS guard_ok
        FROM verified v LEFT JOIN observation_checks o USING(proof_id)
                        LEFT JOIN guard_checks g USING(proof_id)""")
