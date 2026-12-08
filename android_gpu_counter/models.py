"""在设备发现、协议处理和输出之间传递的采集数据与结果。

Capture data and results shared by device discovery, protocol processing, and output.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

Number = int | float
INTERVAL_MS = 1000
WindowStatus = Literal["valid", "partial", "unavailable", "missing"]
ResultStatus = Literal["completed", "partial", "failed"]


@dataclass(frozen=True)
class DeviceSummary:
    """serial 是 ADB 目标标识，state 保留 ADB 的连接与授权状态。
    model、manufacturer、android_version 和 board_platform 是设备属性。abi 是主 ABI，
    abi_list 是按设备偏好排序的兼容 ABI 列表。gpu_model_hint 是可选的 GLES 型号提示。

    serial identifies the ADB target, and state preserves its connection and authorization state.
    model, manufacturer, android_version, and board_platform describe the device. abi is its
    primary ABI, and abi_list lists compatible ABIs in device preference order. gpu_model_hint
    is an optional GLES model hint.
    """

    serial: str
    state: str
    model: str = ""
    manufacturer: str = ""
    android_version: str = ""
    abi: str = ""
    abi_list: tuple[str, ...] = ()
    board_platform: str = ""
    gpu_model_hint: str = ""


@dataclass(frozen=True)
class CounterDefinition:
    """name 原样用作数据列名和取值键。unit 和 description 由设备提供，is_key 控制默认终端显示。

    Use name as the original column name and value key. The device supplies unit and description,
    and is_key controls whether the counter appears in the default console view.
    """

    name: str
    unit: str
    description: str
    is_key: bool


@dataclass(frozen=True)
class ProbeResult:
    """设备 probe 帧中的版本、GPU 身份、后端与指标定义，shader_cores 未知时为 None。
    supported 表示 GPU 有对应布局，ready 表示后端在本次权限下完成初始化和首读。ok 是
    probe 的成功标志，当前采集器令它与 ready 一致。permissions 记录 device_node 和相关
    sysfs 接口的访问检查，error_code 与 error_message 提供失败原因。

    The probe frame supplies the version, GPU identity, backend, and counter definitions.
    shader_cores is None if unknown. supported means the GPU has a layout, and ready means the backend
    initialized and performed its first read with the current permissions. ok is the probe success flag
    and currently mirrors ready. permissions reports access checks for device_node and related sysfs
    interfaces. error_code and error_message describe failures.
    """

    collector_version: str
    ok: bool
    vendor: str
    gpu_model: str
    gpu_id: str
    architecture: str
    backend: str
    shader_cores: int | None
    device_node: str
    permissions: dict[str, object]
    supported: bool
    ready: bool
    error_code: str | None
    error_message: str | None
    counters: tuple[CounterDefinition, ...]


@dataclass(frozen=True)
class WindowRecord:
    """start_s 和 end_s 是相对设备 baseline 的秒数，time_ms 是供 CSV 使用的毫秒起点。
    status 表示整窗质量。valid 为完整，partial 为仍有可用值但质量下降，unavailable 为
    收到采样但全窗无可用值，missing 为按设备时间补出的空档。
    values 保留所有已声明的 Counter，缺失值为 None。sample_count 是窗口内实收样本数，
    invalid_sample_count 统计质量受损的样本，valid_counts 按 Counter 记录可用值数量。

    start_s and end_s are seconds relative to the device baseline. time_ms is the start in
    milliseconds used by CSV. status describes window quality. valid is complete, partial has
    usable values with degraded quality, unavailable has a received sample with no usable values,
    and missing marks a gap in device time. values includes every declared counter with None for
    missing readings. sample_count counts received samples in the window, invalid_sample_count
    counts degraded samples, and valid_counts counts usable values per counter.
    """

    start_s: float
    end_s: float
    status: WindowStatus
    values: dict[str, Number | None]
    sample_count: int
    invalid_sample_count: int
    valid_counts: dict[str, int]

    @property
    def time_ms(self) -> float:
        """为 CSV 提供相对 baseline 的毫秒起点。 / Return the start in milliseconds from baseline for CSV."""
        return round(self.start_s * 1000, 6)


@dataclass(frozen=True)
class CaptureResult:
    """status 表示会话整体结果，stop_reason 表示停止原因，用户主动停机也可为 completed。
    row_count 记录已写入的窗口行数，ended_at 是 UTC 结束时间，capture 包含采样与收尾统计。
    path 可指向已发布的结果或保留的 .part，debug_path 指向可选的调试目录。

    status describes the overall outcome, and stop_reason describes what ended the capture. A user
    stop can still be completed. row_count counts written windows, ended_at is the UTC end time, and
    capture contains sampling and shutdown statistics. path can point to the published result or a
    retained .part, and debug_path points to the optional debug directory.
    """

    status: ResultStatus
    stop_reason: str
    row_count: int
    ended_at: str
    capture: dict[str, object] = field(default_factory=dict)
    path: Path | None = None
    debug_path: Path | None = None
