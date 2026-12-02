"""Publish the ordinary minutes that pass the offline iFinD comparison, with explicit write intent."""

import argparse

from ifind_compare import review
from quant_core.config import load_settings
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import write_object
from quant_core.minute_opening_publish import publish
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--write", action="store_true")
    args = p.parse_args()
    settings = load_settings()
    checked = review(settings)
    if args.write:
        with exclusive_file_lock(settings.state / "minute_opening_review.lock", timeout=10):
            folder = settings.reports / KIND / "opening_review" / "ifind"
            source = write_object(settings, folder, checked)
            print("PUBLICATION", PublicationReader(settings).file(publish(settings, source)), flush=True)
