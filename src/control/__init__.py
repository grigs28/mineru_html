"""MinerU OCR 控制面（供 Aster 本机 Agent 调用）。

对外只暴露在回环控制口上的 /control/health|unload|load，
业务端口 5555/7860 保持不变。
"""

from .service import (
    ControlNotReady,
    ControlResult,
    ControlService,
    get_control_service,
    set_control_service,
)

__all__ = [
    "ControlNotReady",
    "ControlResult",
    "ControlService",
    "get_control_service",
    "set_control_service",
]
