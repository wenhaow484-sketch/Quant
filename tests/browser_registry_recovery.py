"""Chrome acceptance with no SQLite file and with an unreadable preference file."""

from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from quant_core.workbench.studies import publication_list


def check(origin, store):
    entries = publication_list(store.settings)
    choices = [
        f"{e['id']}/{case['case']}"
        for e in entries
        if e["mode"] in ("train", "replay")
        for case in e["cases"]
    ]
    assert len(choices) > 1
    selections = ",".join([choices[0], choices[-1]])
    corrupt = store.db.is_file()
    if corrupt:
        assert store.db.read_bytes() == b"broken preference file"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1320, "height": 980})
        page.route(
            "**/*",
            lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort(),
        )
        page.set_default_timeout(30000)
        page.goto(origin + "/?" + urlencode(dict(page="实验与回测", view="published", runs=selections)))
        expect(page.locator(".research-evidence")).to_be_visible(timeout=30000)
        expect(page.get_by_text("正式发布记录", exact=True)).to_be_visible()
        if corrupt:
            expect(page.get_by_text("个人设置暂时不可用", exact=False)).to_be_visible()
            expect(page.get_by_role("button", name="新建实验")).to_be_disabled()
            assert store.db.read_bytes() == b"broken preference file"
        page.reload()
        expect(page.locator(".research-evidence")).to_be_visible(timeout=30000)
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        browser.close()
        print(
            "corrupt" if corrupt else "empty", len(entries), "records and two accounts available", flush=True
        )


if __name__ == "__main__":
    for fixture in ("empty", "corrupt"):
        main(check, preferences=fixture)
