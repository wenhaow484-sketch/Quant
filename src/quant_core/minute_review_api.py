"""Guarded entry points for pinned verification engines. Their source hashes belong to the old evidence."""

import json
from uuid import uuid4

from . import minute_post_repair as post
from .config import within_root
from .infra.artifacts import json_new, utc_now
from .infra.hashing import sha256
from .infra.locking import exclusive_file_lock

WAITING = ("waiting_for_close", "waiting_for_quota_or_window")


def _boolean(*values):
    if any(type(flag) is not bool for flag in values):
        raise ValueError("minute_review_boolean_required")


def crosscheck(settings, version, manifest_sha256, *, write=False, **options):
    _boolean(write)
    from .minute_crosscheck_run import run

    return run(settings, version, manifest_sha256, write=write, **options)


def intraday(settings, version, manifest_sha256, *, write=False, **options):
    _boolean(write)
    from .minute_intraday_run import run

    return run(settings, version, manifest_sha256, write=write, **options)


def _unconfirmed(root):
    attempts = root / "attempts"
    if attempts.exists() and (not attempts.is_dir() or any(attempts.iterdir())):
        return True
    for marker in (root / "intents").glob("*.json"):
        resolved = root / "not_sent" / marker.name
        if not resolved.is_file():
            return True
        result = json.loads(resolved.read_bytes())
        if result.get("intent") != sha256(marker) or result.get("phase") not in WAITING:
            return True
    return False


def repair(settings, *, write=False, local_only=False):
    """Only the exact Q-015 batch can be requested. Never repeat an ambiguous transfer."""
    _boolean(write, local_only)
    root = within_root(settings.reports, "minute_post_repair")
    if not write:
        preview = post.repair(settings, write=False, local_only=True)
        if preview["phase"] == "missing_receipt" and _unconfirmed(root):
            return preview | dict(phase="previous_attempt_unverified", planned_business_calls=0)
        return preview
    folder = post.job_folder(settings, post.START, post.END, 512)
    with (
        exclusive_file_lock(folder / "supervisor.lock"),
        exclusive_file_lock(settings.state / (post.KIND + ".lock")),
    ):
        # Re-read under both locks. A valid existing receipt is reusable even after a crash.
        preview = post._run(settings, folder, False, True)
        if preview["phase"] != "missing_receipt" or local_only:
            return post._run(settings, folder, True, True)
        if _unconfirmed(root):
            return preview | dict(phase="previous_attempt_unverified", planned_business_calls=0)
        marker = root / "intents" / (uuid4().hex + ".json")
        json_new(marker, dict(request_key=post.REQUEST_KEY, parent=post.PARENT_SHA, started_at=utc_now()))
        result = post._run(settings, folder, True, False)
        if result["phase"] in WAITING:
            # These two outcomes return before provider entry. Exceptions do not clear an intent.
            json_new(root / "not_sent" / marker.name, dict(intent=sha256(marker), phase=result["phase"]))
        return result
