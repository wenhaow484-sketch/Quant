"""Opt-in Chrome test. Creates clearly named research drafts and real local backtest accounts."""
import argparse
from pathlib import Path
import re
import sys
from time import monotonic
from urllib.parse import urlsplit,parse_qs,urlencode
from uuid import uuid4

from playwright.sync_api import sync_playwright,expect,TimeoutError as BrowserTimeout

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src')]
from quant_core.config import load_settings
from quant_core.lab_store import LabStore
from ui.lab_results import LabArchive
from quant_core.workbench.reports import account
from ui.study_catalog import Catalog,dated_labels


def choose(page,label,value,*,container=None):
    widget = container if container is not None else page
    data_domains = {'最新收盘数据':'daily', '开盘集合竞价':'opening_auction', '1 分钟行情':'minute_bars',
                    '分钟行情':'minute_bars', '龙虎榜':'lhb', '财务与估值':'finance'}
    if label == "质量视图" and value == "历史行情因子":
        page.locator(".st-key-workbench_page").get_by_text("因子研究", exact=True).click()
        choose(page, "因子库视图", "行情公式")
        if not page.locator(".st-key-back_to_formula").is_visible():
            page.get_by_role("button", name="历史行情覆盖与早期验收").click()
        expect(page.get_by_role("heading", name="行情因子覆盖时间轴")).to_be_visible(timeout=35000)
        return
    if label == '质量视图' and value in data_domains:
        domain = data_domains[value]
        page.locator(".st-key-workbench_page").get_by_text("数据与运维", exact=True).click()
        back = page.get_by_role('button', name='← 返回研究数据总览', exact=True)
        if back.is_visible():
            back.click()
        detail = page.locator(f'.st-key-cov_detail_{domain}_all').get_by_role('button').first
        key = "cov_finance_overview" if domain == "finance" else f"open_{domain}"
        if not detail.is_visible() and page.locator(".st-key-cov_overview").is_visible():
            page.locator(".st-key-cov_overview button").click()
        if not detail.is_visible():
            page.locator('.st-key-' + key).get_by_role('button').first.click()
        if '收起' not in detail.inner_text():
            detail.click()
        return
    if label == "因子库视图":
        from ui.navigation import FACTOR_VIEWS, SHORT_TITLES
        value = next((SHORT_TITLES[k] for k, name in FACTOR_VIEWS.items() if name == value), value)
    if label in ('因子库视图','质量视图','查看因子证据','实验区视图'):
        group=widget.get_by_role('radiogroup',name=label,exact=True)
        group.get_by_text(value,exact=True).click()
        expect(group.get_by_role('radio',name=value,exact=True)).to_be_checked()
        return
    box=widget.get_by_role('combobox',name=label,exact=True)
    for _ in range(5):
        try:
            if box.input_value()==value:
                return
            if box.get_attribute('aria-expanded')!='true':
                box.click(timeout=3000)
            if not page.get_by_role('option',name=value,exact=True).is_visible():
                box.fill(value)
            page.get_by_role('option',name=value,exact=True).click(timeout=2000)
            expect(box).to_have_value(value,timeout=4000)
            return
        except (BrowserTimeout,AssertionError):
            box.press('Escape')
    raise AssertionError('缺少选项 '+value)


def inspect_ledger(page):
    expect(page.locator('canvas.curve')).to_be_visible()
    page.wait_for_url(lambda url:'result' in parse_qs(urlsplit(url).query),timeout=25000)
    selection=parse_qs(urlsplit(page.url).query)['result'][0]
    _,key,index=selection.split('/')
    settings=load_settings()
    item=LabStore(settings).result(key)['results'][int(index)]
    archive=LabArchive(settings,item)
    records,_,_,issues=account(archive,item['account']['model'],item['account']['phases'][0])
    assert not issues,issues
    i=next(i for i,r in enumerate(records) if r['holdings'] and r['orders'])
    curve=page.locator('canvas.curve')
    curve.focus()
    curve.press('Home')
    for _ in range(i):
        curve.press('ArrowRight')
    curve.press('Enter')
    expected=records[i]
    expect(curve).to_have_attribute('data-date',expected['date'])
    book=page.locator('.book')
    for amount in (expected['cash'],expected['holdings'][0]['value'],expected['orders'][0]['gross']):
        expect(book).to_contain_text(f'{amount:,.2f}')
    expect(book).to_contain_text(expected['holdings'][0]['code'])


def finished(page,seconds=900):
    until=monotonic()+seconds
    while not page.get_by_role('button',name='查看逐日账本',exact=True).is_visible():
        if page.get_by_role('button',name='重新提交',exact=True).is_visible() or monotonic()>until:
            raise AssertionError(page.locator('[data-testid=stMain]').inner_text()[-1600:])
        page.wait_for_timeout(3000)


