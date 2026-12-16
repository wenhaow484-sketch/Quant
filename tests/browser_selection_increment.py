"""Open the published release in Chrome using a private copy of the workbench state."""
import json
from urllib.parse import urlencode

from playwright.sync_api import expect,sync_playwright

import browser_record_names as isolated
from browser_research_lab import ROOT,choose
from quant_core.published_experiments import PublicationReader


def check_page(origin,store):
    pins=json.loads((ROOT/'config/selection_release_v1.json').read_text(encoding='utf8'))
    reader=PublicationReader(store.settings)
    pilot,long=[reader.json(pins[k]) for k in ('pilot','historical')]
    before={r['id']:(r['state'],r['published']) for r in store.list()}
    def ledger(run):
        return origin+'/?'+urlencode({'page':'历史回测','result':f'local/{run}/0'})
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel='chrome',headless=True)
        page=browser.new_page(viewport={'width':1450,'height':1000})
        page.set_default_timeout(25000)
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto(ledger(long['results']['XGBoost']['run']))
        expect(page.get_by_text('同池基准与模型增量',exact=True)).to_be_visible(timeout=60000)
        expect(page.get_by_text('分季度差异与持仓暴露',exact=True)).to_have_count(0)
        page.get_by_text('同池基准与模型增量',exact=True).click()
        page.get_by_text('分季度差异与持仓暴露',exact=True).click(timeout=45000)
        choose(page,'暴露估值日','2025-12-31')
        expect(page.get_by_text('当日冻结候选 4,948 只',exact=False)).to_be_visible()
        page.get_by_text('三动量前瞻留档进度',exact=True).click()
        expect(page.get_by_text('已登记 20 日',exact=False)).to_be_visible()
        page.get_by_text('固定窗口 · 60 日',exact=True).click()
        expect(page.get_by_role('combobox',name='暴露估值日')).to_have_count(0)
        page.goto(ledger(pilot['prefix_checks']['full_cash']['run']))
        page.get_by_text('选股与成交归因',exact=True).click(timeout=60000)
        expect(page.get_by_text('选股、成交和仓位归因',exact=True)).to_be_visible(timeout=60000)
        choose(page,'调仓起点','19')
        expect(page.get_by_text('持股及成交差异 +0.00',exact=False)).to_be_visible()
        expect(page.get_by_text('现金 +8.35',exact=False)).to_be_visible()
        page.get_by_text('候选分母与期末未退出持仓',exact=True).click()
        expect(page.get_by_text('截止日空仓',exact=True)).to_be_visible()
        choose(page,'核对信号日','2023-08-01')
        diag=reader.json(pins['quote_diagnostics'])['id']
        page.goto(origin+'/?'+urlencode({'page':'研究实验','experiment':diag}))
        heading=page.get_by_text('分组报价路径（无成本，按期限分相位）',exact=True)
        expect(heading).to_be_visible(timeout=40000)
        heading.click()
        expect(page.get_by_role('combobox',name='报价路径起点')).to_be_visible()
        assert not errors,errors
        browser.close()
    assert before=={r['id']:(r['state'],r['published']) for r in store.list()}
    print(f'Chrome verified both comparison windows, dated exposure, forward status, cash phase and quote path; {len(before)} runs unchanged.')


if __name__=='__main__':
    isolated.main(check_page)
