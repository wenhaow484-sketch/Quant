"""Result equality for a pinned lab replay. Exclude only newly allocated identifiers and times."""

from __future__ import annotations

import pandas as pd

from ..infra.parquet import read_pinned_parquet
from ..infra.publication import PublicationReader


def _cases(doc):
    # Preserve sharing: two cases that shared a trained model must still share it.
    names: dict[str, int] = {}
    result = []
    for case in doc["results"]:
        if doc["spec"]["mode"] == "train" and case.get("prediction"):
            prediction = dict(case["prediction"])
            token = prediction.pop("id")
            prediction["id"] = names.setdefault(token, len(names))
            for key in ("registered_at", "trained_at"):
                prediction[key] = prediction.get(key) is not None
            case = case | {"prediction": prediction}
        result.append(case)
    return result


def compare(settings, original, candidate):
    for field in (
        "spec",
        "sources",
        "clock",
        "prediction_sources",
        "implementation",
        "environment",
        "python",
    ):
        if original.get(field) != candidate.get(field):
            raise ValueError(f"重放的 {field} 不同")
    reader = PublicationReader(settings)
    checked = 0

    def check(old, new, location):
        nonlocal checked
        if type(old) is not type(new):
            raise ValueError(f"重放的数据类型不同 {location}")
        if isinstance(old, dict):
            if old.keys() != new.keys():
                raise ValueError(f"重放的字段不同 {location}")
            if "path" in old and "sha256" in old:
                left = reader.file(old, data_root=old.get("root") == "data_root")
                right = reader.file(new, data_root=new.get("root") == "data_root")
                checked += 1
                if old["sha256"] != new["sha256"]:
                    if left.suffix != right.suffix or left.suffix != ".parquet":
                        raise ValueError(f"重放的模型或证据内容不同 {location}")
                    try:
                        pd.testing.assert_frame_equal(
                            read_pinned_parquet(left), read_pinned_parquet(right), check_exact=True
                        )
                    except AssertionError as error:
                        raise ValueError(f"重放的表内容不同 {location}") from error
                for name in old.keys() - {"path", "sha256"}:
                    check(old[name], new[name], location + "." + name)
                return
            for name in old:
                check(old[name], new[name], location + "." + name)
        elif isinstance(old, list):
            if len(old) != len(new):
                raise ValueError(f"重放的记录数不同 {location}")
            for i, (a, b) in enumerate(zip(old, new, strict=True)):
                check(a, b, f"{location}[{i}]")
        elif old != new:
            raise ValueError(f"重放的结果不同 {location}")

    check(_cases(original), _cases(candidate), "results")
    if "window_index" in original or "window_index" in candidate:
        check(reader.json(original["window_index"]), reader.json(candidate["window_index"]), "windows")
    return dict(cases=len(original["results"]), artifacts=checked, exact=True)
