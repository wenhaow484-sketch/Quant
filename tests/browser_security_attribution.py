"""Open the licensed local release, switch quarters and trace a selected stock to both order books."""
import json
import re
from urllib.parse import urlencode

import duckdb
from playwright.sync_api import expect,sync_playwright

import browser_record_names as isolated
from browser_research_lab import ROOT,choose
from quant_core.forward_selection_campaign import status
from quant_core.published_experiments import PublicationReader
from quant_core.stock_names import annotate, names_for_display


def check_page(origin,store):
    reader=PublicationReader(store.settings)
    release=reader.json(json.loads((ROOT/'config/security_attribution_release_v1.json').read_bytes()))
    historical=reader.json(release['historical'])
    url=origin+'/?'+urlencode({'page':'历史回测','result':'local/'+historical['results']['XGBoost']['run']+'/0'})
    before={r['id']:(r['state'],r['published']) for r in store.list()}
    with sync_playwright() as pw, duckdb.connect() as con:
        browser=pw.chromium.launch(channel='chrome',headless=True)
        page=browser.new_page(viewport={'width':1400,'height':1020})
        page.set_default_timeout(35000)
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto(url)
        page.get_by_text('同池基准与模型增量',exact=True).click(timeout=65000)
        expect(page.get_by_role('combobox',name='逐股归因季度')).to_have_count(0)
        page.get_by_text('逐股盈亏与原始订单',exact=True).click(timeout=65000)
        expect(page.get_by_role('combobox',name='逐股归因季度')).to_have_value('2026Q2')
        choose(page,'逐股归因季度','2026Q3')
        expect(page.get_by_text('2026Q3 · 全部起点 · 共',exact=False)).to_be_visible(timeout=30000)
        choose(page,'逐股归因起点','0')
        expect(page.get_by_text('2026Q3 · 起点 0 · 共',exact=False)).to_be_visible(timeout=30000)
        rows=release['quarters']['2026Q3']['details']
        symbol=con.execute('SELECT security_id FROM read_parquet(?) WHERE phase=0 GROUP BY 1 ORDER BY abs(sum(net)) DESC LIMIT 1 OFFSET 1',
                           [str(reader.file(rows))]).fetchone()[0]
        names=names_for_display(store.settings)
        selected=annotate(symbol,names)
        choose(page,'核对证券身份',selected)
        count=sum(con.execute('SELECT count(*) FROM read_parquet(?) WHERE phase=0 AND security_id=?',
                              [str(reader.file(ref)),symbol]).fetchone()[0] for ref in release['order_refs'].values())
        try:
            expect(page.get_by_text(f'{selected} 原始订单 · 全窗口共 {count} 笔',exact=True)).to_be_visible(timeout=30000)
        except AssertionError:
            print('Expected',symbol,count,'observed',page.get_by_text(re.compile(r'原始订单 · 全窗口共')).all_text_contents(),
                  [(label,page.get_by_role('combobox',name=label,exact=True).input_value()) for label in
                   ('逐股归因季度','逐股归因起点','核对证券身份')],flush=True)
            raise
        leaders=con.execute('SELECT security_id FROM read_parquet(?) WHERE phase=0 GROUP BY 1 ORDER BY abs(sum(net)) DESC,security_id LIMIT 3',
                            [str(reader.file(rows))]).df().security_id.tolist()
        grid=page.locator('[class*="st-key-stocks-"] .dvn-scroller').first
        grid.scroll_into_view_if_needed()
        grid.click(position={'x':15,'y':52})
        expect(page.get_by_role('combobox',name='核对证券身份',exact=True)).to_have_value(annotate(leaders[0],names),timeout=20000)
        page.get_by_text('五因子前瞻输入与对照登记',exact=True).click()
        expect(page.get_by_text('最近批次',exact=False)).to_be_visible()
        campaign=status(reader.settings)
        if campaign['registration']:
            plan=reader.json(campaign['registration'])
            expect(page.get_by_text(f"三组模拟账户已登记 · 首个信号 {plan['sessions'][0]['signal']} · "
                                    f"{len(plan['sessions'])} 个决策日",exact=True)).to_be_visible()
            counts=campaign['counts']
            expect(page.get_by_text(f"正式预测已提交 {counts['on_time']} 日，已过开盘截止且缺失 "
                                    f"{counts['missing']} 日。",exact=True)).to_be_visible()
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        assert not errors, errors
        browser.close()
    assert before=={r['id']:(r['state'],r['published']) for r in store.list()}
    print(f'Browser verified 2026Q2/2026Q3, phase 0, security {symbol} and {count} source orders; {len(before)} runs unchanged.')


if __name__=='__main__':
    isolated.main(check_page)
