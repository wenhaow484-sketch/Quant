import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from quant_core.config import PROJECT_ROOT
from quant_core.teajoin import GATEWAY, SAMPLE_FIELDS, configured_token, lhb_rows


class TeaJoinTests(unittest.TestCase):
    def test_separate_token_in_project_config(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "local.toml"
            path.write_text('[pandadata]\npassword="panda"\n[teajoin]\ntoken="relay"\n', encoding="utf-8")
            self.assertEqual(configured_token(path), "relay")

    def test_fixed_destination_and_reordered_result(self):
        response = MagicMock()
        response.status_code = 200
        response.iter_content.return_value = [
            json.dumps(
                dict(
                    code=0,
                    data=dict(
                        fields=["reason", "ts_code", "trade_date"],
                        items=[["reason", "001314.SZ", "20250102"]],
                    ),
                )
            ).encode()
        ]
        session = MagicMock()
        session.__enter__.return_value = session
        session.post.return_value.__enter__.return_value = response
        with patch("quant_core.teajoin.new_guarded_session", return_value=session):
            result = lhb_rows(
                "unit-test-key", "top_list", "2025-01-02", "001314.sz", fields=SAMPLE_FIELDS["top_list"]
            )
            self.assertEqual(result[0]["ts_code"], "001314.SZ")
            self.assertEqual(session.post.call_args.args, (GATEWAY,))
            self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)
            self.assertEqual(session.post.call_args.kwargs["json"]["token"], "unit-test-key")
            response.status_code = 302
            with self.assertRaisesRegex(ValueError, "HTTP 302"):
                lhb_rows("unit-test-key", "top_list", "20250102")
            response.status_code = 200
            response.iter_content.return_value = [b'{"code":-1,"msg":"unit-test-key"}']
            with self.assertRaises(ValueError) as err:
                lhb_rows("unit-test-key", "top_list", "20250102")
            self.assertNotIn("unit-test-key", str(err.exception))

    def test_cli_blocks_live_network_calls_without_write_flag(self):
        import os

        env = {**os.environ, "PYTHONUTF8": "1"}
        with TemporaryDirectory() as temp:
            cfg = Path(temp) / "local.toml"
            cfg.write_text('[teajoin]\ntoken="unit-test-key"\n', encoding="utf-8")
            check = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts" / "teajoin.py"), "check", "--config", str(cfg)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self.assertEqual(check.returncode, 0)
            probe = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts" / "teajoin.py"), "probe", "--config", str(cfg)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self.assertEqual(probe.returncode, 2)
            self.assertIn("--write", probe.stderr)
