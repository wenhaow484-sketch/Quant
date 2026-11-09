"""Dated, consolidated sector statements. The signed-off native FI reader is version-pinned separately."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256 as digest

from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import registered
from .csmar_indicator_library import IndicatorLibrary, rows
from .csmar_indicator_pit import Unavailable, compute, decimal_value, dependencies, field_value, subject_events
from .csmar_library_release import load_catalog
from .csmar_library_store import is_sector_statement
from .financial_factors import available_time

PROTOCOL = PROJECT_ROOT / 'config/csmar_sector_statements_v1.json'
RELEASE = PROJECT_ROOT / 'config/csmar_sector_release_v1.json'
COLUMNS = ('F011201A', 'F050204C', 'F081603B', 'F060101B')
PROJECT_IDS = dict(zip(COLUMNS, (
    'project.sector.leverage.v1', 'project.sector.roa_ttm.v1',
    'project.sector.reported_revenue_yoy.v1', 'project.sector.cash_profit.v1')))
QUARTERS = {(3, 31), (6, 30), (9, 30), (12, 31)}


class SectorCatalogReader(IndicatorLibrary):
    """Keep the native EndDate in narrow history projections for an explicitly selected catalogue."""
    def native_rows(self, table, symbol, start, end, limit=500, fields=None):
        if fields is not None and is_sector_statement(table):
            fields = list(dict.fromkeys([*fields, 'EndDate', 'InstitutionID']))
        return super().native_rows(table,symbol,start,end,limit,fields)


def amount_digest(values):
    return digest('|'.join(format(v, '.2f') for v in values).encode('ascii')).hexdigest()


def scope_for(kinds):
    return next(iter(kinds)) if len(kinds) == 1 else 'ambiguous' if kinds else 'unknown'


def validate_window(source, anchor, field):
    """The earlier frozen row fences the 9 November export. A NULL never proves agreement."""
    if not anchor:
        raise Unavailable('old_window_anchor_row_absent')
    current = decimal_value(source[field])
    if current is None:
        raise Unavailable('sector_field_missing_or_invalid')
    if current != decimal_value(anchor[field]):
        raise Unavailable('window_amount_absent_or_disagrees')
    if any(source[k] != anchor[k] for k in ('IfCorrect', 'DeclareDate')):
        raise Unavailable('window_revision_flags_disagree')


def visible_main(issuer, stamp, policy):
    if not issuer or not issuer.seen.date() <= stamp.date() <= issuer.last.date():
        raise Unavailable('outside_frozen_identity_observation_span')
    if stamp.date() > issuer.lib.through:
        raise Unavailable('beyond_exported_correction_window')
    eligible = [p for p, (day, _, _) in issuer.public.items()
                if p.isoformat() >= issuer.lib.policy['first_period'] and available_time(day) <= stamp]
    if not eligible:
        raise Unavailable('no_quarter_disclosed_by_decision')
    period = max(eligible)
    _, reason, _ = issuer.public[period]
    if reason:
        raise Unavailable(reason)
    if (stamp.date() - period).days > policy['age_days']:
        raise Unavailable('stale_report')
    return period


def revision_value(base, cells, stamp):
    active = [row for row in cells if available_time(row['day']) <= stamp]
    if not active:
        raise Unavailable('dependency_not_yet_disclosed')
    row = max(active, key=lambda x: x['day'])
    first = min(cells, key=lambda x: x['day'])
    if base['value'] != Decimal(first['amount_cny']) and base['value'] != Decimal(row['amount_cny']):
        raise Unavailable('official_revision_chain_disagrees_with_supplier')
    return dict(base, value=Decimal(row['amount_cny']), public_day=row['day'],
                version_path='dated_original_filing' if row == first else 'dated_comparative_restatement',
                official_cell={k:row[k] for k in ('sha256','physical_page','numeric_column_one_based','day')})


class SectorHistory:
    def __init__(self, settings):
        self.policy = read(PROTOCOL)
        self.lib, self.parent_rules = registered(settings)
        try:
            self.lib.con.fetchall()  # Finish the legacy reader's final scalar query before binding new views.
            self.lib.policy = dict(self.lib.policy, max_quarter_age_days=self.policy['age_days'])
            self.reader, self.catalog, wide, values = load_catalog(settings, self.policy['catalog'])
            if str(self.lib.through) != self.policy['correction_through'] or self.catalog['events'] != self.lib.release['events']:
                raise ValueError('correction window or event release differs')
            if any(wide['parts'][t] != parts for t, parts in self.lib.wide['parts'].items()):
                raise ValueError('old native partitions changed')
            self.facts = defaultdict(list)
            self.kinds = defaultdict(set)
            self.indirect = defaultdict(list)
            self.mappings = []
            fields = {f['id']: f for f in values['fields']}
            for kind, template in self.policy['templates'].items():
                for suffix in ('bas','ins','scfd','scfi'):
                    table = template['prefix'] + suffix
                    stats, parts = values['quality'][table], wide['parts'][table]
                    if (stats['date_field'] != 'EndDate' or stats['grain']['rows_missing_key']
                            or stats['quarantined_csv'] or any(e['table'] == table for e in wide['failed'])):
                        raise ValueError('incomplete registered sector table: '+table)
                    mapping = {}
                    for term, (role, code, name, basis) in self.policy['terms'].items():
                        if role != suffix:
                            continue
                        f = fields[f'csmar.{table}.{code}']
                        lo, hi = template['manual_pages']
                        pages = [r['page'] for r in f['manual_refs'] if lo <= r['page'] <= hi and r['unit'] == '元']
                        if (f['name'] != name or f['unit'] != '元' or not pages
                                or f['printed_types'] != [['N',20,2]] or len(f['source_definitions']) != 1):
                            raise ValueError('unreviewed field dictionary: '+f['id'])
                        self.mappings.append(dict(template=kind, term=term, table=table, field=code, basis=basis,
                                                  unit='yuan', manual_pages=pages, des=list(f['source_definitions'])))
                        mapping[term] = code
                    self.lib.con.read_parquet([str(self.reader.file(d['parquet'])) for d in parts.values()],
                                              union_by_name=True).create_view(table)
                    cols = ['Stkcd','EndDate','InstitutionID','IfCorrect','DeclareDate','src_member','src_start',*mapping.values()]
                    if suffix == 'scfi':
                        companion = fields[f'csmar.{table}.D000100000']
                        if companion['name']!='经营活动产生的现金流量净额' or companion['unit']!='元':
                            raise ValueError('unreviewed indirect cash flow cross-check')
                        cols.append('D000100000')
                    for row in rows(self.lib.con, f"SELECT {','.join(cols)} FROM {table} WHERE Typrep='A'", []):
                        p = date.fromisoformat(row['EndDate'])
                        if (p.month, p.day) not in QUARTERS:
                            continue
                        key = row['Stkcd'], p
                        self.kinds[key].add(kind)
                        if suffix == 'scfi':
                            self.indirect[key,kind,row['InstitutionID']].append(row)
                        for term in mapping:
                            self.facts[key, kind, term].append(row)
            # Comparative revenue has a distinct meaning. The older total only anchors snapshot/version continuity.
            self.anchors = defaultdict(list)
            symbols = sorted({symbol for symbol, _ in self.kinds})
            for row in rows(self.lib.con, """SELECT Stkcd,Accper,B001100000,IfCorrect,DeclareDate,src_member,src_start
                    FROM FS_Comins WHERE Typrep='A' AND Stkcd IN (SELECT unnest(?))""", [symbols]):
                self.anchors[row['Stkcd'], date.fromisoformat(row['Accper'])].append(row)
            self.comparators = defaultdict(list)
            checks = {'F080603A':'总资产增长率C', 'F081004B':'净利润增长率D'}
            for code,name in checks.items():
                f = self.lib.catalog['csmar.FI_T8.'+code]
                definition = next(iter(f['source_definitions'].values()))['definition']
                if (not self.lib.trusted['FI_T8'] or f['name'] != name or
                        (code=='F081004B' and '本期报告披露的净利润上年同期金额' not in definition)):
                    raise ValueError('comparative control definition changed')
            for row in rows(self.lib.con, """SELECT Stkcd,Accper,F080603A,F081004B,src_member,src_start
                    FROM FI_T8 WHERE Typrep='A' AND Source='0' AND Stkcd IN (SELECT unnest(?))""", [symbols]):
                self.comparators[row['Stkcd'],date.fromisoformat(row['Accper'])].append(row)
            rev = self.policy['known_revision']
            ref = read(PROJECT_ROOT / rev['release'])[rev['evidence']]
            self.revision_ref = ref
            self.cells = [r for r in self.reader.json(ref)['original_cells']
                          if r['symbol'] == rev['security'] and r['quarter'] == '2022q4' and r['field'] == 'net_profit']
            if (sorted(r['day'] for r in self.cells) != [rev['first'],rev['revised']] or
                    len({r['sha256'] for r in self.cells}) != 2):
                raise ValueError('two distinct dated official cells required')
        except BaseException:
            self.lib.__exit__(None, None, None)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.lib.__exit__(*args)

    def revision_term(self, issuer, term, period, stamp):
        book = self.policy['known_revision']
        base = issuer.term(term, period, stamp)
        if (issuer.security, term, str(period)) == (book['security'], book['term'], book['period']):
            return revision_value(base, self.cells, stamp)
        return base

    def term(self, issuer, symbol, kind, term, period, stamp):
        key = symbol, period
        if stamp.date() > self.lib.through:
            raise Unavailable('beyond_exported_correction_window')
        if scope_for(self.kinds.get(key, set())) != kind:
            raise Unavailable('dependency_template_absent_changed_or_ambiguous')
        selected = self.facts.get((key, kind, term), [])
        if len(selected) != 1:
            raise Unavailable('missing_sector_statement_row' if not selected else 'conflicting_sector_statement_rows')
        row = selected[0]
        if not row['InstitutionID']:
            raise Unavailable('missing_reporting_entity')
        suffix, code, name, basis = self.policy['terms'][term]
        table = self.policy['templates'][kind]['prefix'] + suffix
        first, reason, date_sources = issuer.public.get(period, (None,'missing_actual_dependency_date',[]))
        if reason:
            raise Unavailable(reason)
        if available_time(first) > stamp:
            raise Unavailable('dependency_not_yet_disclosed')
        if term == 'ocf':
            other = self.indirect.get((key,kind,row['InstitutionID']),[])
            if len(other)>1:
                raise Unavailable('conflicting_indirect_scope')
            if other and (check := decimal_value(other[0]['D000100000'])) is not None and check != decimal_value(row[code]):
                raise Unavailable('sector_direct_indirect_disagree')
        regular = [r for r in issuer.data['FI_T1'][period] if r['Source']=='0' and r['Typrep']=='A']
        if len(regular) != 1:
            raise Unavailable('missing_or_ambiguous_periodic_report')
        witness = None
        if term == 'reported_revenue':
            anchors = self.anchors.get(key, [])
            for hold in self.policy['comparative_holds']:
                if ((issuer.security, str(period), term) == (hold['security'],hold['period'],hold['term'])
                        and available_time(hold['day']) <= stamp):
                    raise Unavailable('filing_comparative_changed_basis')
            control = self.policy['revenue_controls'].get(issuer.security)
            if control and control['template'] == kind and available_time(control['day']) <= stamp:
                current = date.fromisoformat(control['period'])
                dates = [current, current.replace(year=current.year-1)]
                number = decimal_value(row[code])
                if (period in dates and number is not None and
                        amount_digest([number]) == control['cell_sha256'][dates.index(period)]):
                    witness = control
            anchor = anchors[0] if len(anchors) == 1 else None
            if not witness:
                validate_window(row, anchor, code)
            # AEC identifies a generic report object. No sector crosswalk is certified for a changed revenue event.
            changes = subject_events(issuer.events[period], 'FS_Comins', code, name, first)
            related = [e for e in issuer.events[period] if e['state_role'] not in ('B','C','D')
                       and e['ReportObject'] in (None,'2') and (e['AccountingSubjectCode'] in (code,'B001101000')
                       or e['AccountingSubject'] in ('营业收入','营业总收入'))]
            if changes or related:
                raise Unavailable('sector_revenue_correction_crosswalk_unverified')
            fact = field_value(row, term, ('FS_Comins',code,name), period, stamp, first, [], [])
            if witness:
                fact.update(public_day=witness['day'], version_path='dated_filing_as_presented',
                            official_cell=dict(pdf_sha256=witness['pdf_sha256'],page=witness['page']))
        else:
            generic_table, generic_code, generic_name = self.lib.policy['terms'][term]
            if (code,name) != (generic_code,generic_name):
                raise Unavailable('generic_subject_definition_differs')
            mirrors = [r for r in issuer.data[generic_table][period] if r['Typrep']=='A']
            if len(mirrors) != 1:
                raise Unavailable('old_window_anchor_row_absent_or_ambiguous')
            anchor = mirrors[0]
            validate_window(row, anchor, code)
            fact = issuer.term(term, period, stamp)
            # Even an exact generic correction chain belongs to the stated report object.
            if fact['version_path'] != 'supplier_supported_no_reported_change':
                raise Unavailable('sector_changed_subject_crosswalk_unverified')
        return dict(fact, table=table, field=code, basis=basis, template=kind, entity=row['InstitutionID'],
                    source_member=row['src_member'], source_offset=row['src_start'], date_sources=date_sources,
                    old_window_anchor=(dict(member=anchor['src_member'], offset=anchor['src_start'])
                                       if anchor and not witness else None),
                    currency_basis='domestic_periodic_yuan', scope='A')

    def formula(self, issuer, symbol, kind, spec, period, stamp, get_term=None):
        col = spec['id'].split('.')[-1]
        path = PROJECT_IDS[col]
        parts = []
        fetch = get_term or self.term
        try:
            for name, p in dependencies(spec, period):
                key = 'reported_revenue' if name == 'revenue' else name
                parts.append(fetch(issuer, symbol, kind, key, p, stamp))
            if len({(f['template'], f['entity'], f['scope'], f['currency_basis']) for f in parts}) != 1:
                raise Unavailable('incompatible_component_entity_scope_currency')
            values = [f['value'] for f in parts]
            result = compute(spec, period, values)
            evidence, validation = None,'same_report_supplier_supported'
            control = self.policy['revenue_controls'].get(issuer.security)
            if (col in ('F011201A','F060101B') and control
                    and (str(period),kind) == (control['period'],control['template'])
                    and available_time(control['day']) <= stamp):
                if amount_digest(values) != control['same_report'][col]:
                    raise Unavailable('official_same_report_components_disagree')
                evidence = control['pdf_sha256']
                validation = 'dated_filing_components'
            if col == 'F081603B':
                if not control or (str(period),kind) != (control['period'],control['template']):
                    raise Unavailable('comparative_accounting_basis_unverified')
                if available_time(control['day']) > stamp:
                    raise Unavailable('comparative_evidence_not_yet_public')
                if amount_digest(values) != control['pair_sha256']:
                    raise Unavailable('filing_comparative_changed_basis')
                evidence = control['pdf_sha256']
                validation = 'dated_filing_components'
            if col == 'F050204C':
                control = self.policy['ttm_control']
                if (issuer.security,str(period)) == (control['security'],control['period']):
                    if available_time(control['day']) > stamp or amount_digest(values) != control['components_sha256']:
                        raise Unavailable('ttm_components_disagree_with_dated_filings')
                    evidence,validation = control['components_sha256'],'dated_filing_components'
                else:
                    if kind == 'insurance':
                        raise Unavailable('insurance_cross_period_accounting_regime_unverified')
                    evidence = self.ttm_comparability(issuer,symbol,period,values,result)
                    validation = 'supplier_report_comparative_and_native_ttm'
            return dict(id=path, value=float(result), status=validation, evidence=evidence, parts=parts)
        except Unavailable as exc:
            return dict(id=path, value=None, status=str(exc), evidence=None, parts=parts)

    def ttm_comparability(self, issuer, symbol, period, values, result):
        comparators = self.comparators.get((symbol,period),[])
        native = [r for r in issuer.data['FI_T5'][period] if r['Typrep']=='A' and r['Source']=='0']
        if len(comparators)!=1 or len(native)!=1:
            raise Unavailable('missing_unique_comparative_indicator')
        row = comparators[0]
        actual = decimal_value(native[0]['F050204C'])
        tolerance = decimal_value(self.lib.policy['tolerance'])
        if actual is None or abs(actual-result)>tolerance:
            raise Unavailable('native_ttm_or_component_basis_unverified')
        # 资产均值用本期及上年同期的期末余额。中期净利润专用 D 型来自本期报告所列比较数。
        checks = [('F080603A',values[-2],values[-1])]
        if period.month!=12:
            checks.append(('F081004B',values[0],values[2]))
        for col,current,prior in checks:
            reported = decimal_value(row[col])
            if not prior or reported is None or abs((current-prior)/abs(prior)-reported)>tolerance:
                raise Unavailable('supplier_comparative_absent_or_basis_disagrees')
        return dict(type='supplier_arithmetic', fields=[c for c,_,_ in checks],
                    comparison_member=row['src_member'],comparison_offset=row['src_start'],
                    ttm_member=native[0]['src_member'],ttm_offset=native[0]['src_start'])
