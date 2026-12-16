"""Generate active documentation indices from public files and typed schemas."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

import _bootstrap  # noqa: F401
from quant_core.config import PROJECT_ROOT
from quant_core.schemas import SCHEMAS, render_markdown_summary

# Classification policy only. Filenames, consumers, field names and totals are derived.
EDITABLE = {"strategies_registry.json", "settings.example.toml"}
RUNTIME = {
    "market_formula_inputs_v1.json",
    "research_sources_v1.json",
    "pandadata_capabilities_v1.json",
    "workbench_quality_v1.json",
    "workbench_target_recovery_v1.json",
    "target_recovery_release_v1.json",
    "early_financial_release_v2.json",
    "early_history_release_v1.json",
    "style_cap_release_v2.json",
    "ml_complete_release_v9.json",
    "annual_recovery_release_v1.json",
    "profit_pilot_release_v1.json",
}
GUIDES = {
    "PROJECT_STATE",
    "architecture",
    "glossary",
    "open_issues",
    "development_rules",
    "environment",
    "data_contract",
    "data_dictionary",
    "fields",
    "workbench",
    "research_lab",
    "closing_update",
    "minute_bars",
    "opening_auction",
    "lhb",
    "ths_indices",
    "market_factor_history",
    "ROADMAP",
    "research_workflow",
    "forward_selection",
    "rebuild_safety",
    "recovery",
    "research_replay",
}


def public_files():
    # Exclude ignored machine-specific material, including private source reports and local.toml.
    data = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-co",
            "-z",
            "--exclude-standard",
            "--",
            "docs",
            "config",
            "src",
            "scripts",
            "ui",
            "research",
        ],
        cwd=PROJECT_ROOT,
        env=dict(os.environ),
    )
    return sorted(
        {
            Path(name.decode("utf-8"))
            for name in data.split(b"\0")
            if name and (PROJECT_ROOT / name.decode("utf-8")).is_file()
        },
        key=lambda p: p.as_posix(),
    )


def config_index(paths):
    names = {
        p.name
        for p in paths
        if p.parent == Path("config")
        and p.name != "REGISTRY.json"
        and not p.name.startswith("local.")
        and p.suffix in {".json", ".toml"}
    }
    uses: dict[str, set[str]] = {k: set() for k in names}
    for p in paths:
        if p.suffix != ".py" or p.name == "project_index.py":
            continue
        text = (PROJECT_ROOT / p).read_text(encoding="utf-8-sig")
        for item in names.intersection(re.findall(r"[\w.-]+\.(?:json|toml)", text)):
            uses[item].add(p.parts[0])
    entries = []
    for key in sorted(names):
        if key in EDITABLE:
            role = "template" if key.endswith(".toml") else "operating_config"
        elif key in RUNTIME:
            role = "pinned_runtime_input"
        else:
            role = "versioned_reference" if uses[key] else "evidence"
        entries.append(
            dict(
                file=key,
                mutability="editable" if key in EDITABLE else "frozen",
                role=role,
                referenced_by=sorted(uses[key]),
            )
        )
    return (
        json.dumps(dict(kind="config_lifecycle_registry_v2", entries=entries), ensure_ascii=False, indent=2)
        + "\n"
    )


def field_guide():
    parts = [
        "# 公开数据字段",
        "",
        "由 `python scripts/project_index.py --write` 生成。字段说明和工作台共用一份定义。",
        "",
        "必填指逻辑契约。历史文件通过对应读取器转换，含未来信息的收益标签仅用于评价。",
        "",
        render_markdown_summary(),
        "",
    ]
    for name, schema in SCHEMAS.items():
        parts += [
            f"## {name}",
            "",
            schema.description,
            "",
            "| 字段 | DuckDB 类型 | 空值 | 含义与单位 | 值域 |",
            "|---|---|---|---|---|",
        ]
        for col in schema.columns:
            nullable = "可空" if col.nullable else "必填"
            options = " / ".join(col.allowed_values) or "—"
            parts.append(f"| `{col.name}` | {col.duckdb_type} | {nullable} | {col.description} | {options} |")
        parts.append("")
    return "\n".join(parts)


def docs_index(paths):
    sections: dict[str, list[str]] = {"现行入口和专题": [], "交付与变更记录": [], "历史证据与研究结果": []}
    for p in paths:
        if p.parts[0] != "docs" or p.suffix != ".md" or p.name == "INDEX.md":
            continue
        section = (
            "现行入口和专题"
            if p.stem in GUIDES or p.parent == Path("docs/management")
            else "交付与变更记录"
            if "changelog" in p.parts or p.stem in {"project_state_history", "refactor_delivery"}
            else "历史证据与研究结果"
        )
        lines = (
            field_guide() if p.name == "fields.md" else (PROJECT_ROOT / p).read_text(encoding="utf-8-sig")
        ).splitlines()
        title = next((s[2:].strip() for s in lines if s.startswith("# ")), p.stem)
        title = title.replace("[", "［").replace("]", "］")
        sections[section].append(f"- [{title}]({p.relative_to('docs').as_posix()})")
    lines = [
        "# 文档索引",
        "",
        "从 [项目现状](PROJECT_STATE.md) 进入。历史记录按当时数据和授权解释。",
        "历史报告保留原命令、路径和页面名称。复核前先看当前脚本的 `--help`，涉及写入或外部请求时按本次范围明确提供 `--write`。",
        "运行 `python scripts/project_index.py --check` 检查索引。修改分类或新增文件后，使用 `--write` 重新生成。",
        "",
    ]
    for label, items in sections.items():
        lines.extend([f"## {label}", "", "\n".join(items), ""])
    return "\n".join(lines)


def generate():
    files = public_files()
    return {
        "docs/fields.md": field_guide(),
        "config/REGISTRY.json": config_index(files),
        "docs/INDEX.md": docs_index(
            sorted(set(files) | {Path("docs/fields.md")}, key=lambda p: p.as_posix())
        ),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--write", action="store_true")
    modes.add_argument("--check", action="store_true")
    args = p.parse_args()
    changed = []
    for name, expected in generate().items():
        path = PROJECT_ROOT / name
        if path.exists() and path.read_text(encoding="utf-8") == expected:
            continue
        changed.append(name)
        if args.write:
            path.write_text(expected, encoding="utf-8", newline="\n")
    print(json.dumps(dict(updated=changed if args.write else [], outdated=[] if args.write else changed)))
    return 2 if changed and not args.write else 0


if __name__ == "__main__":
    raise SystemExit(main())
