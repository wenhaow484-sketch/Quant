"""Audit ordinary minute opening prices against trades and separate daily counts."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core.config import load_settings
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import write_object
from quant_core.minute_opening import census, confirm_counts, statistics
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fetch-counts", action="store_true", help="fetch missing daily trade-count references and save the audit")
    args = p.parse_args()
    settings = load_settings()
    reader = PublicationReader(settings)
    folder = settings.reports / KIND / "opening_review"
    audit = census(settings)
    print("CENSUS", json.dumps(statistics(audit), ensure_ascii=False), flush=True)
    if args.fetch_counts:
        with exclusive_file_lock(settings.state / "minute_opening_count.lock", timeout=10):
            confirm_counts(settings, audit, fetch=True)
            audit["statistics"] = statistics(audit)
            ref = write_object(settings, folder / "audits", audit)
        print("AUDIT", reader.file(ref), flush=True)
        print("VERIFIED", json.dumps(audit["statistics"],ensure_ascii=False), flush=True)
    else:
        confirm_counts(settings, audit, fetch=False)
        print("CACHED", json.dumps(statistics(audit), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
