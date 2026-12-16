"""Monthly acceptance is an explicit write. A failed child cannot attest to an old report."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scripts import history_monthly_acceptance as consumer


class AcceptanceFollowTests(TestCase):
    def test_child_authorization_and_stale_status(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(reports=root, data_root=root, config_path=root / "settings.toml")
            status = root / consumer.KIND / "status.json"
            status.parent.mkdir()
            status.write_text(json.dumps(dict(state="complete", pid=1)), encoding="utf8")
            calls = []

            def run(argv, **kwargs):
                calls.append(argv)
                if len(calls) == 1:
                    return SimpleNamespace(returncode=2)
                self.assertEqual(len(calls), 2)
                status.write_text(json.dumps(dict(state="complete", pid=2)), encoding="utf8")
                return SimpleNamespace(returncode=0)

            with (
                patch.object(consumer.subprocess, "run", side_effect=run),
                patch.object(consumer.time, "sleep") as wait,
            ):
                self.assertEqual(consumer.follow(settings)["pid"], 2)
            wait.assert_called_once_with(60)
            for command in calls:
                self.assertEqual(command[-2:], ["once", "--write"])
