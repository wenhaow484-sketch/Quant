"""Opt-in Chrome acceptance: rename existing records on a private SQLite copy, never launch a job."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import os
import re
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, ProxyHandler

from playwright.sync_api import expect, sync_playwright

from browser_research_lab import ROOT, LabStore, choose, load_settings
from quant_core.lab_store import digest
from quant_core.lake import sha256
from ui.study_catalog import CATEGORIES, Catalog


def edit(page, kind, new_name, *, host=None, cancel=False, invalid=False):
    label = '改名' if kind in ('训练版本', '回测账户') else kind + '改名'
    (host or page).get_by_role('button', name=label, exact=True).click()
    dialog = page.get_by_role('dialog')
    dialog.get_by_role('textbox', name=kind+'名称', exact=True).fill(new_name)
    if invalid:
        dialog.get_by_role('button', name='保存名称').click()
        expect(dialog.get_by_text('名称须为 1 至 100 字')).to_be_visible()
    dialog.get_by_role('button', name='取消' if cancel or invalid else '保存名称').click()
    expect(dialog).not_to_be_visible(timeout=30000)


def check_page(origin, store):
    # Start in another subview on the private copy. Back from an old link must show the directory.
    store.save_view('directory', {'mode': '股票趋势与多因子'})
    catalog = Catalog(store)
    groups = defaultdict(list)
    for link,a in catalog.accounts.items():
        if not a['item']['prediction'].get('frozen_cell'):
            groups[a['run'],a['model']].append(link)
    links = next((ls for ls in groups.values() if len(ls)>=3), None)
    if not links:
        raise ValueError('此验收需已有同次运行、同一训练版本的三组回测账户')
    first = catalog.accounts[links[0]]
    run, mid, study = first['run'], first['model'], first['study']
    row = catalog.runs[run]
    before = {r['id']:(r['state'],r['spec'],r['published']) for r in catalog.runs.values()}
    refs = {r['path']:r['sha256'] for k in links for r in catalog.accounts[k]['item']['account']['outputs'].values()}
    refs[row['published']['path']] = row['published']['sha256']
    def verify_hashes():
        assert all(sha256(store.settings.warehouse/path)==signature for path,signature in refs.items())
    verify_hashes()
    history = origin+'/?'+urlencode({'page':'研究实验','experiment':run})
    def url(title, link):
        return origin+'/?'+urlencode({'page':title,'result':link})
    def box(page, name):
        return page.get_by_role('combobox', name=name, exact=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width':1440,'height':980}, reduced_motion='reduce')
        errors=[]
        page.on('pageerror',lambda e: errors.append(str(e)))
        page.set_default_timeout(30000)
        page.goto(history)
        edit(page,'实验','验收实验')
        expect(page.get_by_role('heading',name='验收实验',exact=True)).to_be_visible()
        edit(page,'运行',' ',invalid=True)
        edit(page,'运行','取消不保存',cancel=True)
        assert store.get(run)['name']==row['name']
        edit(page,'运行','验收运行')
        assert store.get(run)['name']=='验收运行', '运行新名未写入隔离工作区'
        expect(page.get_by_role('heading',name='验收运行',exact=True)).to_be_visible()
        expect(page.get_by_text('选择运行记录',exact=True)).to_be_visible()
        page.get_by_text('实验概览',exact=True).click()
        model_row = page.locator('.st-key-model_row_'+digest(mid)[:12])
        model_row.get_by_role('button',name='个回测账户').click()
        edit(page,'训练版本','验收训练版本')
        expect(page.get_by_role('heading',name='验收训练版本',level=1)).to_be_visible()
        for i,link in enumerate(links[:3]):
            page.goto(url('历史回测',link))
            labels = Catalog(store).account_labels(study,mid)
            expect(page.locator('.report-header h1')).to_have_text(Catalog(store).accounts[link]['name'] or labels[link])
            metadata=page.get_by_text("账户评价、参数与费用",exact=True)
            if not metadata.evaluate("e=>e.closest('details').open"):
                metadata.click()
            expect(page.get_by_text('所属运行 · 验收运行',exact=True)).to_be_visible()
            edit(page,'回测账户',['集中账户','基准账户','对照账户'][i])
            expect(page.locator('.report-header h1')).to_have_text(Catalog(store).accounts[link]['name'])
            assert parse_qs(urlsplit(page.url).query)['result']==[link]
            if i==0:
                after = Catalog(store).account_labels(study,mid)
                assert all(after[k]==labels[k] for k in links[1:])
        page.reload()
        expect(page.locator('.report-header h1')).to_have_text('对照账户')
        page.goto(history)
        expect(page.get_by_role('heading',name='验收运行',exact=True)).to_be_visible()
        expect(box(page,'打开结果')).to_have_value(re.compile('集中账户|基准账户|对照账户'))
        page.get_by_role('button',name='返回实验目录').click()
        page.get_by_text(CATEGORIES[catalog.studies[study]['category']],exact=True).click()
        page.get_by_role('textbox',name='查找实验').fill('验收实验')
        page.get_by_role('textbox',name='查找实验').press('Enter')
        expect(page.get_by_role('button',name='验收实验',exact=True)).to_be_visible()
        # Reference the renamed model from another existing study; the editor still stores the old source ID.
        other = next((r for r in catalog.runs.values() if r['study_id']!=study),None)
        if other:
            page.goto(origin+'/?'+urlencode({'page':'研究实验','experiment':other['id']}))
            page.get_by_text('实验概览',exact=True).click()
            page.get_by_role('button',name='新增回测配置').click()
            page.get_by_text('引用其他实验',exact=True).click()
            box(page,'来源实验').click()
            page.get_by_role('option',name=re.compile('^验收实验 ·')).click()
            updated=Catalog(store)
            choose(page,'预测档案',updated.model_entries(study)[mid])
            editor=store.view('editor/'+other['study_id'])
            source=store.view('editor-inputs/'+other['study_id']+'/'+editor['nonce'])
            assert source['le_archive']==updated.models[mid]['source']
        page.close()
        page = browser.new_page()
        page.goto(url('历史回测',links[0]))
        expect(page.locator('.report-header h1')).to_have_text('集中账户')
        curve = page.locator('canvas.curve')
        ref = first['item']['account']['outputs']['nav']['sha256']
        expect(curve).to_have_attribute('data-account',re.compile('^'+ref+':'))
        local_frozen = next((k for k,a in catalog.accounts.items() if a['item']['prediction'].get('frozen_cell')=='M0'),None)
        if local_frozen:
            page.goto(url('历史回测',local_frozen))
            edit(page,'回测账户','复用 M0 的本地账户')
            expect(page.locator('.report-header h1')).to_have_text('复用 M0 的本地账户')
        page.goto(url('历史回测','frozen/price_volume_v1/M0'))
        expect(page.get_by_role('button',name='M0',exact=True)).to_be_visible()
        expect(page.get_by_role('button',name='改名',exact=True)).to_have_count(0)
        assert not errors,errors
        browser.close()
    assert before=={r['id']:(r['state'],r['spec'],r['published']) for r in store.list()}
    verify_hashes()
    print(f'Browser: four rename entries, three distinct accounts, cancel, reload, old links and frozen archive; '
          f'{len(before)} runs and {len(refs)} publication hashes unchanged.',flush=True)


def main(check=check_page, *, prepare=None, preferences='copy'):
    store = LabStore(load_settings())
    scratch = ROOT / '.tmp'
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=scratch, prefix='browser-') as tmp:
        sandbox = Path(tmp)
        local = sandbox/'.quant-workbench'
        local.mkdir()
        child_env = os.environ | {'PYTHONDONTWRITEBYTECODE':'1','QUANT_WORKBENCH_DIR':str(local)}
        if prepare:
            import json
            from unittest.mock import patch
            config = sandbox / 'fixture.toml'
            root = (sandbox / 'data').as_posix()
            config.write_text('[paths]\ndata_root=' + json.dumps(root), encoding='utf8')
            child_env.update(QUANT_CONFIG=str(config), QUANT_DATA_ROOT=root)
            with patch.dict(os.environ, child_env):
                store = LabStore(load_settings())
                prepare(store.settings)
        elif preferences=='corrupt':
            (local/'workspace.sqlite3').write_bytes(b'broken preference file')
        elif preferences=='empty':
            pass
        elif preferences!='copy':
            raise ValueError("unknown preference fixture")
        elif store.db.is_file():
            with closing(sqlite3.connect(store.db.as_uri()+'?mode=ro',uri=True)) as source, \
                    closing(sqlite3.connect(local/'workspace.sqlite3')) as copy:
                source.backup(copy)
        store.workspace,store.db = local,local/'workspace.sqlite3'
        wrapper = sandbox/'check_app.py'
        wrapper.write_text(f"""import sys
