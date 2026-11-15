"""Opt-in Chrome test. Creates clearly named research drafts and real local backtest accounts."""
import argparse
from pathlib import Path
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
from ui.report_sources import account


def choose(page,label,value):
    box=page.get_by_role('combobox',name=label,exact=True)
    for _ in range(5):
        try:
            if box.input_value()==value:
                return
            if box.get_attribute('aria-expanded')!='true':
                box.click(timeout=3000)
            page.get_by_role('option',name=value,exact=True).click(timeout=2000)
            expect(box).to_have_value(value,timeout=4000)
            return
        except (BrowserTimeout,AssertionError):
            box.press('Escape')
    raise AssertionError('缺少选项 '+value)


def inspect_ledger(page):
    expect(page.get_by_role('heading',name='历史回测',exact=True)).to_be_visible()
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
    page.get_by_role('button',name='复制实验').click()
    for label,value in [('实验名称',name+' · 训练'),('模型名称','动量与 BP · '+name)]:
        field=page.get_by_role('textbox',name=label,exact=True)
        field.fill(value)
        field.press('Enter')
    choose(page,'算法','Ridge')
    choose(page,'对照参数','单次实验')
    page.get_by_text('因子定义与区间覆盖',exact=True).click()
    expect(page.locator('.st-key-le_coverage_preview [data-testid=stDataFrame]')).to_be_visible(timeout=35000)
    page.get_by_role('button',name='训练并回测',exact=True).click()
    expect(page.get_by_role('heading',name=name+' · 训练',exact=True)).to_be_visible()
    page.reload()
    finished(page)
    key=parse_qs(urlsplit(page.url).query)['experiment'][0]
    store=LabStore(load_settings())
    result=store.result(key)['results'][0]
    assert result['prediction']['algorithm']=='Ridge' and result['prediction']['horizon']==5
    page.get_by_text('模型命名',exact=True).click()
    alias=page.get_by_role('textbox',name='模型显示名称')
    alias.fill('网页重命名 · '+name)
    alias.press('Enter')
    page.get_by_role('button',name='更新模型名称').click()
    expect(page.get_by_role('textbox',name='模型显示名称')).to_have_value('网页重命名 · '+name)
    page.get_by_role('button',name='查看模型评价').click()
    expect(page.get_by_text('网页重命名 · '+name+' · Ridge',exact=False).last).to_be_visible()
    page.get_by_text('逐日预测分数',exact=True).click()
    expect(page.get_by_role('combobox',name='信号日',exact=True)).to_be_visible()
    page.get_by_role('button',name='查看此模型的回测').click()
    inspect_ledger(page)
    return key


def reuse_after_closing(browser,port,template):
    store=LabStore(load_settings())
    item=store.result(template)['results'][0]
    model=item['prediction']
    title='网页预测复用 · '+uuid4().hex[:6]
    ctx=browser.new_context(viewport={'width':1440,'height':1000})
    page=ctx.new_page()
    query=urlencode({'page':'研究实验','experiment':template})
    page.goto(f'http://127.0.0.1:{port}/?'+query)
    page.get_by_role('button',name='复制实验').click()
    page.get_by_text('用已有预测跑回测',exact=True).click()
    choose(page,'预测档案',store.model_name(model['id'],model['name'])+' · '+template[:7])
    for field,value in ((page.get_by_role('textbox',name='实验名称',exact=True),title),
                        (page.get_by_role('spinbutton',name='初始资金（元）',exact=True),'250000')):
        field.fill(value)
        field.press('Enter')
    page.get_by_role('button',name='运行回测',exact=True).click()
    expect(page.get_by_role('heading',name=title,exact=True)).to_be_visible()
    link=page.url
    key=parse_qs(urlsplit(link).query)['experiment'][0]
    ctx.close()
    reopened=browser.new_context(viewport={'width':390,'height':844})
    page=reopened.new_page()
    page.goto(link)
    expect(page.get_by_role('heading',name=title,exact=True)).to_be_visible()
    finished(page)
    out=store.result(key)['results'][0]
    assert out['prediction']['id']==model['id'] and out['account']['contract']['initial_cash']==250000
    page.get_by_role('button',name='查看逐日账本').click()
    inspect_ledger(page)
    reopened.close()
    return key


