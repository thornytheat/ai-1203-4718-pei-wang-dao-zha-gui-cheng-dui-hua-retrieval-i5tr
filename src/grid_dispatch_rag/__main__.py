from __future__ import annotations

import os
import sys
from typing import Sequence

from grid_dispatch_rag.cli import main as cli_main

MIN_PYTHON = (3, 11)


def verify_runtime_environment() -> None:
    if sys.version_info < MIN_PYTHON:
        raise RuntimeError(
            f"grid_dispatch_rag 需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+，当前为 "
            f"{sys.version_info.major}.{sys.version_info.minor}"
        )
    os.environ.setdefault("GRID_RAG_HOST", "0.0.0.0")
    os.environ.setdefault("GRID_RAG_PORT", "8000")


def run_module_entrypoint(argv: Sequence[str] | None = None) -> int:
    """作为 `python3 -m grid_dispatch_rag` 入口执行并统一捕获运行时异常。"""
    verify_runtime_environment()
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        args = ["--help"]
    try:
        return int(cli_main(args))
    except KeyboardInterrupt:
        sys.stderr.write("已收到中断信号，服务安全退出。\n")
        return 130
    except Exception as exc:
        sys.stderr.write(f"grid_dispatch_rag 运行失败: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_module_entrypoint())
