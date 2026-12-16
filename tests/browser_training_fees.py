"""Real browser check of the fee editor in a disposable workbench workspace."""
import re
from urllib.parse import urlencode
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.lab_spec import defaults


def check(origin, store):
    study = store.new_study('费用设置界面验收')
    legacy = defaults() | dict(mode='train', sweep='commission', values=[.0001, .0003])
    legacy_key, _ = store.register(legacy, uuid4().hex, draft=True, study=study)
    study_url = origin+'/?'+urlencode(dict(page='研究实验', study=study))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        for width in (1440, 390):
            page = browser.new_page(viewport=dict(width=width, height=940))
            page.set_default_timeout(30000)
            page.goto(study_url)
            page.get_by_text('实验概览', exact=True).click()
            page.get_by_role('button', name='新增训练配置', exact=True).click()
            commission = page.get_by_role('spinbutton', name='佣金（万分之）', exact=True)
            modes = page.get_by_role('radiogroup', name='任务类型')

            def training_controls():
                expect(page.get_by_role('button', name='训练并回测', exact=True)).to_be_visible()
                expect(commission).to_have_count(0)
                for text in ('交易费用','分段费率与成交示例','印花税规则','最低佣金（元）'):
                    expect(page.get_by_text(text, exact=True)).to_have_count(0)
                expect(page.get_by_text(re.compile(r'佣金万分之.*最低'))).to_have_count(0)
                picker = page.get_by_role('combobox', name='对照参数')
                picker.click()
                picker.fill('训练标签')
                expect(page.get_by_role('option', name='训练标签', exact=True)).to_be_visible()
                for text in ('佣金（万分之）','印花税规则','单边滑点（基点）'):
                    picker.fill(text)
                    expect(page.get_by_role('option', name=text, exact=True)).to_have_count(0)
                picker.press('Escape')

            training_controls()
            modes.get_by_text('用已有预测跑回测', exact=True).click()
            page.get_by_text('交易费用与滑点',exact=True).click()
            expect(commission).to_have_value('1.0000')
            expect(page.get_by_role('spinbutton', name='最低佣金（元）',exact=True)).to_have_value('5.0000')
            commission.fill('2')
            commission.press('Enter')
            choose(page, '对照参数', '佣金（万分之）')
            values = page.get_by_role('textbox', name='对照取值（逗号分隔）')
            values.fill('1,2')
            values.press('Enter')
            expect(page.get_by_text('对照 佣金（万分之） · 2 组', exact=True)).to_be_visible()
            modes.get_by_text('训练模型并回测',exact=True).click()
            training_controls()
            page.reload()
            training_controls()
            modes.get_by_text('用已有预测跑回测', exact=True).click()
            expect(commission).to_have_value('2.0000')
            expect(values).to_have_value('1,2')
            assert not page.locator('[data-testid="stException"]').count()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
            print(f'{width}px training hides fees, replay default and round trip passed',flush=True)
            page.close()
        page = browser.new_page()
        page.goto(origin+'/?'+urlencode(dict(page='研究实验', experiment=legacy_key)))
        page.get_by_role('button', name='复制运行配置').click()
        expect(page.get_by_role('combobox', name='对照参数')).to_have_value('沿用已保存的账户对照')
        expect(page.get_by_text('已保存的账户对照 · 2 组',exact=True)).to_be_visible()
        expect(page.get_by_role('spinbutton', name='佣金（万分之）',exact=True)).to_have_count(0)
        assert store.get(legacy_key)['spec'] == legacy
        assert len(store.list(study)) == 1
        browser.close()
        print('Legacy training draft preserved. No training or backtest submitted.',flush=True)


if __name__=='__main__':
    main(check)
