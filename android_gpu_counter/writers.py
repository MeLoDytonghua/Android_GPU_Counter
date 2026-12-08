"""流式采集文件和调试归档。 / Streaming capture files and debug archive."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .models import INTERVAL_MS, CaptureResult, CounterDefinition, WindowRecord


def timestamp() -> str:
    """返回带时区的 UTC 时间，用于会话和消息时间戳。 / Return a timezone-aware UTC timestamp for sessions and messages."""
    return datetime.now(timezone.utc).isoformat()


def json_line(value: object) -> str:
    """生成单行标准 JSON，拒绝 NaN 和 Infinity。 / Serialize one line of standard JSON and reject NaN and Infinity."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def check_output_path(output: Path, file_format: str) -> None:
    """访问设备前校验格式后缀，拒绝已有目标或 JSON 的同名 .part，包括悬空符号链接。
    写入器的独占创建与发布检查继续保护预检之后的并发冲突。

    Before accessing the device, validate the suffix and reject an existing target or matching
    JSON .part, including dangling symlinks. Exclusive creation and publication protect against
    races after preflight.
    """
    if output.suffix.lower() != f".{file_format}":
        raise ValueError(f"输出后缀须匹配 --format / output suffix must be .{file_format}")
    paths = [output]
    if file_format == "json":
        paths.append(output.with_name(output.name + ".part"))
    for path in paths:
        if os.path.lexists(path):
            raise FileExistsError(f"拒绝覆盖已有文件 / output already exists: {path}")
    output.parent.mkdir(parents=True, exist_ok=True)


class CsvWriter:
    """独占创建带 UTF-8 BOM 的 CSV，首列保留给 time_ms，其余列使用设备顺序与原名。

    Exclusively create a UTF-8 CSV with BOM. Reserve the first column for time_ms, and use
    the original device order and names for the remaining columns.
    """

    def __init__(self, output: Path, counters: tuple[CounterDefinition, ...]) -> None:
        self.names = [counter.name for counter in counters]
        if "time_ms" in self.names:
            raise ValueError(
                "Counter 名称与 time_ms 冲突，请使用 --format json / time_ms is reserved in CSV"
            )
        self.file = output.open("x", encoding="utf-8-sig", newline="")
        self.path = output
        self.writer = csv.writer(self.file)
        try:
            self.writer.writerow(["time_ms", *self.names])
            self.file.flush()
        except (OSError, UnicodeError):
            self.close()
            raise

    def write(self, record: WindowRecord) -> None:
        """逐行刷新，None 写为空白，数字零照常保存。 / Flush each row, writing blanks for None and preserving zeroes."""
        self.writer.writerow([record.time_ms, *(record.values[name] for name in self.names)])
        self.file.flush()

    def finish(self, result: CaptureResult) -> None:
        self.close()

    def close(self) -> None:
        self.file.close()


class JsonWriter:
    """独占创建 .part，依次流式写入头部、rows 数组和 result。完整文档写完后才发布。

    Exclusively create .part and stream the header, rows array, and result in order. Publish
    only after the entire document is written.
    """

    def __init__(
        self, output: Path, device: dict[str, object], started_at: str,
        counters: tuple[CounterDefinition, ...],
    ) -> None:
        self.output = output
        if os.path.lexists(output):
            raise FileExistsError(f"拒绝覆盖已有文件 / output already exists: {output}")
        self.path = output.with_name(output.name + ".part")
        header = {
            "schema": "android_gpu_counter.rows.v1",
            "aggregation": "hardware_counter_interval",
            "scope": "device",
            "device": device,
            "started_at": started_at,
            "report_interval": INTERVAL_MS / 1000,
            "counters": [
                {"name": item.name, "unit": item.unit, "description": item.description}
                for item in counters
            ],
        }
        self.file = self.path.open("x", encoding="utf-8", newline="\n")
        self.first_row = True
        try:
            self.file.write(json_line(header)[:-1] + ',"rows":[\n')
            self.file.flush()
        except (OSError, UnicodeError):
            self.close()
            raise

    def write(self, record: WindowRecord) -> None:
        """逐条追加窗口，保留质量字段与 null。 / Append windows one at a time, including quality fields and nulls."""
        prefix = "" if self.first_row else ","
        self.file.write(prefix + json_line(asdict(record)) + "\n")
        self.file.flush()
        self.first_row = False

    def finish(self, result: CaptureResult) -> None:
        """完成文档后提交目标文件。 / Publish the target only after the document has been closed."""
        footer = {
            "status": result.status,
            "stop_reason": result.stop_reason,
            "row_count": result.row_count,
            "ended_at": result.ended_at,
            "capture": result.capture,
        }
        self.file.write('],"result":' + json_line(footer) + "}\n")
        self.close()
        staging = self.path
        # Windows 的 rename 在目标已存在时失败。POSIX 用原子硬链接拒绝覆盖，发布后移除 .part。
        # Windows rename fails if the target exists. On POSIX, use an atomic hard link to reject replacement,
        # then remove .part after publication.
        if os.name == "nt":
            staging.rename(self.output)
            self.path = self.output
        else:
            os.link(staging, self.output)
            self.path = self.output
            staging.unlink()

    def close(self) -> None:
        self.file.close()


class DebugRecorder:
    """在 --debug 模式独占创建归档目录，session.json 保存设置和状态，messages.jsonl
    按主机接收顺序保存协议行、stdout 噪声和 stderr 等原始文本。

    In --debug mode, create a fresh archive directory. session.json stores settings and status,
    and messages.jsonl preserves protocol lines, stdout noise, stderr, and other text in host receive order.
    """

    def __init__(self, directory: Path, settings: dict[str, object]) -> None:
        directory.mkdir(parents=True, exist_ok=False)
        self.directory = directory
        self.session = {
            "schema": "android_gpu_counter.debug.v1", **settings, "status": "recording",
        }
        self.message_count = 0
        with (directory / "session.json").open("x", encoding="utf-8", newline="\n") as file:
            file.write(json_line(self.session) + "\n")
        self.messages = (directory / "messages.jsonl").open("x", encoding="utf-8", newline="\n")

    def record(self, event: str, line: str) -> None:
        """为原始行附上主机接收时间、事件类型和归档序号。

        Annotate the original line with its host receive time, event type, and archive sequence number.
        """
        payload = {
            "seq": self.message_count, "received_at": timestamp(), "event": event, "line": line,
        }
        self.messages.write(json_line(payload) + "\n")
        self.messages.flush()
        self.message_count += 1

    def finish(self, result: CaptureResult, device: dict[str, object], *, complete: bool) -> None:
        """先关闭消息流，再用完整的 session.json.part 原子刷新本会话的 session.json。

        Close the message stream first, then atomically refresh this session's session.json
        with the completed session.json.part.
        """
        self.messages.close()
        manifest = {
            **self.session, "status": "closed" if complete else "incomplete", "device": device,
            "ended_at": result.ended_at, "capture_status": result.status,
            "stop_reason": result.stop_reason,
            "message_count": self.message_count, "capture": result.capture,
        }
        staging = self.directory / "session.json.part"
        with staging.open("x", encoding="utf-8", newline="\n") as file:
            file.write(json_line(manifest) + "\n")
        staging.replace(self.directory / "session.json")
