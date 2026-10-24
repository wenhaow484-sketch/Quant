"""集中解析配置，所有相对数据路径必须位于数据根目录内。"""

from dataclasses import dataclass
import os
from pathlib import Path
import tomllib


PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    data_root: Path
    database: Path
    legacy_daily: Path
    qmt_sample: Path
    quarantine_daily: Path
    audit: Path
    research: Path
    pandadata_reports: Path


def within_root(root: Path, relative: str) -> Path:
    part = Path(relative)
    if part.is_absolute() or part.drive:
        raise ValueError(f"配置子路径必须是相对路径: {relative}")
    target = (root / part).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"路径越过数据根目录: {relative}")
    return target


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    # 不依赖进程工作目录；只有显式指定配置文件时才允许用户选择其它位置。
    selected = config_path or os.environ.get("QUANT_CONFIG")
    if selected:
        path = Path(selected).expanduser().resolve()
    else:
        local = PROJECT_ROOT / "config/local.toml"
        path = local if local.is_file() else PROJECT_ROOT / "config/settings.example.toml"
    return path


def load_settings(config_path: str | Path | None = None) -> Settings:
    path = resolve_config_path(config_path)
    with path.open("rb") as handle:
        paths = tomllib.load(handle).get("paths", {})
    # 新增输出项兼容已有 local.toml；默认路径仍只在模板中声明。
    with (PROJECT_ROOT / "config/settings.example.toml").open("rb") as handle:
        defaults = tomllib.load(handle)["paths"]
    paths = defaults | paths
    root = Path(os.environ.get("QUANT_DATA_ROOT", paths["data_root"])).expanduser()
    if not root.is_absolute():
        raise ValueError("data_root / QUANT_DATA_ROOT 必须是绝对路径")
    root = root.resolve()
    fields = ("database", "legacy_daily", "qmt_sample", "quarantine_daily", "audit", "research", "pandadata_reports")
    return Settings(root, **{key: within_root(root, paths[key]) for key in fields})
