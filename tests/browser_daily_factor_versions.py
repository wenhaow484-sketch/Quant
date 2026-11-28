"""Exercise the two fixed-score versions through their parent experiment's normal list."""
import json
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main


def check(origin, store):
    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root/'research/factors/daily_top4_20261127.json').read_bytes())
    query = urlencode({'page':'研究实验','study':registry['study']})
    with sync_playwright() as p:
        browser = p.chromium.launch(channel='chrome',headless=True)
        page = browser.new_page()
        page.set_default_timeout(40000)
        page.goto(origin+'/?'+query)
        page.get_by_text('实验概览',exact=True).click()
        rows = page.locator('[class*="st-key-model_row_"]')
        for record in registry['versions'].values():
            name = record['name']
            row = rows.filter(has_text=name)
            expect(row).to_contain_text('1 个回测账户',timeout=30000)
            row.get_by_role('button',name='打开训练版本').click()
            expect(page.get_by_role('heading',name=name,exact=True)).to_be_visible()
            explanation = page.get_by_role('region', name='因子说明')
            expect(explanation.locator('header span')).to_have_text(name)
            expect(explanation.get_by_text('举个例子', exact=True)).to_be_visible()
            page.get_by_text('盘后选股',exact=True).click()
            expect(explanation.locator('code')).to_be_visible()
            expect(page.get_by_text('2026-11-27 收盘',exact=False)).to_be_visible()
            page.get_by_text('关联账户',exact=True).click()
            link = page.get_by_role('button',name='主板＋创业板 · 每日跌出前四卖出 · 佣金万一 · 初始 100 万元')
            link.click()
            expect(page.get_by_role('heading',name=name+' · 每日四股账户')).to_be_visible()
            expected = {'单位成交额价格冲击':'-94.01%', '离近期低点距离':'-99.93%'}
            expect(page.locator('[data-testid="stMetricValue"]').first).to_have_text(expected[name])
            print(name,expected[name],flush=True)
            page.get_by_role('button',name='自动因子挖掘 · 同期限对照',exact=True).click()
        expect(rows.filter(has_text='最佳单因子')).to_be_visible()
        expect(rows).to_have_count(5)
        print('版本数',rows.count(),flush=True)
        browser.close()


if __name__ == '__main__':
    main(check)
