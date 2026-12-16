"""A real isolated interpreter exercises pinning and replays on a tiny synthetic input."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.experiments import catalog, worker
from quant_core.experiments.equivalence import compare
from quant_core.infra.artifacts import file_reference
from quant_core.infra.parquet import parquet_new
from quant_core.lab_spec import defaults
from quant_core.lab_store import LabStore
from quant_core.lab_tasks import JobCancelled, request_cancel


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        config = self.base / "settings.toml"
        config.write_text(
            "[paths]\ndata_root=" + json.dumps((self.base / "data").as_posix()), encoding="utf8"
        )
        env = patch.dict(
            os.environ,
            QUANT_CONFIG=str(config),
            QUANT_WORKBENCH_DIR=str(self.base / "prefs"),
            QUANT_DATA_ROOT=str(self.base / "data"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.settings = load_settings()
        self.store = LabStore(self.settings)

    def test_unpublished_and_cancelled_files_are_never_imported(self):
        run, _ = self.store.register(defaults(), uuid4().hex)
        self.assertTrue(request_cancel(self.store, run))
        with self.assertRaises(JobCancelled):
            self.store.publish(run, dict(id=run))
        self.assertTrue((self.store.output / run / "experiment.json").is_file())
        self.assertEqual(catalog.import_completed(self.settings), {"cancelled": 1})
        self.assertEqual(catalog.records(self.settings), [])

    def test_rebuild_after_preferences_lost_and_reject_collisions(self):
        spec = defaults()
        key, _ = self.store._enqueue(spec, uuid4().hex, {})
        self.store.set_state(key, "running", "fixture")
        obj = dict(id=key, spec=spec, sources=self.store.get(key)["pins"], results=[])
        # Explicitly allow old records with missing source only for lookup, never for execution.
        ref = self.store.publish(key, obj)
        with patch.dict(os.environ, QUANT_WORKBENCH_DIR=str(self.base / "missing")):
            self.assertEqual(LabStore(self.settings).result(key), obj)
            self.assertEqual(catalog.records(self.settings)[0]["level"], "hash_only")
            self.assertEqual(
                catalog.audit(self.settings, publish=True)["sha256"], catalog.audit(self.settings)["sha256"]
            )
            self.assertFalse((self.base / "missing").exists())
            with self.assertRaisesRegex(ValueError, "早期"):
                worker.reproduce(self.settings, key)
        other = self.settings.warehouse / "orphan.json"
        other.write_text("{}", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "冲突"):
            catalog.accept(self.settings, "lab", key, file_reference(self.settings, other))
        self.assertEqual(catalog.accepted(self.settings, "lab", key), ref)
        (self.settings.warehouse / ref["path"]).write_text("{}", encoding="utf8")
        with self.assertRaises(ValueError):
            catalog.audit(self.settings)

    def test_every_artifact_and_control_group_is_compared(self):
        def result(value):
            path = self.settings.warehouse / f"orders_{value}.parquet"
            parquet_new(pd.DataFrame({"cash": [value]}), path)
            ref = file_reference(self.settings, path)
            cases = [{"account": {"outputs": {"orders": ref}}}, {"account": {"benchmark": {"nav": ref}}}]
            return dict(spec=defaults(), results=cases)

        left, right = result(1), result(2)
        self.assertEqual(compare(self.settings, left, left)["artifacts"], 2)
        right["results"][0] = left["results"][0]
        with self.assertRaisesRegex(ValueError, "benchmark"):
            compare(self.settings, left, right)
        with self.assertRaisesRegex(ValueError, "记录数"):
            compare(self.settings, left, left | {"results": left["results"][:1]})

    def test_frozen_worker_replays_with_empty_workspace_and_reuses_verified_source(self):
        # Substitute only data and calculations in a private source tree, never in the working checkout.
        root = self.base / "source"
        for name, path in (
            worker.source_files(PROJECT_ROOT) | {n: PROJECT_ROOT / n for n in worker.PUBLIC}
        ).items():
            (root / name).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(path, root / name)
        (root / "config/local.toml").write_text("private", encoding="utf8")
        with (root / "src/quant_core/lab_store.py").open("a", encoding="utf8") as out:
            out.write("\ndef source_pins(factors=()): return {}\n")
        data = root / "src/quant_core/lab_data.py"
        with data.open("a", encoding="utf8") as out:
            out.write("""
class LabInputs:
    def __init__(self,settings,pins):
        from .infra.publication import PublicationReader
        self.reader=PublicationReader(settings)
        self.clock={"synthetic":True}
        self.prepared={}
        self.settings=settings
""")
        training = root / "src/quant_core/lab_training.py"
        with training.open("a", encoding="utf8") as out:
            out.write("""
def prepare(data,spec,progress):
    from .config import PROJECT_ROOT
    assert "research_sources_v2" in PROJECT_ROOT.parts
    progress("verified fixture")
    return [dict(month="2001-01",rows=3),dict(month="2001-02",rows=4)]
""")
        from quant_core.lab_implementation import source_record

        def git_context(_, hashes, scope):
            return source_record(PROJECT_ROOT, hashes, scope)

        with patch.object(worker, "source_record", side_effect=git_context):
            frozen = worker.build_bundle(self.settings, root)
            folder = worker.checked_bundle(self.settings, frozen)
            self.assertEqual(worker.build_bundle(self.settings, root), frozen)
        self.assertFalse((folder / "config/local.toml").exists())
        training.write_text('raise RuntimeError("not frozen")', encoding="utf8")
        spec = defaults() | {"mode": "prepare"}
        key, _ = self.store._enqueue(spec, uuid4().hex, {})
        worker.execute(self.settings, key, implementation=frozen)
        first = catalog.load_lab(self.settings, key, deep=True)
        self.assertEqual(first["results"][1]["rows"], 4)
        self.assertEqual(first["study"], key)
        with patch.dict(os.environ, QUANT_WORKBENCH_DIR=str(self.base / "fresh")):
            result = worker.reproduce(self.settings, key)
            self.assertNotEqual(result["id"], key)
            self.assertEqual(result["equivalence"]["cases"], 2)
            self.assertTrue(result["equivalence"]["exact"])
        self.assertEqual(catalog.audit(self.settings)["levels"], {"pinned_worker": 2})
        (folder / "extra.py").write_text("", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "内容"):
            worker.checked_bundle(self.settings, frozen)
        with self.assertRaises(ValueError):
            worker.checked_bundle(replace(self.settings, warehouse=self.base / "other"), frozen)


if __name__ == "__main__":
    unittest.main()
