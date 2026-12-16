"""Published financial reads."""

from __future__ import annotations


import pandas as pd

from ..config import Settings, load_settings
from ..infra.publication import PublicationReader
from .snapshots import resolve_domain


FINANCIAL_LATEST_VERSION = "target_recovery_v1"
SUPPORTED_FINANCIAL_VERSIONS: tuple[str, ...] = (
    "latest",
    "target_recovery_v1",
    "v9",
    "v8",
    "v7",
    "v6",
    "v5",
    "v4",
)


def read_financial(
    settings: Settings | None = None,
    *,
    month: str,
    version: str = "latest",
    price_volume_only: bool = False,
    include_fallback: bool = False,
    snapshot=None,
) -> pd.DataFrame:
    """按不可变发布读取月度 PIT 财务特征。

    latest 优先使用与上游一致的 V10。无物化分区时读取已核准的 target_recovery_v1。
    """
    if version not in SUPPORTED_FINANCIAL_VERSIONS:
        raise ValueError(f"不支持的财务发布版本 {version}，可选: {SUPPORTED_FINANCIAL_VERSIONS}")
    resolved = settings or load_settings()
    frozen = resolve_domain(snapshot, "financial_pit")
    if frozen is not None:
        if version != "latest" or include_fallback:
            raise ValueError("不可用显式旧版本覆盖冻结的财务快照")
        from .. import financial_canonical

        reader = PublicationReader(resolved)
        ref = frozen["canonical"]
        canonical = reader.json(ref) | {"release": ref}
        if canonical["kind"] != financial_canonical.KIND:
            raise ValueError("冻结的财务清单类型无效")
        upstream = frozen["upstream"]
        months = reader.json(reader.json(upstream)["outputs"]["months"])
        financial_canonical.validate_upstream(canonical, upstream, months)
        return financial_canonical.read_entry(resolved, month, canonical, price_volume_only=price_volume_only)
    actual_version = FINANCIAL_LATEST_VERSION if version == "latest" else version
    if actual_version == "target_recovery_v1":
        if include_fallback:
            raise ValueError("target_recovery_v1 不支持 include_fallback；请显式指定 v4..v9")
        # 优先读取单层物化版 financial_canonical_v10（零四层补丁开销），未物化时透明回退 target_recovery_panel
        from .. import financial_canonical

        canonical = financial_canonical.checked_release(resolved) if version == "latest" else None
        if canonical is not None and month in canonical["months"]:
            return financial_canonical.read_entry(
                resolved, month, canonical, price_volume_only=price_volume_only
            )
        from .. import target_recovery_panel

        panel, months = financial_canonical.upstream(resolved)
        frame = target_recovery_panel.load_month(resolved, month, price_volume_only=price_volume_only)
        if (panel, months) != financial_canonical.upstream(resolved):
            raise ValueError("读取期间上游财务版本已变更")
        frame.attrs["release_sha256"] = panel["sha256"]
        frame.attrs["month_manifest_sha256"] = months[month]["sha256"]
        frame.attrs["dataset"] = "target_recovery_v1"
        frame.attrs["month"] = month
        return frame
    from .. import ml_finance_data

    frame = ml_finance_data.load_month(
        month,
        settings=resolved,
        price_volume_only=price_volume_only,
        include_fallback=include_fallback,
        version=actual_version,
    )
    frame.attrs.update(dataset=f"ml_finance_{actual_version}", month=month)
    return frame
