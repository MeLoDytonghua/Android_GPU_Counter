"""为两种 GPU 后端构造可重复的 AGC 元数据、采样与汇总。

Build repeatable AGC metadata, samples, and summaries for both GPU backends.
"""

import json


SECOND_NS = 1_000_000_000
QCOM_COUNTERS = (
    ("GPU Utilization", "%", True),
    ("GPU Bus Busy", "%", True),
    ("Shaders Busy", "%", True),
    ("Read Total", "MB/s", True),
    ("Write Total", "MB/s", True),
    ("Texture L2 Miss", "%", True),
    ("Stalled on System Memory", "%", True),
    ("Pre-Clipped Polygons", "K/s", False),
    ("Vertices Shaded", "K/s", False),
    ("Fragments Shaded", "K/s", False),
)
MALI_COUNTERS = (
    ("Non-Fragment", "%", True),
    ("Fragment", "%", True),
    ("Overdraw", "fragments/pixel", True),
    ("Pixels Throughput", "cycles/pixel", False),
    ("Bus Read", "MB/s", True),
    ("Bus Write", "MB/s", True),
    ("L2 Load/Store", "MB/s", False),
    ("L2 Texture", "MB/s", False),
    ("Input Primitives", "count/s", False),
    ("Visible Primitives", "count/s", False),
    ("Culled Primitives", "count/s", False),
    ("Shader Cycles", "cycles/s", True),
    ("Shader Fragment Cycles", "cycles/s", False),
    ("Shader Arithmetic Cycles", "cycles/s", False),
    ("Shader Load/Store Cycles", "cycles/s", False),
    ("Shader Texture Cycles", "cycles/s", False),
)


def metadata(vendor="qualcomm"):
    """生成所选后端的身份和有序指标定义。 / Build the selected backend's identity and ordered counter definitions."""
    if vendor == "qualcomm":
        model, gpu_id, arch, backend = "Adreno 740", "0x43050a01", "A7xx", "kgsl"
        counters = QCOM_COUNTERS
    elif vendor == "mali":
        model = "Immortalis-G720"
        gpu_id, arch, backend = "0xc0000000", "5th Generation", "kinstr_prfcnt"
        counters = MALI_COUNTERS
    else:
        raise ValueError(vendor)
    return {
        "type": "metadata", "protocol_version": "1", "collector_version": "0.1.0",
        "vendor": vendor, "gpu_model": model, "gpu_id": gpu_id,
        "architecture": arch, "backend": backend, "interval_ms": 1000,
        "counters": [
            {"name": name, "unit": unit, "description": name, "is_key": key}
            for name, unit, key in counters
        ],
    }


def readings(info):
    """按指标顺序生成确定值，首项为真实的零。 / Generate deterministic readings in counter order, starting with a valid zero."""
    return {item["name"]: index for index, item in enumerate(info["counters"])}


def baseline(**extra):
    """生成序号和时间均为零的基线，可覆盖字段以模拟异常。

    Build the zero-sequence, zero-time baseline with field overrides for invalid input cases.
    """
    return {
        "type": "sample", "seq": 0, "timestamp_ns": 0, "interval_ns": 0,
        "status": "baseline", "error": None, "values": {}, **extra,
    }


def sample(seq, status, values, **extra):
    """默认生成一秒窗口，可覆盖时间等字段。 / Build a one-second sample by default, with overrides for timing and other fields."""
    return {
        "type": "sample", "seq": seq, "timestamp_ns": seq * SECOND_NS,
        "interval_ns": SECOND_NS, "status": status, "error": None, "values": values,
        **extra,
    }


def summary(count, valid, errors=0, *, reason="stdin_stop"):
    """按指定计数和停止原因构造设备汇总。 / Build a device summary with the given counts and stop reason."""
    return {
        "type": "summary", "stop_reason": reason, "sample_count": count,
        "valid_samples": valid, "error_samples": errors,
    }


def wire(frame):
    """用精确前缀和换行封装协议行。 / Wrap a frame with the exact prefix and a newline."""
    return "@AGC " + json.dumps(frame) + "\n"
