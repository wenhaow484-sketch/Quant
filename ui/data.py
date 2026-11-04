"""Read-only adapters for published Quant manifests and Parquet."""
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
import json
import logging
from pathlib import Path
import re
from time import perf_counter

import duckdb
import pandas as pd

from quant_core.config import within_root
from quant_core.lake import sha256

LOG = logging.getLogger("quant.workbench")
CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
RANK = re.compile(r"rank_(\d{4}-\d{2})\.parquet")
PAGE_SIZE = 100
MAX_ROWS = 6000


class SourceError(ValueError):
    """A missing, damaged, or incompatible frozen source."""


@dataclass(frozen=True)
class Ref:
    path: str
    sha256: str

    def __post_init__(self):
        if not isinstance(self.path, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise SourceError("来源引用格式无效")

    @classmethod
    def parse(cls, value):
        return cls(value["path"], value["sha256"])


def stock_code(value):
    value = value.strip().upper()
    if not CODE.fullmatch(value):
        raise ValueError("请输入完整证券代码，例如 600811.SH")
    return value


@lru_cache(maxsize=2048)
def _digest(path, signature):
    return sha256(path)


def _signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino


class Reader:
    def __init__(self, warehouse):
        self.root = Path(warehouse).resolve()

    def digest(self, path):
        before = _signature(path)
        digest = _digest(path, before)
        if _signature(path) != before:
            raise SourceError("文件在校验时发生变化")
        return digest

    def verify(self, ref):
        try:
            path = within_root(self.root, ref.path)
            if self.digest(path) != ref.sha256:
                raise SourceError(f"文件哈希不符 · {Path(ref.path).name}")
            return path
        except (OSError, ValueError) as error:
            if isinstance(error, SourceError):
                raise
            raise SourceError(f"来源不可读或越界 · {Path(ref.path).name}") from error

    def read(self, ref):
        try:
            return json.loads(self.verify(ref).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise SourceError("来源清单不可解析") from error

    def discover(self, pattern):
        for path in sorted(self.root.glob(pattern)):
            resolved = path.resolve()
            if resolved.is_relative_to(self.root) and resolved.is_file():
                yield Ref(resolved.relative_to(self.root).as_posix(), self.digest(resolved))

    def connection(self):
        return duckdb.connect(config={
            "threads": 2, "memory_limit": "384MB", "temp_directory": "",
            "autoload_known_extensions": False, "autoinstall_known_extensions": False,
        })

    def query(self, name, sql, groups, parameters=()):
        """SQL is authored in Python. Widgets supply bound values only."""
        start = perf_counter()
        paths = [[str(self.verify(ref)) for ref in group] for group in groups]
        if any(not group for group in paths):
            return pd.DataFrame()
        try:
            with self.connection() as con:
                result = con.execute(
                    f"SELECT * FROM ({sql}) LIMIT {MAX_ROWS + 1}", [*paths, *parameters]
                ).df()
        except duckdb.Error as error:
            raise SourceError(f"查询失败 · {name} · {type(error).__name__}") from error
        if len(result) > MAX_ROWS:
            raise SourceError(f"查询结果超过 {MAX_ROWS} 行，请缩小范围")
        LOG.info("%s elapsed_ms=%.1f rows=%s parquet=%s", name,
                 (perf_counter() - start) * 1000, len(result), sum(map(len, paths)))
        return result


class Catalog:
    """Discover only published entry points. Their cross-references fix the source graph."""
    def __init__(self, reader):
        self.reader = reader
        self.models = self._find("models/xgb_open20_baseline/run-*/experiment.json", "kind",
                                 "xgb_open20_baseline_v1")
        self.reviews = self._find("models/top4_economic_v1/run-*/review.json", "policy",
                                  "top4_economic_v1")
        self.audits = self._find("reports/identity_audit_v1/run-*/audit.json", "policy",
                                 "shsz-identity-audit-v1")
        self.screens = self._find("reports/identity_exchange_screen_v1/run-*/screen.json", "kind",
                                  "identity_exchange_screen_v1")
        self.attributions = self._find("reports/top4_attribution_v1-*/attribution.json", "kind",
                                        "top4_attribution_v1")

    def _find(self, pattern, field, expected):
        found = {}
        for ref in self.reader.discover(pattern):
            value = self.reader.read(ref)
            if value.get(field) != expected or value.get("research_ready") is not False:
                raise SourceError(f"发布清单类型或准入状态不符 · {Path(ref.path).name}")
            found[ref] = value
        return found

    def compatible(self, entries, field, ref):
        matches = []
        for candidate, value in entries.items():
            link = Ref.parse(value[field])
            if ref and link.path == ref.path and link.sha256 != ref.sha256:
                raise SourceError(f"同路径发布清单哈希冲突 · {Path(link.path).name}")
            if link == ref:
                matches.append(candidate)
        return matches


class Research:
    def __init__(self, catalog, model_ref, review_ref=None, audit_ref=None, attribution_ref=None, screen_ref=None):
        self.reader = catalog.reader
        self.model_ref, self.review_ref = model_ref, review_ref
        self.audit_ref, self.attribution_ref = audit_ref, attribution_ref
        self.screen_ref = screen_ref
        self.model = catalog.models[model_ref]
        self.history_ref = Ref.parse(self.model["acceptance"])
        self.history = self.reader.read(self.history_ref)
        if self.history["research_ready"] is not False or self.history["pass"] is not True:
            raise SourceError("历史候选验收状态不符")
        self.review = catalog.reviews.get(review_ref)
        self.audit = catalog.audits.get(audit_ref)
        self.attribution = catalog.attributions.get(attribution_ref)
        self.screen = catalog.screens.get(screen_ref)
        if review_ref and (
            not self.review or Ref.parse(self.review["source"]) != model_ref
            or Ref.parse(self.review["acceptance"]) != self.history_ref
            or self.review["model_sha256"] != self.model["model_sha256"]
            or self.review["partitions"] != self.model["partitions"]
        ):
            raise SourceError("模型、历史验收与回测引用冲突")
        if audit_ref and (not self.audit or Ref.parse(self.audit["acceptance"]) != self.history_ref):
            raise SourceError("身份审计与历史验收引用冲突")
        if screen_ref and (not self.screen or Ref.parse(self.screen["audit"]) != audit_ref):
            raise SourceError("交易所名录比对与身份审计来源冲突")
        if attribution_ref and (
            not self.attribution or Ref.parse(self.attribution["review"]) != review_ref
        ):
            raise SourceError("归因与回测来源冲突")
        self.mart_refs = {}
        for value in self.model["partitions"]:
            ref = Ref.parse(value)
            period = Path(ref.path).stem
            if period in self.mart_refs:
                raise SourceError("同月 Mart 来源冲突")
            self.mart_refs[period] = ref
        if self.mart_refs.keys() != self.history["monthly"].keys():
            raise SourceError("历史验收与 Mart 月份不一致")
        self.months = sorted(self.mart_refs)
        self.start = date.fromisoformat(self.history["monthly"][self.months[0]]["daily_coverage"][0]["trade_date"][:10])
        self.end = date.fromisoformat(self.history["monthly"][self.months[-1]]["daily_coverage"][-1]["trade_date"][:10])
        self.used = {self.history_ref, model_ref, review_ref, audit_ref, attribution_ref, screen_ref} - {None}

    @property
    def provenance(self):
        return {
            key: ref.sha256 for key, ref in {
                "data": self.history_ref, "model": self.model_ref, "review": self.review_ref,
                "audit": self.audit_ref, "attribution": self.attribution_ref, "screen": self.screen_ref,
            }.items() if ref
        }

    def read(self, ref):
        self.used.add(ref)
        return self.reader.read(ref)

    def query(self, name, sql, *groups, parameters=()):
        self.used.update(ref for group in groups for ref in group)
        return self.reader.query(name, sql, groups, parameters)

    def model_file(self, name, digest_key):
        ref = Ref((Path(self.model_ref.path).parent / name).as_posix(), self.model[digest_key])
        self.used.add(ref)
        self.reader.verify(ref)
        return ref

    def output(self, source, name):
        document = {"review": self.review, "audit": self.audit, "attribution": self.attribution}[source]
        if document is None:
            raise SourceError(f"缺少 {source} 冻结版本")
        field = "artifacts" if source == "audit" else "outputs"
        if name not in document[field]:
            raise SourceError(f"缺少已发布产物 · {name}")
        return Ref.parse(document[field][name])

    def periods(self, start, end):
        return [period for period in self.months if start.isoformat()[:7] <= period <= end.isoformat()[:7]]

    def mart(self, period):
        ref = self.mart_refs[period]
        value = self.read(ref)
        if (value["period"] != period or Ref.parse(value["acceptance"]) != self.history_ref
                or value["research_ready"] is not False):
            raise SourceError(f"Mart 来源冲突 · {period}")
        return value

    def core(self, period):
        return self.history["monthly"][period]["base_core"]

    def core_file(self, period, table):
        base = self.core(period)
        manifest = self.read(Ref.parse(base["manifest"]))
        rows = [row for row in manifest["files"] if row["table"] == table]
        if len(rows) != 1 or manifest["research_ready"] is not False:
            raise SourceError(f"Core 分区缺失或冲突 · {period} · {table}")
        part = Ref.parse(rows[0])
        path = within_root(within_root(self.reader.root, base["root"]), part.path)
        return Ref(path.relative_to(self.reader.root).as_posix(), part.sha256)

    def ranks(self, start, end):
        if not self.review:
            return []
        return [
            Ref.parse(ref) for name, ref in sorted(self.review["outputs"].items())
            if (match := RANK.fullmatch(name))
            and start.isoformat()[:7] <= match[1] <= end.isoformat()[:7]
        ]

    def stock_history(self, code, start, end):
        code = stock_code(code)
        months = self.periods(start, end)
        return self.query("stock_history", """
            WITH p AS (SELECT stock_code, trade_date, open, high, low, close, volume_shares, amount_cny
                FROM read_parquet(?, union_by_name=true, hive_partitioning=false)),
            a AS (SELECT stock_code, trade_date, close_post FROM read_parquet(?, union_by_name=true, hive_partitioning=false)),
            m AS (SELECT stock_code, trade_date, security_id, is_st, is_suspended, mom_5, mom_10, mom_20,
                label_open_post_5, label_open_post_10, label_open_post_20, label_open_post_status_20
                FROM read_parquet(?, hive_partitioning=false))
            SELECT * FROM m LEFT JOIN p USING (stock_code,trade_date)
                LEFT JOIN a USING (stock_code,trade_date)
            WHERE stock_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date
            """, [self.core_file(p, "daily_prices") for p in months],
            [self.core_file(p, "adjusted_close") for p in months],
            [Ref.parse(self.mart(p)["partition"]) for p in months], parameters=(code, start, end))

    def stock_ranks(self, code, start, end):
        return self.query("stock_ranks", """
            SELECT trade_date,stock_code,stage,xgb,xgb_rank,xgb_rank<=4 AS top4,
                label_open_post_20,label_open_post_status_20,observed
            FROM read_parquet(?) WHERE stock_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date
            """, self.ranks(start, end), parameters=(stock_code(code), start, end))
