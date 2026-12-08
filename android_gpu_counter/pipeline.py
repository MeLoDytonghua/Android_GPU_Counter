"""将采集器的 AGC 文本帧转成带时间区间和质量标记的记录。

Turn the collector's AGC text frames into records with time intervals and quality flags.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable
from typing import Any

from .models import INTERVAL_MS, CounterDefinition, Number, ProbeResult, WindowRecord, WindowStatus

PREFIX = "@AGC "
MAX_DEVICE_NS = (1 << 64) - 1
VENDORS = {"qualcomm", "mali", "unknown"}
IDENTITY_FIELDS = ("vendor", "gpu_model", "gpu_id", "architecture", "backend")
Frame = dict[str, Any]


class ProtocolError(ValueError):
    """无法安全继续解析的协议错误。 / A protocol error that prevents safe decoding."""


class CollectorError(ProtocolError):
    """设备报告的具体错误及其错误码。 / A collector failure with its reported error code."""

    def __init__(self, stage: str, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{stage} [{code}]: {message}")


def _require_strings(frame: Frame, *fields: str) -> None:
    for field in fields:
        if not isinstance(frame.get(field), str):
            raise ProtocolError(f"{frame.get('type')}.{field}: expected string")


def _identity(frame: Frame) -> None:
    if frame.get("protocol_version") != "1":
        version = frame.get("protocol_version")
        raise ProtocolError(f"不支持的协议版本 / unsupported protocol version: {version!r}")
    _require_strings(frame, "collector_version", *IDENTITY_FIELDS)
    if frame["vendor"] not in VENDORS:
        raise ProtocolError(f"{frame['type']}.vendor: {frame['vendor']!r}")


def _counters(frame: Frame, *, allow_empty: bool = False) -> tuple[CounterDefinition, ...]:
    """保留设备顺序，要求名称唯一、字段类型准确。 / Preserve device order and require unique names and exact field types."""
    entries = frame.get("counters")
    if not isinstance(entries, list) or (not entries and not allow_empty):
        raise ProtocolError("缺少 Counter 定义 / missing counter definitions")
    counters = []
    names = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ProtocolError("无效 Counter 定义 / invalid counter definition")
        for field in ("name", "unit", "description"):
            if not isinstance(entry.get(field), str):
                raise ProtocolError(f"counter.{field}: expected string")
        name = entry["name"]
        if not name or name in names or type(entry.get("is_key")) is not bool:
            raise ProtocolError(f"无效或重复 Counter 定义 / invalid or duplicate counter: {name!r}")
        names.add(name)
        counters.append(
            CounterDefinition(name, entry["unit"], entry["description"], entry["is_key"])
        )
    return tuple(counters)


def _unique_keys(entries: list[tuple[str, Any]]) -> Frame:
    # JSON 对象转成字典前拦截重复键，包括 values 等嵌套对象。
    # Reject duplicate keys before building a dictionary, including in nested objects such as values.
    result: Frame = {}
    for key, value in entries:
        if key in result:
            raise ProtocolError(f"重复 JSON 键 / duplicate JSON key: {key!r}")
        result[key] = value
    return result


class ProtocolParser:
    """只把带精确前缀的 stdout 行解释为协议。 / Decode stdout lines with the exact protocol prefix."""

    @staticmethod
    def parse(line: str) -> Frame | None:
        """只认行首含尾随空格的 '@AGC '，无前缀行由调用方作为普通输出处理。

        Require '@AGC ' at the start of the line, including its trailing space. The caller handles
        unprefixed lines as ordinary output.
        """
        if not line.startswith(PREFIX):
            return None
        try:
            frame = json.loads(line[len(PREFIX):], object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError) as exc:
            raise ProtocolError(f"无效 AGC JSON / invalid AGC JSON: {exc}") from exc
        # 先检查顶层对象和 type，具体帧字段在 probe 或采集状态机内校验。
        # Check the top-level object and type first. Probe and the capture state machine validate frame-specific fields.
        if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
            raise ProtocolError("AGC 帧缺少 type / frame lacks a string type")
        return frame

    @staticmethod
    def failure(frame: Frame) -> CollectorError:
        _require_strings(frame, "stage", "error_code", "message")
        return CollectorError(frame["stage"], frame["error_code"], frame["message"])

    @staticmethod
    def probe(frame: Frame) -> ProbeResult:
        """校验探测帧并提取能力。 / Validate a probe frame and extract capabilities."""
        if frame["type"] == "error":
            raise ProtocolParser.failure(frame)
        if frame["type"] != "probe":
            raise ProtocolError(f"probe: unexpected frame {frame['type']!r}")
        _identity(frame)
        _require_strings(frame, "device_node")
        flags = ("ok", "supported", "ready")
        if any(type(frame.get(name)) is not bool for name in flags):
            raise ProtocolError("probe: invalid ok/supported/ready")
        for field in ("error_code", "error_message"):
            if field not in frame or not isinstance(frame[field], (str, type(None))):
                raise ProtocolError(f"probe.{field}: expected string or null")
        cores = frame.get("shader_cores")
        if "shader_cores" not in frame or (
            cores is not None and (type(cores) is not int or cores < 0)
        ):
            raise ProtocolError("probe.shader_cores: expected a nonnegative integer or null")
        if not isinstance(frame.get("permissions"), dict):
            raise ProtocolError("probe.permissions: expected object")
        fields = (
            "collector_version", *flags, *IDENTITY_FIELDS, "shader_cores", "device_node",
            "permissions", "error_code", "error_message",
        )
        return ProbeResult(
            **{field: frame[field] for field in fields},
            counters=_counters(frame, allow_empty=not all(frame[key] for key in flags)),
        )


class CapturePipeline:
    """用 metadata 固定指标定义，用 baseline 建立原点，再按 sample 生成窗口，最终由 summary 封口。

    Lock counter definitions with metadata, establish the origin with baseline, turn sample frames
    into windows, and close the stream with summary.
    """

    def __init__(self, report_error: Callable[[str], None], *, expect_raw: bool = False) -> None:
        self.report_error = report_error
        self.expect_raw = expect_raw
        self.metadata: Frame | None = None
        self.counters: tuple[CounterDefinition, ...] = ()
        self.summary: Frame | None = None
        self.sample_count = 0
        self.baseline_count = 0
        self.missing_samples = 0
        self.sample_errors: Counter[str] = Counter()
        self.last_seq = -1
        self.last_start_ns: int | None = None
        self.last_end_ns: int | None = None

    def consume(self, frame: Frame) -> tuple[WindowRecord, ...]:
        """接收按序协议帧并返回本次可导出的窗口。 / Consume an ordered frame and return its exportable windows."""
        kind = frame["type"]
        if kind == "error":
            raise ProtocolParser.failure(frame)
        if self.summary is not None:
            raise ProtocolError(f"收到 summary 后又收到帧 / frame after summary: {kind!r}")
        if kind == "metadata":
            # 首条 metadata 固定本次输出的 Counter 名称和列顺序，后续 metadata 一律拒绝。
            # The first metadata frame locks counter names and column order. Reject all subsequent metadata.
            if self.metadata is not None:
                raise ProtocolError("重复采集元数据 / repeated capture metadata")
            _identity(frame)
            if type(frame.get("interval_ms")) is not int or frame["interval_ms"] != INTERVAL_MS:
                raise ProtocolError(f"metadata.interval_ms: expected {INTERVAL_MS}")
            self.counters = _counters(frame)
            self.metadata = frame
            return ()
        if self.metadata is None:
            raise ProtocolError(f"采集元数据之前收到帧 / frame before metadata: {kind!r}")
        if kind == "sample":
            return self._sample(frame)
        if kind == "summary":
            if not self.baseline_count:
                raise ProtocolError("summary 之前缺少 baseline / missing baseline before summary")
            self.record_summary(frame)
            remaining = frame["sample_count"] - self.last_seq - 1
            if remaining < 0:
                raise ProtocolError("设备汇总计数小于已收到的序号 / summary count precedes received samples")
            if remaining:
                # 尾部缺样只有序号信息，计入统计，但缺少补行所需的设备时间边界。
                # A trailing sequence gap counts as missing samples but lacks the device time bounds needed for a row.
                self.missing_samples += remaining
                self._sample_error("missing_sequence", "summary", f"{remaining} trailing sample(s) missing")
            return ()
        raise ProtocolError(f"未知帧类型 / unexpected frame: {kind!r}")

    def record_summary(self, frame: Frame) -> None:
        """校验设备汇总，允许中止解码后保留汇总。 / Keep a validated summary even after decoding stops."""
        _require_strings(frame, "stop_reason")
        fields = ("sample_count", "valid_samples", "error_samples")
        for field in fields:
            if type(frame.get(field)) is not int or frame[field] < 0:
                raise ProtocolError(f"summary.{field}: expected a nonnegative integer")
        if frame["valid_samples"] + frame["error_samples"] > frame["sample_count"]:
            raise ProtocolError("设备汇总计数不一致 / inconsistent collector summary counts")
        self.summary = {field: frame[field] for field in ("stop_reason", *fields)}

    def _sample_error(self, code: str, seq: object, detail: str) -> None:
        """累计全部错误，对重复错误限频打印。 / Count every sample error and limit repeated messages."""
        self.sample_errors[code] += 1
        count = self.sample_errors[code]
        if count == 1 or count % 1000 == 0:
            self.report_error(f"采样 / sample seq={seq!r} [{code}]: {detail} (count={count})")

    def _sample(self, frame: Frame) -> tuple[WindowRecord, ...]:
        self.sample_count += 1
        seq = frame.get("seq")
        status = frame.get("status")
        # --raw 模式要求 raw 对象，字段出现时同样校验其类型。raw 供归档，窗口只使用 values。
        # --raw requires a raw object, and any raw field must be an object. Archive raw and build windows from values.
        have_raw = "raw" in frame
        # 帧结构错误会中止解码，逐项读数的合法性在构建窗口时检查。
        # Malformed frame structure stops decoding. Check individual readings when building the window.
        if (
            type(seq) is not int or seq < 0
            or status not in ("baseline", "ok", "partial", "reset", "error")
            or "error" not in frame or not isinstance(frame["error"], (str, type(None)))
            or ((have_raw or self.expect_raw) and not isinstance(frame.get("raw"), dict))
            or not isinstance(frame.get("values"), dict)
        ):
            raise ProtocolError(f"sample seq={seq!r}: 无效帧字段 / invalid frame fields")
        end_ns = frame.get("timestamp_ns")
        interval_ns = frame.get("interval_ns")
        valid_timestamp = type(end_ns) is int and 0 <= end_ns <= MAX_DEVICE_NS
        if status == "baseline":
            # metadata 后的首个采样以 seq=0 和零时间建立原点，当帧没有可导出窗口。
            # The first sample after metadata sets the origin with seq=0 and zero time. It yields no window.
            if (
                self.baseline_count or seq != 0 or not valid_timestamp or end_ns != 0
                or type(interval_ns) is not int or interval_ns != 0 or frame["values"]
                or frame["error"] is not None
            ):
                raise ProtocolError("无效 baseline 帧 / invalid baseline frame")
            self.baseline_count = 1
            self.last_seq = 0
            return ()
        if not self.baseline_count:
            raise ProtocolError("采样之前缺少 baseline / missing baseline before sample")
        if status in ("partial", "reset", "error"):
            self._sample_error(status, seq, frame["error"] or f"collector reported {status}")
        if seq <= self.last_seq:
            self._sample_error("out_of_order_sequence", seq, f"previous seq={self.last_seq}")
            return ()
        gap = seq - self.last_seq - 1
        self.last_seq = seq
        if gap:
            self.missing_samples += gap
            self._sample_error("missing_sequence", seq, f"{gap} earlier sample(s) missing")
        if not valid_timestamp or type(interval_ns) is not int or not 0 < interval_ns <= MAX_DEVICE_NS:
            self._sample_error("invalid_timing", seq, "expected a uint64 timestamp and positive interval")
            return ()
        # timestamp_ns 是相对 baseline 的设备区间终点，减 interval_ns 得到相同时间轴的起点。
        # timestamp_ns is the device interval end relative to baseline. Subtract interval_ns for its start.
        start_ns = end_ns - interval_ns
        if (
            start_ns < 0 or (self.last_end_ns is not None and end_ns <= self.last_end_ns)
            or (self.last_start_ns is not None and start_ns <= self.last_start_ns)
        ):
            self._sample_error("invalid_timing", seq, "device time moved backwards or repeated")
            return ()
        rows = []
        previous_end = self.last_end_ns or 0
        # 序号跳过且设备时间有空档时，从上一个终点补到本次起点。连续缺多秒也合并为一行。
        # If a sequence skip leaves a device time gap, fill from the previous end to this start.
        # Use one row even when the gap spans multiple seconds.
        if gap and start_ns > previous_end:
            rows.append(self._window(previous_end, start_ns, "missing", {}, sample_count=0))
        self.last_start_ns, self.last_end_ns = start_ns, end_ns
        readings = frame["values"]
        if status in ("reset", "error"):
            rows.append(self._window(start_ns, end_ns, "unavailable", {}, invalid=True))
            return tuple(rows)
        names = {counter.name for counter in self.counters}
        if unknown := readings.keys() - names:
            raise ProtocolError(f"采样包含未声明的 Counter / undeclared counters: {sorted(unknown)!r}")
        values: dict[str, Number] = {}
        invalid = []
        # 只接收 int 和有限 float，排除 bool。剔除的值最终保留为 None，实际测得的零照常保存。
        # Accept int and finite float values, excluding bool. Rejected readings become None, and measured zeroes stay intact.
        for name, value in readings.items():
            if type(value) is int or (type(value) is float and math.isfinite(value)):
                values[name] = value
            elif value is not None:
                invalid.append(name)
        if invalid:
            detail = f"non-finite or non-numeric counters: {invalid!r}"
            self._sample_error("invalid_values", seq, detail)
        if status == "ok" and len(values) != len(names) and not invalid:
            self._sample_error("missing_values", seq, "one or more counters have no reading")
        # 全部缺失为 unavailable。有可用值且设备状态降级或有指标缺失时为 partial，完整的 ok 帧为 valid。
        # No usable values means unavailable. Usable values with degraded status or missing readings mean partial.
        # A complete ok sample is valid.
        degraded = status != "ok" or len(values) != len(names)
        quality: WindowStatus = "unavailable" if not values else "partial" if degraded else "valid"
        rows.append(self._window(start_ns, end_ns, quality, values, invalid=degraded))
        return tuple(rows)

    def _window(
        self, start_ns: int, end_ns: int, status: WindowStatus, readings: dict[str, Number],
        *, sample_count: int = 1, invalid: bool = False,
    ) -> WindowRecord:
        """在导出边界将纳秒换算为秒，按 metadata 补齐列，对无读数的项填 None。

        Convert nanoseconds to seconds for export, follow the metadata column order, and fill
        counters without readings with None.
        """
        values = {counter.name: readings.get(counter.name) for counter in self.counters}
        return WindowRecord(
            start_ns / 1_000_000_000, end_ns / 1_000_000_000,
            status, values, sample_count, int(invalid),
            {name: int(value is not None) for name, value in values.items()},
        )

    @property
    def sample_span_s(self) -> float:
        return (self.last_end_ns or 0) / 1_000_000_000
