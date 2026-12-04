"""兼容子模块：实际实现位于 ``grid_dispatch_rag.device_correction.service``。"""

from grid_dispatch_rag.device_correction.service import *  # noqa: F401,F403
from grid_dispatch_rag.device_correction.service import (
    DeviceCorrectionReaper,
    DeviceCorrectionService,
    DeviceReferenceCorrector,
    DeviceCorrectionStore,
    remap_resolved_query,
)

__all__ = [
    "DeviceCorrectionReaper",
    "DeviceCorrectionService",
    "DeviceCorrectionStore",
    "DeviceReferenceCorrector",
    "remap_resolved_query",
]
