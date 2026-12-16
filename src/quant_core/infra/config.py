"""全新配置：只读取独立 warehouse 路径，不发现旧行情目录。"""

from dataclasses import dataclass
import os
from pathlib import Path
import tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def workbench_dir(base=None):
    """解析本地用户工作区目录。

    测试中若显式 patch 了调用方模块的 PROJECT_ROOT（与仓库根不同），优先沿用该沙箱；
    否则若设置了 QUANT_WORKBENCH_DIR，强制隔离到指定目录，防止合成测试污染本机工作区。
    """
    if base is not None and Path(base).resolve() != PROJECT_ROOT.resolve():
        return (Path(base) / ".quant-workbench").resolve()
    override = os.getenv("QUANT_WORKBENCH_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return (PROJECT_ROOT / ".quant-workbench").resolve()


def resolve_config_path(config_path=None):
    selected = config_path or os.getenv("QUANT_CONFIG")
    if selected:
        return Path(selected).expanduser().resolve()
    local = PROJECT_ROOT / "config/local.toml"
    return local if local.is_file() else PROJECT_ROOT / "config/settings.example.toml"


def within_root(root, relative):
    root = Path(root).resolve()
    part = Path(relative)
    if part.is_absolute() or part.drive or ".." in part.parts:
        raise ValueError("子路径必须是根目录内的相对路径")
    target = (root / part).resolve()
    if not target.is_relative_to(root):
        raise ValueError("子路径越界")
    return target


@dataclass(frozen=True)
class Settings:
    config_path: Path
    data_root: Path
    warehouse: Path
    raw: Path
    core: Path
    mart: Path
    state: Path
    reports: Path
    catalog: Path
    base_url: str


def load_settings(config_path=None):
    with (PROJECT_ROOT / "config/settings.example.toml").open("rb") as f:
        defaults = tomllib.load(f)
    selected = resolve_config_path(config_path)
    with selected.open("rb") as f:
        local = tomllib.load(f)
    paths = defaults["paths"] | local.get("paths", {})
    root = Path(os.getenv("QUANT_DATA_ROOT", paths["data_root"])).expanduser()
    if not root.is_absolute():
        raise ValueError("数据根目录必须为绝对路径")
    root = root.resolve()
    warehouse = within_root(root, paths["warehouse"])
    if warehouse == root:
        raise ValueError("新 warehouse 必须为独立子目录")
    # resolve 会识别已有 junction/symlink；不能让子层或 catalog 写到旧数据目录。
    children = [
        within_root(warehouse, name) for name in ("raw", "core", "mart", "state", "reports", "catalog.duckdb")
    ]
    if any(child == warehouse for child in children):
        raise ValueError("warehouse 子路径不能指向仓库根目录")
    provider = defaults.get("pandadata", {}) | local.get("pandadata", {})
    raw, core, mart, state, reports, catalog = children
    return Settings(
        selected,
        root,
        warehouse,
        raw,
        core,
        mart,
        state,
        reports,
        catalog,
        os.getenv("PANDA_DATA_BASE_URL") or provider["base_url"],
    )