def run(port,directory,train_template=None):
    directory.mkdir(parents=True,exist_ok=True)
    name='网页验收 · '+uuid4().hex[:6]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel='chrome',headless=True)
        for mobile in (False,True):
            ctx=browser.new_context(viewport={'width':390 if mobile else 1440,'height':844 if mobile else 1000},
                                    device_scale_factor=1,reduced_motion='reduce')
            ctx.route('**/*',lambda r:r.continue_() if urlsplit(r.request.url).hostname=='127.0.0.1' else r.abort())
            page=ctx.new_page()
            page.set_default_timeout(25000)
            page.goto(f'http://127.0.0.1:{port}')
            page.get_by_role('radiogroup').get_by_text('研究实验',exact=True).click()
            expect(page.get_by_role('heading',name='研究实验',exact=True)).to_be_visible()
            expect(page.get_by_role('button',name='运行回测',exact=True)).to_be_visible()
            expect(page.get_by_role('spinbutton',name='初始资金（元）',exact=True)).to_have_value('1000000.00')
            page.screenshot(path=str(directory/('mobile.png' if mobile else 'desktop.png')),full_page=True)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
            if mobile:
                page.get_by_text('实验记录',exact=True).first.click()
                box=page.get_by_role('combobox',name='实验记录',exact=True)
                box.click()
                page.get_by_role('option').filter(has_text=name+' · 已核对').click()
                expect(page.get_by_role('button',name='查看逐日账本',exact=True)).to_be_visible()
                page.get_by_role('button',name='查看逐日账本').click()
                expect(page.get_by_text('期初资金',exact=False).first).to_be_visible()
                inspect_ledger(page)
                ctx.close()
                continue
            field=page.get_by_role('textbox',name='实验名称',exact=True)
            field.fill(name)
            field.press('Enter')
            choose(page,'对照参数','最多持仓数')
            expect(page.get_by_role('textbox',name='对照取值（逗号分隔）')).to_have_value('4,10,20')
            page.get_by_role('button',name='保存草稿').click()
            expect(page.get_by_role('heading',name=name,exact=True)).to_be_visible()
            page.get_by_role('button',name='复制实验').click()
            expect(field).to_have_value(name+' · 副本')
            field.fill(name+' · 回测')
            field.press('Enter')
            page.get_by_role('button',name='运行回测',exact=True).click()
            expect(page.get_by_role('heading',name=name+' · 回测',exact=True)).to_be_visible()
            page.reload()
            expect(page.get_by_role('heading',name=name+' · 回测',exact=True)).to_be_visible()
            finished(page)
            page.get_by_text('重命名',exact=True).click()
            rename=page.get_by_role('textbox',name='实验显示名称')
            rename.fill(name+' · 已核对')
            rename.press('Enter')
            page.get_by_role('button',name='更新实验名称').click()
            expect(page.get_by_role('heading',name=name+' · 已核对',exact=True)).to_be_visible()
            page.screenshot(path=str(directory/'comparison.png'),full_page=True)
            page.get_by_role('button',name='查看逐日账本').click()
            expect(page.get_by_text('期初资金',exact=False).first).to_be_visible()
            page.reload()
            expect(page.get_by_text('期初资金',exact=False).first).to_be_visible()
            expect(page.get_by_role('heading',name='历史回测',exact=True)).to_be_visible()
            inspect_ledger(page)
            if train_template:
                model_run=train_in_browser(page,port,train_template,name)
                reuse_after_closing(browser,port,model_run)
            ctx.close()
        browser.close()
    print('desktop + mobile: '+name,flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,required=True)
    parser.add_argument('--screenshots',type=Path,required=True)
    parser.add_argument('--train-template',help='已完成的 5 日训练配置编号，额外验证网页重训和模型深链接')
    args=parser.parse_args()
    run(args.port,args.screenshots,args.train_template)
