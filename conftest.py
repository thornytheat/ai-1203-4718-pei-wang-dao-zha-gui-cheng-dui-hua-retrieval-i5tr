"""pytest 启动垫片：本仓库采用 src 布局，未安装为可编辑包时把 ``src`` 加入 sys.path。

README 的标准运行方式是 ``PYTHONPATH=src python3 -m unittest discover``；
本文件让 RUNNING.md 中的 ``.venv/bin/python -m pytest -q`` 同样可以直接
导入 ``grid_dispatch_rag``，不改变任何测试发现规则。
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
