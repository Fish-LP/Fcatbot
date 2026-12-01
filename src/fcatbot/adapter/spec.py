"""连接件实例描述（``transport.connections[]`` 的一项）。

一个 :class:`TransportSpec` 描述**一个连接件实例**的元信息: 唯一名、所属平台、
连接方式与是否启用。真正的连接件对象由宿主按 ``mode`` 实例化，选项取自
``options``（即配置里 ``raw[raw["mode"]]`` 段，如 ``forward_ws`` / ``http``）。

``platform`` 与 ``mode`` 解耦:
- 同一平台可以有多种接入（主 + 备份）；
- 不同平台可以都用同一种连接方式。

:attr:`name` 作为实例主键，用于日志、事件元数据（``transport_name``）与运行时状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 未显式声明 platform 时沿用的占位值（旧配置回退场景）。
UNKNOWN_PLATFORM = "unknown"


@dataclass(frozen=True)
class TransportSpec:
    """连接件实例的不可变描述。"""

    name: str
    platform: str = UNKNOWN_PLATFORM
    mode: str = "none"
    enabled: bool = True
    options: dict[str, Any] = field(default_factory=dict)
