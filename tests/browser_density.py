"""Opt-in local Chrome audit. Count rendered text and controls on a disposable workspace copy."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

from browser_record_names import main
from quant_core.workbench.studies import publication_list
from ui.study_catalog import Catalog

VIEWS = {
    "today": ("今日决策", {}),
    "factors": ("因子研究", {"view": "admission"}),
    "experiments": ("实验与回测", {"view": "directory"}),
    "operations": ("数据与运维", {"view": "overview"}),
    "detail": ("今日决策", {"strategy": "low_amount_closing_v1", "panel": "今日前十"}),
    "formulas": ("因子研究", {"view": "formulas"}),
    "finance": ("因子研究", {"view": "financial"}),
    "published": ("实验与回测", {"view": "published"}),
    "capacity": ("实验与回测", {"view": "capacity"}),
    "trends": ("实验与回测", {"view": "trends"}),
}

# The same traversal handles native Streamlit, st.html and the shadow DOM of JS components.
# Canvas plots are omitted. Record the number of grids separately to flag layout changes.
MEASURE = r"""() => {
 const container=document.querySelector('[data-testid="stMainBlockContainer"]');
 if(!container) return null;
 const stats={characters:0, first:0, textRuns:0, controls:0, cells:0, grids:0, words:[], height:container.scrollHeight, overflow:Math.max(0,container.scrollWidth-container.clientWidth)};
 function add(txt,rect){
    let value=txt.replace(/\s+/g,'');
    if(!value||rect.width<=0||rect.height<=0||rect.left+rect.width<0) return;
    if (/^(keyboard_arrow_(down|right|up|left)|keyboard_double_arrow_right|expand_more|open_in_new|more_horiz|chevron_(right|left)|:material\/[^:]+:)$/.test(value))return;
    stats.characters+=value.length; stats.textRuns++; stats.words.push(value);
    if(rect.top>=0&&rect.top < innerHeight&&rect.left<innerWidth)stats.first+=value.length;
 }
 function scan(node){
   if(node.nodeType===3){
    if(!node.textContent.trim())return;
    const range=document.createRange();range.selectNodeContents(node);add(node.textContent,range.getBoundingClientRect());return;
   }
   if(node.nodeType!==1&&node.nodeType!==11)return;
   if(node.nodeType===1){
    if(node.matches('style,script,noscript,svg defs,canvas *,[hidden],[data-testid="stToolbar"],[data-testid="stIconMaterial"]'))return;
    const css=getComputedStyle(node);
    if(css.display==='none'||css.visibility==='hidden'||parseFloat(css.opacity)===0)return;
    if(node.matches('input,textarea')&&!node.matches('[type=radio],[type=checkbox],[type=hidden]'))add(node.value||node.placeholder||'',node.getBoundingClientRect());
    if(node.matches('td,th,[role=cell],[role=gridcell]'))stats.cells++;
    if(node.matches('[data-testid=stDataFrame],canvas'))stats.grids++;
    if(node.matches('button,[role=button],input,textarea,select,summary')&&node.getBoundingClientRect().width>0)stats.controls++;
    if(node.tagName==='DETAILS'&&!node.open){if(node.querySelector('summary'))scan(node.querySelector('summary'));return;}
    if(node.shadowRoot)scan(node.shadowRoot);
   }
   for(let child of node.childNodes)scan(child);
 }
 scan(container);
 return stats;
}"""


def routes(store):
    result = dict(VIEWS)
    month = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m")
    result["calendar"] = (
        "数据与运维",
        dict(view="overview", coverage_domain="daily", mode="day", coverage_month=month),
    )
    result["factor_detail"] = ("因子研究", dict(view="admission", factor="mine_traded_money"))
    catalog = Catalog(store)
    first = next(
        (
            (s, keys[0])
            for s, models in catalog.by_study.items()
            for m, keys in models.items()
            if keys
            and catalog.models[m]["owner"] == s
            and catalog.models[m]["prediction"].get("algorithm") == "XGBoost"
        ),
        None,
    )
    if first:
        study, link = first
        for key, tab in (("study", "overview"), ("editor", "edit")):
            result[key] = ("实验与回测", dict(study=study, tab=tab))
        for key in ("model", "account"):
            result[key] = ("实验与回测", dict(view=key, result=link))
    links = [
        f"{entry['id']}/{case['case']}"
        for entry in publication_list(store.settings)
        if entry["mode"] in ("train", "replay")
        for case in entry["cases"]
    ]
    if len(links) >= 2:
        result["comparison"] = ("实验与回测", dict(view="published", runs=",".join(links[:2])))
    return result


def snapshot(page, origin, workspace, params):
    start = monotonic()
    page.goto(origin + "/?" + urlencode(dict(page=workspace, **params)))
    page.get_by_role("radiogroup", name="工作台导航").wait_for(state="visible")
    page.wait_for_function(
        """()=>document.querySelector('[data-testid="stApp"]')?.getAttribute('data-test-script-state')==='notRunning'"""
    )
    page.wait_for_timeout(520)
    stats = page.evaluate(MEASURE)
    assert stats and stats["characters"] > 24, workspace
    assert page.locator("[data-testid=stException]").count() == 0, workspace
    assert "此页档案待核" not in page.locator("body").inner_text(), workspace
    stats["elapsed"] = round(monotonic() - start, 2)
    return stats


def measure(origin, store, output, baseline):
    def runs():
        return [(row["id"], row["state"], row["published"]) for row in store.list()]

    before = runs()
    report = {}
    views = routes(store)
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        for width, height in [(1440, 940), (390, 844)]:
            page = browser.new_page(viewport=dict(width=width, height=height), reduced_motion="reduce")
            page.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(origin + "/")
                else route.abort(),
            )
            page.set_default_timeout(45000)
            for k, (workspace, params) in views.items():
                key = k + ("_mobile" if width == 390 else "")
                stats = snapshot(page, origin, workspace, params)
                words = stats.pop("words")
                if output:
                    page.screenshot(path=output / (key + ".png"))
                    (output / (key + ".txt")).write_text("\n".join(words), encoding="utf8")
                report[key] = stats
                print(key, stats, flush=True)
            page.close()
        browser.close()
    assert before == runs()
    if output:
        (output / "measure.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8"
        )
    if baseline:
        old = json.loads(baseline.read_text(encoding="utf8"))
        assert old.keys() == report.keys(), "Different route sets in the two captures"
        missed = [key for key, stats in report.items() if stats["characters"] * 2 > old[key]["characters"]]
        assert not missed, f"Less than 50% reduction on {missed}"
    clipped = [k for k, v in report.items() if v["overflow"] > 1]
    assert not clipped, f"Page exceeds viewport: {clipped}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Compare each view against an earlier measure.json.")
    parser.add_argument(
        "--write", action="store_true", help="Save local screenshots and text under .tmp/browser-density."
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1] / ".tmp" / "browser-density" if args.write else None
    main(lambda origin, store: measure(origin, store, root, args.baseline))