def train_in_browser(page,port,template,name):
    query=urlencode({'page':'研究实验','experiment':template})
    page.goto(f'http://127.0.0.1:{port}/?'+query)
    page.get_by_role('button',name='复制运行配置').click()
    for label,value in [('运行名称',name+' · 训练'),('模型名称','动量与 BP · '+name)]:
        field=page.get_by_role('textbox',name=label,exact=True)
        field.fill(value)
        field.press('Enter')
    choose(page,'算法','Ridge')
    choose(page,'对照参数','单次运行')
    coverage=page.locator('[data-testid=stExpander]').filter(has=page.get_by_text('因子定义与区间覆盖',exact=True))
    if not coverage.locator('[data-testid=stDataFrame]').is_visible():
        page.get_by_text('因子定义与区间覆盖',exact=True).click()
    expect(coverage.locator('[data-testid=stDataFrame]')).to_be_visible(timeout=35000)
    page.get_by_role('button',name='训练并回测',exact=True).click()
    expect(page.get_by_role('heading',name=name+' · 训练',exact=True)).to_be_visible()
    page.reload()
    finished(page)
    key=parse_qs(urlsplit(page.url).query)['experiment'][0]
    store=LabStore(load_settings())
    result=store.result(key)['results'][0]
    assert result['prediction']['algorithm']=='Ridge' and result['prediction']['horizon']==5
    page.get_by_role('button',name='查看模型评价').click()
    page.get_by_role('button',name='改名',exact=True).click()
    dialog=page.get_by_role('dialog')
    dialog.get_by_role('textbox',name='训练版本名称').fill('网页重命名 · '+name)
    dialog.get_by_role('button',name='保存名称').click()
    expect(page.get_by_role('heading',name='网页重命名 · '+name,exact=True)).to_be_visible()
    page.get_by_text('逐日预测分数',exact=True).click()
    expect(page.get_by_role('combobox',name='信号日',exact=True)).to_be_visible()
    page.get_by_text('关联账户',exact=True).click()
    page.locator('[class*="st-key-model_account_"] button').first.click()
    inspect_ledger(page)
    return key


