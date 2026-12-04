"""设备纠错子包的兼容别名路径。

主实现位于 :mod:`grid_dispatch_rag.device_correction`；本包仅做再导出，
方便以 ``device_correction_reaper`` 命名习惯引用同一套 M8 能力。
"""

from grid_dispatch_rag.device_correction import *  # noqa: F401,F403
from grid_dispatch_rag.device_correction.service import (
    DeviceCorrectionReaper,
    DeviceCorrectionService,
    DeviceReferenceCorrector,
    remap_resolved_query,
)

__all__ = [
    "DeviceCorrectionReaper",
    "DeviceCorrectionService",
    "DeviceReferenceCorrector",
    "remap_resolved_query",
]