from pathlib import Path
sys.path[:0]=[{str(ROOT)!r},{str(ROOT/'src')!r}]
from quant_core import lab_store
assert lab_store.workbench_dir() == Path({str(local)!r})
def no_job(*args, **kwargs):
    raise AssertionError('Rename acceptance cannot submit a research job')
lab_store.LabStore.register=lab_store.LabStore.launch=lab_store.LabStore.publish=no_job
from ui.app import main
main()
""",encoding='utf8')
        with socket.socket() as s:
            s.bind(('127.0.0.1',0))
            port = s.getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        log = sandbox/'server.log'
        with log.open('w',encoding='utf8') as out:
            server = subprocess.Popen([sys.executable,'-B','-m','streamlit','run',str(wrapper),
                '--server.headless=true','--server.address=127.0.0.1',f'--server.port={port}',
                '--server.fileWatcherType=none','--browser.gatherUsageStats=false'],cwd=ROOT,
                stdout=out,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                env=child_env)
            try:
                limit = monotonic()+30
                local_http = build_opener(ProxyHandler({}))
                last = '等待本机服务'
                while True:
                    try:
                        with local_http.open(origin+'/_stcore/health',timeout=1) as response:
                            if response.read().strip()==b'ok': break
                    except (URLError,TimeoutError) as error:
                        last = str(error)
                    if monotonic()>limit or server.poll() is not None:
                        raise RuntimeError(f'隔离工作台未就绪：{last}\n'+log.read_text(encoding='utf8',errors='replace')[-1500:])
                    sleep(.2)
                check(origin,store)
            finally:
                if os.name=='nt' and server.poll() is None:
                    # Windows 虚拟环境启动器有时保留实际的 Streamlit 子进程及日志句柄。
                    subprocess.run(['taskkill','/PID',str(server.pid),'/T','/F'],check=False,
                                   capture_output=True,timeout=12,creationflags=subprocess.CREATE_NO_WINDOW)
                elif server.poll() is None:
                    server.terminate()
                server.wait(timeout=15)


if __name__=='__main__':
    main()
