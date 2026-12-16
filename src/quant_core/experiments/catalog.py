"""Only accepted, immutable receipts participate in the formal research catalog."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import re

from ..infra.artifacts import json_new
from ..infra.config import within_root
from ..infra.hashing import fingerprint, sha256
from ..infra.locking import exclusive_file_lock
from ..infra.publication import PublicationReader, update_pointer, write_object

KIND = "research_registry_v1"
FAMILIES = ("lab", "capacity", "trend")


def root(settings):
    return within_root(settings.warehouse, "reports/" + KIND)


def _marker(settings, family, key):
    if family not in FAMILIES or not re.fullmatch("[0-9a-f]{32}|[0-9a-f]{64}", key):
        raise ValueError("研究发布标识错误")
    return root(settings) / "accepted" / family / (key + ".json")


def accept(settings, family, key, ref):
    """The exclusive marker is the commit decision. Orphaned outputs never count as accepted."""
    marker = _marker(settings, family, key)
    reader = PublicationReader(settings)
    reader.file(ref)
    doc = dict(kind=KIND, family=family, id=key, publication=ref)
    try:
        json_new(marker, doc)
    except FileExistsError:
        if json.loads(marker.read_bytes()) != doc:
            raise ValueError("同一研究编号存在冲突的发布记录") from None
    return doc


def _accepted(path):
    value = json.loads(path.read_bytes())
    if value.get("kind") != KIND or value.get("family") != path.parent.name or value.get("id") != path.stem:
        raise ValueError("研究发布回执与路径不匹配")
    ref = value["publication"]
    if value["family"] != "lab" and ref["sha256"] != value["id"]:
        raise ValueError("研究版本和发布哈希不匹配")
    return value


def accepted(settings, family, key):
    return _accepted(_marker(settings, family, key))["publication"]


def _refs(value, path=()):
    if isinstance(value, dict):
        if "path" in value and "sha256" in value:
            yield value
        for name, child in value.items():
            if path == ("clock",) and name == "unavailable_legacy_sources":
                # A legacy calendar receipt can be declared absent only in the clock metadata.
                # These are descriptions of missing inputs, never authorizations to use them.
                if not isinstance(child, list) or any(
                    set(item) != {"path", "sha256", "manifest", "manifest_sha256", "months"}
                    or not item["months"]
                    for item in child
                ):
                    raise ValueError("缺档日历必须逐条声明路径、摘要和覆盖月份")
                continue
            yield from _refs(child, (*path, name))
    elif isinstance(value, list):
        for child in value:
            yield from _refs(child, (*path, "[]"))


def verify_files(reader, doc):
    for ref in _refs(doc):
        reader.file(ref, data_root=ref.get("root") == "data_root")


def verify_capacity_source(reader, doc):
    if not doc.get("registry_version") and not doc.get("source_archive"):
        return
    sources = reader.json(doc["source_archive"])
    hashes = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in sources.items()}
    if not hashes or hashes != doc["implementation"]:
        raise ValueError("容量研究实现快照与发布哈希不一致")


def verify_source(settings, doc):
    impl = doc.get("implementation", {})
    digest = impl.get("source_bundle_sha256")
    if not impl.get("snapshot"):
        return "hash_only"
    files = impl["files_sha256"]
    if not files or fingerprint(files) != digest:
        raise ValueError("研究实现指纹和文件列表不一致")
    if impl.get("format") == 2:
        from .worker import checked_bundle

        checked_bundle(settings, impl)
        return "pinned_worker"
    folder = within_root(settings.warehouse, "models/research_lab_v1/" + doc["id"])
    base = within_root(folder, impl["snapshot"])
    if any(sha256(within_root(base, name)) != h for name, h in files.items()):
        raise ValueError("原始研究快照校验失败")
    return "source_snapshot"


def load_lab(settings, key, *, deep=False):
    ref = accepted(settings, "lab", key)
    reader = PublicationReader(settings)
    obj = reader.json(ref)
    if obj["id"] != key or ref["path"] != f"models/research_lab_v1/{key}/experiment.json":
        raise ValueError("实验发布与正式登记不一致")
    if deep:
        verify_files(reader, obj)
        verify_source(settings, obj)
    return obj


def _lab_items(doc):
    cases = []
    for number, case in enumerate(doc.get("results", [])):
        pred = case.get("prediction") or {}
        acc = case.get("account") or {}
        spec = case.get("spec", doc["spec"])
        hypothesis = {k: v for k, v in spec.items() if k not in {"name", "model_name"}}
        for field in ("release", "month", "horizons", "feature_transform", "method"):
            if field in case:
                hypothesis[field] = case[field]
        cases.append(
            dict(
                case=number,
                hypothesis=fingerprint(hypothesis),
                factors=spec.get("factors", []),
                algorithm=pred.get("algorithm", spec.get("algorithm")),
                model=pred.get("id"),
                horizon=pred.get("horizon", spec.get("horizon")),
                prediction=pred.get("parts", {}),
                account=acc.get("outputs", {}),
                benchmark=acc.get("benchmark"),
                evidence=case.get("outputs", {}),
                sample=case.get("month", case.get("release")),
                models=pred.get("versions", []),
                evaluation=pred.get("evaluation"),
                window=[acc.get("start"), acc.get("end")],
                phases=acc.get("phases", []),
                contract=acc.get("contract"),
                parent=spec.get("source"),
            )
        )
    return cases


def describe(reader, marker, *, deep=False):
    ref = marker["publication"]
    family = marker["family"]
    doc = reader.json(ref)
    if deep:
        verify_files(reader, doc)
    if family == "lab":
        if (
            marker["id"] != doc["id"]
            or ref["path"] != "models/research_lab_v1/" + doc["id"] + "/experiment.json"
        ):
            raise ValueError("实验编号与登记不一致")
        code = doc.get("implementation", {})
        level = (
            "pinned_worker"
            if code.get("format") == 2
            else "source_snapshot"
            if code.get("snapshot")
            else "hash_only"
        )
        if deep:
            level = verify_source(reader.settings, doc)
        details = dict(
            mode=doc["spec"]["mode"],
            created=doc.get("created"),
            cases=_lab_items(doc),
            inputs=fingerprint(doc["sources"]),
            implementation=code.get("source_bundle_sha256"),
            study=doc.get("study"),
            parent=doc.get("parent"),
            replay_of=doc.get("replay_of"),
            parameters=fingerprint(doc["spec"]),
            level=level,
            unavailable_sources=len(doc.get("clock", {}).get("unavailable_legacy_sources", [])),
        )
    elif family == "capacity":
        from ..capacity_inputs import KIND as capacity_kind

        if doc.get("kind") != capacity_kind:
            raise ValueError("容量发布类型不匹配")
        if deep:
            from ..capacity_inputs import validate_frozen_inputs

            verify_capacity_source(reader, doc)
            inputs = reader.json(doc["inputs"])
            validate_frozen_inputs(inputs)
            verify_files(reader, inputs)
        details = dict(
            mode="capacity",
            created=doc.get("generated_at"),
            level="study_sources",
            inputs=doc["inputs"]["sha256"],
            implementation=fingerprint(doc["implementation"]),
            parameters=fingerprint(doc["configurations"]),
            window=doc["window"],
            cases=[
                dict(
                    case=i,
                    account=p.get("name"),
                    capacity=p.get("capacity_realism"),
                    initial_cash=p.get("initial_cash"),
                )
                for i, p in enumerate(doc["portfolios"])
            ],
        )
    else:
        if doc.get("kind") != "trend_publication_v1":
            raise ValueError("趋势发布类型不匹配")
        data = doc["snapshot"]
        details = dict(
            mode=doc["series"],
            level="verified_outputs",
            inputs=data["outcome_sha"],
            implementation=doc["code_sha256"],
            parameters=data["version"],
            cases=[
                dict(case=i, account=row["rule"], initial_cash=row["capital"])
                for i, row in enumerate(data["rows"])
            ],
        )
    return marker | details | {"research_ready": False}


def _markers(settings):
    """Enumerate only receipts, excluding temporary files and every orphan output."""
    result = []
    for family in FAMILIES:
        folder = root(settings) / "accepted" / family
        for path in sorted(folder.glob("*.json")):
            if path.name.startswith("."):
                continue
            if path != _marker(settings, family, path.stem):
                raise ValueError("研究发布路径不匹配")
            result.append(_accepted(path))
    return result


def records(settings, *, deep=False):
    """Reconstruct entirely from the warehouse without accessing personal state."""
    reader = PublicationReader(settings)
    return [describe(reader, marker, deep=deep) for marker in _markers(settings)]


def overview(settings):
    """Use the derived index only if its receipt set agrees with the current durable markers."""
    reader = PublicationReader(settings)
    markers = _markers(settings)
    try:
        ref = json.loads((root(settings) / "current.json").read_bytes())
        index = reader.json(ref)
        entries = index["entries"]
        if (
            index["kind"] == KIND
            and len(entries) == len(markers)
            and all(
                all(item.get(k) == v for k, v in marker.items())
                for item, marker in zip(entries, markers, strict=True)
            )
        ):
            for marker in markers:
                reader.file(marker["publication"])
            return entries
    except (KeyError, ValueError, OSError, TypeError, AttributeError):
        pass
    return [describe(reader, marker) for marker in markers]


def audit(settings, *, publish=False):
    items = records(settings, deep=True)
    body = dict(
        kind=KIND,
        entries=items,
        by_family=dict(Counter(i["family"] for i in items)),
        levels=dict(Counter(i["level"] for i in items)),
    )
    result = {k: v for k, v in body.items() if k != "entries"} | dict(
        count=len(items), sha256=fingerprint(items)
    )
    if publish:
        base = root(settings)
        with exclusive_file_lock(base / "index.lock", timeout=30):
            if items != records(settings):
                raise ValueError("研究发布在建索引期间变化")
            ref = write_object(settings, base / "indices", body)
            update_pointer(base / "current.json", ref)
            result["index"] = ref
    return result


def import_completed(settings):
    """Explicit one-time bridge from terminal SQLite rows. Never infer lab success from a file."""
    from ..lab_store import LabStore

    store = LabStore(settings)
    rows = store.list()
    reader = PublicationReader(settings)
    counts = Counter(row["state"] for row in rows)
    checked = []
    for row in rows:
        if row["state"] != "complete":
            continue
        doc = store.result(row["id"])
        verify_files(reader, doc)
        verify_source(settings, doc)
        checked.append((row["id"], row["published"]))
    for key, ref in checked:
        accept(settings, "lab", key, ref)
    return dict(counts)


def import_capacity(settings):
    """Validate content-addressed legacy reports, distinguishing the current pointer from retained history."""
    from ..capacity_inputs import KIND as capacity_kind

    base = settings.reports / capacity_kind
    if not (base / "current.json").is_file():
        return {"count": 0}
    current = json.loads((base / "current.json").read_bytes())
    reader = PublicationReader(settings)
    reader.json(current)
    verified = []
    for path in sorted((base / "releases").glob("*.json")):
        if not re.fullmatch("[0-9a-f]{64}", path.stem):
            continue
        ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=path.stem)
        report = reader.json(ref)
        # New writers must have committed explicitly, even if an output was fully written.
        if report.get("registry_version") and not _marker(settings, "capacity", path.stem).is_file():
            continue
        describe(reader, dict(family="capacity", id=path.stem, publication=ref), deep=True)
        verified.append(ref)
    if current not in verified:
        raise ValueError("当前容量研究不在已验收清单中")
    for ref in verified:
        accept(settings, "capacity", ref["sha256"], ref)
    return dict(count=len(verified), current=current["sha256"])
