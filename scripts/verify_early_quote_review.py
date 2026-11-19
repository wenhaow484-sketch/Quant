"""Read back the registered July conflict review and reconcile the selected Core."""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.month_quote_review import verify_registered_review


if __name__ == "__main__":
    print(json.dumps(verify_registered_review(load_settings()), ensure_ascii=False, indent=2))
