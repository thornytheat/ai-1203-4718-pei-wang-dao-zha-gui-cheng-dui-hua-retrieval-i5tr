"""``device_reference_correction`` 兼容别名包。

主实现位于 :mod:`grid_dispatch_rag.device_correction`（M8 设备指代纠错），
本包将契约与服务门面再导出到更贴近业务表述的包名之下。
"""

from grid_dispatch_rag.device_correction.contracts import *  # noqa: F401,F403
from grid_dispatch_rag.device_correction.contracts import (
    AnswerSalvage,
    CitationVoidRecord,
    CorrectionConflictError,
    CorrectionImpactReport,
    CorrectionNotFoundError,
    DeviceCorrection,
    DeviceCorrectionError,
    DeviceConfirmation,
    FollowupContextProjection,
    ReferenceState,
    SalvageSegment,
    SessionSalvageReport,
    UndoCorrectionReport,
    VoidRecheckResult,
)
from grid_dispatch_rag.device_correction.service import (
    DeviceCorrectionService,
    DeviceReferenceCorrector,
    remap_resolved_query,
)

# 该别名包下的 service / contracts 子模块也直接可用。
from grid_dispatch_rag.device_correction import contracts as _contracts  # noqa: F401
from grid_dispatch_rag.device_correction import service as _service  # noqa: F401

__all__ = [
    "AnswerSalvage",
    "CitationVoidRecord",
    "CorrectionConflictError",
    "CorrectionImpactReport",
    "CorrectionNotFoundError",
    "DeviceCorrection",
    "DeviceCorrectionError",
    "DeviceConfirmation",
    "DeviceCorrectionService",
    "DeviceReferenceCorrector",
    "FollowupContextProjection",
    "ReferenceState",
    "SalvageSegment",
    "SessionSalvageReport",
    "UndoCorrectionReport",
    "VoidRecheckResult",
    "remap_resolved_query",
]
