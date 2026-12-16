"""Archive trend results with their receipts so the UI workspace can be rebuilt."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..infra.artifacts import file_reference
from ..infra.config import PROJECT_ROOT, within_root
from ..infra.hashing import fingerprint, sha256
from ..infra.locking import exclusive_file_lock
from ..infra.publication import PublicationReader, update_pointer, write_object
from ..stock_trend_snapshot import trend_snapshot_digest
from .catalog import accept, accepted, root

SERIES = ("stock_trends", "stock_iterations", "stock_moving_averages")


def _copy(settings, path, expected):
    if not re.fullmatch("[a-f0-9]{64}", expected) or sha256(path) != expected:
        raise ValueError("趋势研究输出与登记哈希不匹配")
    dest = root(settings) / "evidence" / (expected + "".join(path.suffixes))
    dest.parent.mkdir(exist_ok=True, parents=True)
    if not dest.exists():
        with NamedTemporaryFile(dir=dest.parent, delete=False) as f:
            partial = Path(f.name)
        try:
            shutil.copyfile(path, partial)
            if sha256(partial) != expected:
                raise ValueError("趋势证据在复制期间变化")
            if os.name == "nt":
                os.rename(partial, dest)
            else:
                os.link(partial, dest)
        finally:
            partial.unlink(missing_ok=True)
    ref = file_reference(settings, dest)
    if ref["sha256"] != expected:
        raise ValueError("已归档趋势结果发生变化")
    return ref


def publish_trend(settings, series, data, folders):
    if series not in SERIES or data.get("format") != 1:
        raise ValueError("未知趋势研究格式")
    versions = data["version"].split(" / ")
    if len(versions) != len(folders) or not versions:
        raise ValueError("趋势研究来源数不符")
    verified = []
    code = []
    results = []
    for version, folder in zip(versions, folders, strict=True):
        if not re.fullmatch("[a-f0-9]{16}", version):
            raise ValueError("趋势研究版本有误")
        folder = Path(folder).resolve()
        receipt = folder / "receipt.json"
        outcome = folder / "outcome.json"
        rec = json.loads(receipt.read_bytes())
        result = json.loads(outcome.read_bytes())
        if version != rec["version"] or version != result["version"]:
            raise ValueError("趋势研究版本与账户不匹配")
        code.append(rec["inputs"]["code"])
        evidence = {"receipt.json": sha256(receipt), "outcome.json": sha256(outcome)}
        results.append(evidence["outcome.json"])
        audit_file = folder / "audit_receipt.json"
        if series != "stock_trends":
            audit = json.loads(audit_file.read_bytes())
            if audit["version"] != version or audit["receipt_sha256"] != evidence["receipt.json"]:
                raise ValueError("趋势核对凭证不匹配")
            evidence["audit_receipt.json"] = sha256(audit_file)
            evidence.update(audit["results"])
        if extra := data.get("extra_day"):
            evidence["check_" + extra["date"] + ".json"] = extra["sha"]
        evidence.update(rec["outputs"])
        for name, digest in evidence.items():
            if Path(name).name != name or sha256(within_root(folder, name)) != digest:
                raise ValueError("趋势账户证据核验失败")
        verified.append((folder, evidence))
    expected = trend_snapshot_digest({"sources": results}) if series == "stock_trends" else results[0]
    if expected != data["outcome_sha"]:
        raise ValueError("界面摘要和源结果不同")
    base = root(settings) / "trend"
    with exclusive_file_lock(base / (series + ".lock"), timeout=30):
        archives = [
            {k: _copy(settings, folder / k, h) for k, h in evidence.items()} for folder, evidence in verified
        ]
        record = dict(
            kind="trend_publication_v1",
            series=series,
            snapshot=data,
            code_sha256=fingerprint(code),
            evidence=archives,
            research_ready=False,
        )
        ref = write_object(settings, base / "releases", record)
        accept(settings, "trend", ref["sha256"], ref)
        update_pointer(base / (series + ".json"), ref)
    return ref


def current(settings, series):
    if series not in SERIES:
        raise ValueError("未知趋势版本")
    pointer = root(settings) / "trend" / (series + ".json")
    if not pointer.exists():
        return None
    ref = json.loads(pointer.read_bytes())
    if ref != accepted(settings, "trend", ref["sha256"]):
        raise ValueError("未核准的趋势研究来源")
    doc = PublicationReader(settings).json(ref)
    if doc.get("kind") != "trend_publication_v1" or doc.get("series") != series:
        raise ValueError("趋势来源标识不符")
    return doc["snapshot"]


def import_existing(settings):
    from .. import stock_trend_snapshot as trend

    result = {}
    for file in (
        trend.trend_snapshot_path(),
        trend.iteration_snapshot_path(),
        trend.moving_average_snapshot_path(),
    ):
        snapshot = trend._read(file)
        if snapshot:
            base = PROJECT_ROOT / "outputs" / "trend_and_factors"
            folders = [within_root(base, v) for v in snapshot["version"].split(" / ")]
            result[file.stem] = publish_trend(settings, file.stem, snapshot, folders)
    return result
