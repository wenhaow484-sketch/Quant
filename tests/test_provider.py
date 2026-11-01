"""供应商边界的离线测试；仅使用合成数据与临时目录，不导入真实 SDK。"""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import Request

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core import provider as module
from quant_core.provider import PandaDataProvider, ProviderError


def _temporary_directory():
    # Windows 受限执行环境的系统 TEMP 可能不可写，测试始终在项目忽略目录隔离。
    root = Path(__file__).resolve().parents[1] / ".tmp"
    root.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="provider-tests-", dir=root)


class _FakeSDK:
    """所有响应驻留内存，创建 opener 不执行任何网络请求。"""

    def __init__(self, root):
        self.root = Path(root)
        self.cache = self.root / "user.json"
        files = (
            "__init__.py", "readers/market_reader.py", "readers/market_reference_reader.py",
            "readers/trading_tools_reader.py", "readers/init_token.py", "auth_manager.py",
            "client.py", "client/service.py", "transport/http.py",
        )
        for name in files:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# synthetic SDK fixture\n", encoding="utf-8")
        self.calls = []
        self.login_configs = []
        self.clients = []
        self.problem = None
        self.auth = SimpleNamespace(
            _AuthState=lambda: SimpleNamespace(token=None),
            _auth_state=SimpleNamespace(token=None),
            _get_user_json_path=lambda: str(self.cache),
            _persist_credentials=self._forbidden_persistence,
            _read_persisted_credentials=self._forbidden_persistence,
            re_login=lambda *a, **k: False,
            auto_login_from_disk=lambda *a, **k: False,
        )
        self.auth.is_authenticated = lambda: bool(self.auth._auth_state.token)
        self.client_module = SimpleNamespace(_factory=None)

        class FakeHTTPClient:
            def _build_opener(self):
                raise AssertionError("安全 opener 未安装")

            def start_connection_monitoring(self):
                raise AssertionError("本测试不允许后台连接")

        self.transport = SimpleNamespace(
            HTTPClient=FakeHTTPClient,
            _auth_re_login=lambda *a, **k: False,
            _auth_auto_login=lambda *a, **k: False,
        )
        self.login = SimpleNamespace(HTTPClientConfig=SimpleNamespace, init_client=self._init_client)
        self.sdk = SimpleNamespace(
            __file__=str(self.root / "__init__.py"),
            init_token=self._login,
            get_stock_daily=self._fetch,
            get_stock_detail=self._fetch,
            get_stock_status_change=self._fetch,
            get_trade_cal=self._fetch,
        )
        self.modules = {
            "panda_data": self.sdk,
            "panda_data.auth_manager": self.auth,
            "panda_data.readers.init_token": self.login,
            "panda_data.transport.http": self.transport,
            "panda_data.client.service": self.client_module,
        }

    def _forbidden_persistence(self, *args, **kwargs):
        raise AssertionError("禁止读写凭据缓存")

    def _init_client(self, **kwargs):
        client = SimpleNamespace(settings=kwargs, closed=False)
        client.close = lambda: setattr(client, "closed", True)
        self.clients.append(client)
        self.client_module._factory = client
        return client

    def _login(self, username, password, base_url):
        config = self.login.HTTPClientConfig(base_url=base_url, username=username, password=password)
        self.login_configs.append(config)
        self.auth._persist_credentials(username, password, base_url, 14400)
        self.auth._auth_state.token = "synthetic-session-token"
        self.login.init_client(base_url=base_url, username=username, password=password)
        # 即使 SDK 输出秘密，调用方的捕获流也应保持为空。
        print("synthetic-private-value")
        logging.critical("synthetic-private-value")
        return "synthetic-session-token"

    def _fetch(self, **params):
        self.calls.append(params)
        if self.problem is not None:
            raise self.problem
        return pd.DataFrame([{"symbol": "000001.SZ", "date": "20230619", "vendor_extra": "raw"}])

    @contextmanager
    def installed(self):
        with patch.object(module.importlib, "import_module", side_effect=lambda name: self.modules[name]), \
             patch.object(module.importlib.metadata, "version", return_value="1.0.4"), \
             patch.object(PandaDataProvider, "_credentials", return_value=("synthetic-user", "synthetic-password")):
            yield self


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(base_url="https://pandadata.pandaaiquant.com", config_path=Path("unused"))
        self.provider = PandaDataProvider(self.settings,allow_http=False,max_calls=16)
        self.daily = {"symbol": ["000001.SZ"], "start_date": "2023-06-19", "end_date": "20230621"}

    def assertCategory(self, category, fn):
        with self.assertRaises(ProviderError) as result:
            fn()
        self.assertEqual(result.exception.category, category)

    def test_standing_http_default_and_explicit_verified_https(self):
        self.assertEqual(self.provider._gateway(), "https://pandadata.pandaaiquant.com")
        self.assertEqual(PandaDataProvider(self.settings)._gateway(), "http://pandadata.pandaaiquant.com")
        self.assertIsNone(PandaDataProvider(self.settings).max_calls)
        self.assertEqual(self.settings.base_url, "https://pandadata.pandaaiquant.com")

    def test_http_requires_real_boolean_and_exact_official_gateway(self):
        self.assertCategory("invalid_http_authorization", lambda: PandaDataProvider(self.settings, allow_http="false")._gateway())
        self.assertCategory("https_required", lambda: PandaDataProvider(SimpleNamespace(base_url="http://pandadata.pandaaiquant.com"),allow_http=False)._gateway())
        self.assertCategory("request_origin_blocked", lambda: PandaDataProvider(SimpleNamespace(base_url="https://other.invalid"), allow_http=True)._gateway())

    def test_gateway_cannot_embed_private_credentials_or_paths(self):
        for url in ("https://user:password@other.invalid", "https://other.invalid/private", "https://other.invalid?token=x"):
            self.assertCategory("invalid_gateway", lambda: PandaDataProvider(SimpleNamespace(base_url=url))._gateway())

    def test_only_four_bounded_methods(self):
        self.assertCategory("method_not_allowed", lambda: self.provider._params("get_trade_list", {"date": "20230619"}))
        self.assertCategory("explicit_sample_symbols_required", lambda: self.provider._params("get_stock_daily", {"start_date": "20230619", "end_date": "20230621"}))
        self.assertCategory("invalid_parameters", lambda: self.provider._params("get_stock_detail", {"symbol": ["000001.SZ"], "password": "synthetic"}))

    def test_symbols_are_suffixed_and_session_sample_is_bounded(self):
        for symbols in (["000001"], ["000001.sz"], ["000001.SZ", "000001.SZ"]):
            category = "duplicate_request_symbol" if len(symbols) == 2 else "invalid_symbol"
            self.assertCategory(category, lambda: self.provider._params("get_stock_detail", {"symbol": symbols}))
        self.provider._sample_symbols = {"000001.SZ", "002411.SZ"}
        self.assertCategory("sample_symbol_limit_reached", lambda: self.provider._params("get_stock_detail", {"symbol": ["600000.SH"]}))

    def test_dates_and_unfiltered_st_request(self):
        params = self.provider._params("get_stock_daily", self.daily)
        self.assertEqual(params["start_date"], "20230619")
        self.assertEqual(params["fields"], [])
        self.assertTrue(params["st"])
        self.assertCategory("filtered_sample_not_allowed", lambda: self.provider._params("get_stock_daily", self.daily | {"st": False}))
        self.assertCategory("invalid_date_range", lambda: self.provider._params("get_stock_daily", self.daily | {"end_date": "20220101"}))
        self.assertCategory("invalid_date", lambda: self.provider._params("get_stock_daily", self.daily | {"start_date": "bad"}))

    def test_calendar_does_not_claim_sz_or_bj_validation(self):
        self.assertCategory("calendar_exchange_unverified", lambda: self.provider._params("get_trade_cal", {"start_date": "20230619", "end_date": "20230621", "exchange": "SZ"}))

    def test_all_redirects_are_blocked(self):
        self.assertCategory("redirect_blocked", lambda: module._NoRedirect().redirect_request(None, None, 302, "", {}, "http://other.invalid"))

    def test_origin_guard_and_http_budget(self):
        self.provider._gateway()
        guard = module._BoundRequest(self.provider)
        self.assertCategory("request_origin_blocked", lambda: guard.http_request(Request("https://other.invalid/")))
        for _ in range(self.provider.max_calls + 1):
            guard.http_request(Request("https://pandadata.pandaaiquant.com/pandaData/fixture"))
        self.assertCategory("request_budget_exhausted", lambda: guard.http_request(Request("https://pandadata.pandaaiquant.com/pandaData/fixture")))

    def test_basic_password_header_removed_but_token_preserved(self):
        self.provider._gateway()
        guard = module._BoundRequest(self.provider)
        request = Request("https://pandadata.pandaaiquant.com/pandaData/dataUser/login", headers={"Authorization": "Basic c3ludGhldGlj"})
        guard.https_request(request)
        self.assertIsNone(request.get_header("Authorization"))
        request = Request("https://pandadata.pandaaiquant.com/pandaData/dataUser/login")
        request.add_unredirected_header("Authorization", "Basic c3ludGhldGlj")
        guard.https_request(request)
        self.assertIsNone(request.get_header("Authorization"))
        request = Request("https://pandadata.pandaaiquant.com/pandaData/multi/getStockDaily", headers={"Authorization": "synthetic-session-token"})
        guard.https_request(request)
        self.assertEqual(request.get_header("Authorization"), "synthetic-session-token")

    def test_mocked_authentication_preserves_raw_fields_and_restores_session(self):
        with _temporary_directory() as folder:
            fake = _FakeSDK(folder)
            original_persist = fake.auth._persist_credentials
            stdout, stderr = io.StringIO(), io.StringIO()
            with fake.installed(), redirect_stdout(stdout), redirect_stderr(stderr):
                provider = PandaDataProvider(self.settings, max_calls=2, timeout=7)
                with provider:
                    self.assertIn("synthetic-password", provider.sensitive_values)
                    self.assertIn("synthetic-session-token", provider.sensitive_values)
                    self.assertNotIn("synthetic-password", repr(provider))
                    self.assertNotIn("synthetic-password", repr(provider.meta))
                    result = provider.fetch("get_stock_daily", self.daily)
                    self.assertEqual(list(result.columns), ["symbol", "date", "vendor_extra"])
                    provider.fetch("get_stock_detail", {"symbol": ["002411.SZ"], "date": "20220701"})
                    self.assertCategory("call_limit_reached", lambda: provider.fetch("get_stock_detail", {"symbol": ["002411.SZ"]}))
                    self.assertFalse(provider.meta["credentials_persisted"])
                    self.assertFalse(provider.meta["login_basic_auth"])
                    self.assertEqual(len(provider.meta["source_hashes"]), 8)
            self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
            self.assertFalse(fake.cache.exists())
            self.assertFalse(fake.auth.is_authenticated())
            self.assertIsNone(fake.client_module._factory)
            self.assertEqual(fake.auth._persist_credentials, original_persist)
            self.assertTrue(all(client.closed for client in fake.clients))
            self.assertEqual(fake.login_configs[0].timeout, 7)
            self.assertEqual(fake.login_configs[0].max_retries, 0)
            self.assertTrue(fake.login_configs[0].verify_ssl)
            self.assertEqual(fake.clients[0].settings["max_retries"], 0)
            self.assertTrue(fake.clients[0].settings["verify_ssl"])
            self.assertNotIn("synthetic-private-value", repr(provider.errors) + repr(provider.meta))
            self.assertEqual(provider.sensitive_values, ())

    def test_existing_cache_stops_before_authentication_and_preserves_it(self):
        with _temporary_directory() as folder:
            fake = _FakeSDK(folder)
            fake.cache.write_text("synthetic-existing-cache", encoding="utf-8")
            with fake.installed():
                provider = PandaDataProvider(self.settings)
                self.assertCategory("existing_sdk_cache_requires_review", provider.__enter__)
            self.assertEqual(fake.cache.read_text(encoding="utf-8"), "synthetic-existing-cache")
            self.assertEqual(fake.login_configs, [])

    def test_probe_reuses_secure_auth_and_only_admits_fixed_requests(self):
        from quant_core.interface_probe import PandaDataProbeProvider, probe_plan
        with _temporary_directory() as folder:
            fake = _FakeSDK(folder)
            for name in ('readers/financial_and_factors_reader.py', 'utils/param_check_utils.py'):
                path = fake.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('# synthetic probe source\n', encoding='utf-8')
            fake.sdk.get_suspended_list = fake._fetch
            with fake.installed():
                probe = PandaDataProbeProvider(self.settings)
                with probe:
                    item = probe_plan()[0]
                    probe.fetch(item['method'], item['params'])
                    self.assertEqual(len(probe.meta['source_hashes']), 10)
                    self.assertFalse(probe.meta['credentials_persisted'])
                    self.assertTrue(fake.clients[0].settings['verify_ssl'])
                    self.assertCategory('request_outside_probe_plan', lambda: probe.fetch(
                        'get_suspended_list', {'start_date': '20200101', 'end_date': '20231231'}))
            self.assertEqual(probe.sensitive_values, ())
            self.assertFalse(fake.cache.exists())
            self.assertFalse(fake.auth.is_authenticated())

    def test_sdk_exception_is_sanitized_and_context_is_closed(self):
        with _temporary_directory() as folder:
            fake = _FakeSDK(folder)
            fake.problem = RuntimeError("synthetic-private-value password token")
            with fake.installed():
                provider = PandaDataProvider(self.settings)
                with provider:
                    with self.assertRaises(ProviderError) as result:
                        provider.fetch("get_stock_daily", self.daily)
                    self.assertNotIn("synthetic-private-value", str(result.exception))
            self.assertEqual(provider.errors, [{"exception_type": "RuntimeError", "category": "interface_exception"}])
            self.assertFalse(fake.auth.is_authenticated())

    def test_credentials_are_loaded_only_from_explicit_local_config_or_env(self):
        with _temporary_directory() as folder:
            path = Path(folder) / "local.toml"
            path.write_text('[pandadata]\nusername="synthetic-user"\npassword="synthetic-password"\n', encoding="utf-8")
            provider = PandaDataProvider(SimpleNamespace(config_path=path, base_url=self.settings.base_url))
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(provider._credentials(), ("synthetic-user", "synthetic-password"))
            with patch.dict(os.environ, {"PANDA_DATA_USERNAME": "synthetic-env-user", "PANDA_DATA_PASSWORD": "synthetic-env-password"}, clear=True):
                self.assertEqual(provider._credentials(), ("synthetic-env-user", "synthetic-env-password"))


if __name__ == "__main__":
    unittest.main()
