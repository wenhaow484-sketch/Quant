"""Explicit consent for CLI operations that publish, persist or use a provider."""

from __future__ import annotations

import argparse
from collections.abc import Collection, Sequence


class ExplicitArgumentParser(argparse.ArgumentParser):
    """Require full option names, including in parsers inherited by nested subcommands."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **{**kwargs, "allow_abbrev": False})


def parse_command(
    parser: argparse.ArgumentParser,
    *,
    read_only: Collection[str | None] = (),
    action: str = "action",
    argv: Sequence[str] | None = None,
) -> argparse.Namespace:
    """Default new actions to write-gated. Accept --write before or after a subcommand."""

    def add_flag(command: argparse.ArgumentParser) -> None:
        command.allow_abbrev = False
        command.add_argument(
            "--write",
            action="store_true",
            default=argparse.SUPPRESS,
            help="允许本次命令写入数据或请求外部服务",
        )
        for item in command._actions:
            if isinstance(item, argparse._SubParsersAction):
                for child in set(item.choices.values()):
                    add_flag(child)

    add_flag(parser)
    args = parser.parse_args(argv)
    if getattr(args, action, None) not in read_only and not getattr(args, "write", False):
        parser.error("写入或外部请求需要显式传入 --write")
    # Keep experiment and query parameters independent of authorization.
    vars(args).pop("write", None)
    return args