def run(port,directory,train_template=None,source_run=None):
    directory.mkdir(parents=True,exist_ok=True)
    name='网页验收 · '+uuid4().hex[:6]
    store=LabStore(load_settings())
    before={r['id'] for r in store.list()}
    origin=f'http://127.0.0.1:{port}'
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel='chrome',headless=True)
        ctx=browser.new_context(viewport={'width':1440,'height':980},reduced_motion='reduce')
        page=ctx.new_page()
        page.set_default_timeout(30000)
        page.goto(origin+'/?'+urlencode({'page':'研究实验'}))
        back=page.get_by_role('button',name='返回实验目录')
        back.or_(page.get_by_role('button',name='新建实验')).first.wait_for()
        if back.is_visible():
            back.click()
        page.get_by_role('button',name='新建实验').click()
        page.get_by_role('textbox',name='实验名称',exact=True).fill(name)
        page.get_by_role('button',name='创建并打开').click()
        expect(page.get_by_role('heading',name=name,exact=True)).to_be_visible()
        study=next(s['id'] for s in store.studies() if s['name']==name)
        original_model=None
        page.get_by_role('button',name='新增回测配置').click()
        if source_run:
            catalog=Catalog(store)
            old=catalog.accounts[f'local/{source_run}/0']
            original_model=old['model']
            owner=old['study']
            page.get_by_text('引用其他实验',exact=True).click()
            names=dated_labels((k,s['name'],s['created']) for k,s in catalog.studies.items() if any(
                m['owner']==k and m['source'] for m in catalog.models.values()))
            choose(page,'来源实验',names[owner])
            choose(page,'预测档案',catalog.model_entries(owner)[original_model])
        field=page.get_by_role('textbox',name='运行名称',exact=True)
        field.fill(name+' · 参数')
        field.press('Enter')
        choose(page,'对照参数','最多持仓数')
        values=page.get_by_role('textbox',name='对照取值（逗号分隔）')
        values.fill('4,8,12')
        values.press('Enter')
        cash=page.get_by_role('spinbutton',name='初始资金（元）',exact=True)
        cash.fill('250000')
        cash.press('Enter')
        for part,value in [('year','2025'),('month','02'),('day','28')]:
            segment=page.get_by_role('spinbutton',name=part+', 回测结束',exact=True)
            segment.click()
            segment.press_sequentially(value)
        day_button=page.get_by_role('grid').get_by_role('button',name=re.compile('2025年2月28日|February 28, 2025'))
        if day_button.is_visible():
            day_button.click()
        else:
            page.keyboard.press('Enter')
        expect(page.get_by_text('2025-01-02 至 2025-02-28',exact=False)).to_be_visible()
        page.get_by_text('交易费用与滑点',exact=True).click()
        page.get_by_text('分段费率与成交示例',exact=True).click()
        changes=page.get_by_role('spinbutton',name='费用变更次数')
        changes.fill('1')
        changes.press('Enter')
        minimum=page.get_by_role('spinbutton',name='第 1 段最低佣金（元）')
        minimum.fill('3')
        minimum.press('Enter')
        expect(page.get_by_text('2025-01-02 · 买入费用和滑点 13.00 元',exact=False)).to_be_visible()
        page.screenshot(path=str(directory/'desktop.png'))
        # No explicit submission, even after closing the entire browser context.
        ctx.close()
        ctx=browser.new_context(viewport={'width':390,'height':844})
        page=ctx.new_page()
        page.goto(origin)
        expect(page.get_by_role('textbox',name='运行名称',exact=True)).to_have_value(name+' · 参数')
        expect(page.get_by_role('spinbutton',name='初始资金（元）')).to_have_value('250000.00')
        expect(page.get_by_role('textbox',name='对照取值（逗号分隔）')).to_have_value('4,8,12')
        if not page.get_by_role('spinbutton',name='费用变更次数').is_visible():
            page.get_by_text('分段费率与成交示例',exact=True).click()
        expect(page.get_by_role('spinbutton',name='第 1 段最低佣金（元）')).to_have_value('3.0000')
        assert not store.list(study) and {r['id'] for r in store.list()}==before
        page.screenshot(path=str(directory/'mobile.png'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
        page.get_by_role('button',name='保存草稿',exact=True).click()
        expect(page.get_by_role('heading',name=name+' · 参数',exact=True)).to_be_visible()
        draft=store.list(study)[0]['id']
        assert store.get(draft)['state']=='draft'
        page.get_by_role('button',name='复制运行配置').click()
        field=page.get_by_role('textbox',name='运行名称',exact=True)
        expect(field).to_have_value(name+' · 参数 · 副本')
        field.fill(name+' · 对照')
        field.press('Enter')
        page.get_by_role('button',name='运行回测',exact=True).click()
        expect(page.get_by_role('heading',name=name+' · 对照',exact=True)).to_be_visible()
        key=parse_qs(urlsplit(page.url).query)['experiment'][0]
        ctx.close()
        ctx=browser.new_context(viewport={'width':1440,'height':980})
        page=ctx.new_page()
        page.goto(origin+'/?'+urlencode({'page':'研究实验','experiment':key}))
        finished(page)
        row=store.get(key)
        result=store.result(key)['results']
        assert row['parent']==draft and len(store.list(study))==2
        assert [r['spec']['positions'] for r in result]==[4,8,12]
        assert {r['spec']['stop'] for r in result}=={'2025-02-28'}
        assert all(r['spec']['segments'][0]['minimum']==3 and r['account']['contract']['initial_cash']==250000 for r in result)
        if original_model:
            assert {r['prediction']['id'] for r in result}=={original_model}
            assert Catalog(store).models[original_model]['owner']==owner
        page.screenshot(path=str(directory/'comparison.png'))
        page.get_by_role('button',name='查看逐日账本').click()
        inspect_ledger(page)
        if original_model:
            page.goto(origin+'/?'+urlencode({'page':'模型研究','result':f'local/{key}/1'}))
            expect(page.get_by_text('模型来源 · '+catalog.studies[owner]['name'],exact=True)).to_be_visible()
            page.get_by_text('关联账户',exact=True).click()
            label = Catalog(store).account_labels(study,original_model)[f'local/{key}/1']
            page.get_by_role('button',name=label,exact=True).click()
            expect(page.get_by_role('heading',name=label,level=1,exact=True)).to_be_visible()
            # Move just the draft and follow its original link again.
            link=origin+'/?'+urlencode({'page':'研究实验','experiment':draft})
            page.goto(link)
            page.get_by_text('运行编号与归属',exact=True).click()
            targets=dated_labels((s['id'],s['name'],s['created']) for s in store.studies() if s['id']!=study)
            choose(page,'移入实验',targets[owner])
            page.get_by_role('button',name='移动此运行').click()
            expect(page.get_by_role('heading',name=catalog.studies[owner]['name'],exact=True)).to_be_visible()
            page.goto(link)
            expect(page.get_by_role('heading',name=catalog.studies[owner]['name'],exact=True)).to_be_visible()
            assert [r['id'] for r in store.list(study)]==[key]
        if train_template:
            train_in_browser(page,port,train_template,name)
        ctx.close()
        browser.close()
    print('Verified study creation, autosave, draft, copy, prediction reuse, real accounts and historical links.',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,required=True)
    parser.add_argument('--screenshots',type=Path,required=True)
    parser.add_argument('--source-run',help='有完整预测并覆盖 2025 年 1、2 月的训练运行，用于跨实验引用')
    parser.add_argument('--train-template',help='已完成的短区间 5 日训练配置，额外验收网页重训')
    args=parser.parse_args()
    run(args.port,args.screenshots,args.train_template,args.source_run)
