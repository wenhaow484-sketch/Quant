"""Opt-in browser acceptance using the version-pinned early finance release and an isolated workbench."""
import json
from urllib.parse import urlencode

import duckdb
from playwright.sync_api import expect, sync_playwright

from browser_record_names import main, ROOT
from browser_research_lab import choose
from quant_core.published_experiments import PublicationReader
from quant_core.early_financial_live import current


def check(origin,store):
    reader=PublicationReader(store.settings)
    pin=json.loads((ROOT/'config/early_financial_release_v2.json').read_bytes())
    report,_,_=current(reader,pin)
    months=sorted(report['months'])
    if len(months)<2:
        raise ValueError('two published months required for selection acceptance')
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel='chrome',headless=True)
        page=browser.new_page()
        page.set_default_timeout(50000)
        page.goto(origin+'/?'+urlencode({'page':'数据质量'}))
        choose(page,'质量视图','财务与估值')
        expander=page.get_by_text('早期财务输入覆盖',exact=True)
        expect(expander).to_be_visible(timeout=90000)
        expect(page.get_by_role('combobox',name='财务底稿月份')).to_have_count(0)
        expander.click()
        for month in (months[0],months[-1]):
            row=reader.json(report['months'][month]['manifest'])
            choose(page,'财务底稿月份',month)
            expect(page.get_by_text(f"{row['summary']['identity_days']:,} 个历史证券日",exact=False)).to_be_visible()
            with duckdb.connect() as con:
                first=con.execute('SELECT min(trade_date)::DATE FROM read_parquet(?)',
                                  [str(reader.file(row['outputs']['daily']))]).fetchone()[0]
            choose(page,'核对财务缺口日期',str(first))
            expect(page.get_by_role('combobox',name='核对财务缺口日期')).to_have_value(str(first))
        choose(page,'早期财务版本','冻结验收')
        frozen=sorted(reader.json(pin)['months'])
        choose(page,'财务底稿月份',frozen[0])
        count=reader.json(pin)['months'][frozen[0]]['summary']['identity_days']
        expect(page.get_by_text(f"{count:,} 个历史证券日",exact=False)).to_be_visible()
        expander.click()
        expect(page.get_by_role('combobox',name='财务底稿月份')).to_have_count(0)
        browser.close()
    print(f"Chrome verified two monthly identity denominators, daily deficiency selections and a read-only collapsed panel: {months[0]} / {months[-1]}.")


if __name__=='__main__':
    main(check)
