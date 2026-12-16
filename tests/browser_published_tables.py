"""Exercise real, legacy data links and exported rows with a private workbench copy."""

from browser_record_names import main
import browser_lhb
import browser_opening_auction


def check(origin, store):
    before = [(row["id"], row["state"], row["published"]) for row in store.list()]
    browser_lhb.main(origin + "/")
    browser_opening_auction.main(origin + "/")
    assert before == [(row["id"], row["state"], row["published"]) for row in store.list()]


if __name__ == "__main__":
    main(check)
