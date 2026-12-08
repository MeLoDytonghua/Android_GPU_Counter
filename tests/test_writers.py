"""验证 CSV 和 JSON 的输出格式、增量写入与防覆盖行为。

Verify CSV and JSON formats, incremental writes, and overwrite protection.
"""

import codecs
import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from android_gpu_counter.models import CaptureResult, CounterDefinition, WindowRecord
from android_gpu_counter.writers import CsvWriter, JsonWriter, check_output_path


COUNTERS = (
    CounterDefinition("GPU Utilization", "%", "Busy time", True),
    CounterDefinition("Read Total", "MB/s", "Read bandwidth", True),
)
STARTED = "2026-01-02T03:04:05+00:00"
ENDED = "2026-01-02T03:04:06+00:00"


class WriterTests(unittest.TestCase):
    """使用临时目录检查真实文件写入与发布。 / Check real file writes and publication in a temporary directory."""

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.row = WindowRecord(
            1.0, 2.0, "partial", {"Read Total": None, "GPU Utilization": 0}, 1, 1,
            {"Read Total": 0, "GPU Utilization": 1},
        )
        self.result = CaptureResult("partial", "user_stop", 1, ENDED, {"sample_errors": {"partial": 1}})

    def test_csv_bom_original_counter_order_and_null_vs_zero(self):
        # 检查 UTF-8 BOM、原始设备列顺序，以及空白与零的区别。
        # Check the UTF-8 BOM, original device column order, and the distinction between blanks and zeroes.
        path = self.directory / "gpu.csv"
        writer = CsvWriter(path, COUNTERS)
        self.addCleanup(writer.close)
        writer.write(self.row)
        writer.finish(self.result)
        self.assertTrue(path.read_bytes().startswith(codecs.BOM_UTF8))
        with path.open(encoding="utf-8-sig", newline="") as file:
            header, row = csv.reader(file)
        self.assertEqual(header, ["time_ms", "GPU Utilization", "Read Total"])
        self.assertEqual(float(row[0]), 1000.0)
        self.assertIn(row[1], ("0", "0.0"))
        self.assertEqual(row[2], "")

    def test_csv_reserves_time_ms_counter_name(self):
        # Counter 名占用 time_ms 时须在创建文件前拒绝。 / Reject a counter named time_ms before creating a file.
        path = self.directory / "gpu.csv"
        reserved = CounterDefinition("time_ms", "ms", "Reserved column", False)
        with self.assertRaisesRegex(ValueError, "time_ms is reserved in CSV"):
            CsvWriter(path, (*COUNTERS, reserved))
        self.assertFalse(path.exists())

    def test_existing_target_is_not_overwritten_by_preflight_or_writer(self):
        # 预检和写入器都要保护已有目标的字节内容。 / Both preflight and the writers must preserve an existing target's bytes.
        for file_format in ("csv", "json"):
            with self.subTest(file_format=file_format):
                output = self.directory / f"gpu.{file_format}"
                output.write_bytes(b"existing result")
                with self.assertRaises(FileExistsError):
                    check_output_path(output, file_format)
                with self.assertRaises(FileExistsError):
                    if file_format == "csv":
                        CsvWriter(output, COUNTERS)
                    else:
                        JsonWriter(output, {}, STARTED, COUNTERS)
                self.assertEqual(output.read_bytes(), b"existing result")
        self.assertEqual(list(self.directory.glob("*.part")), [])

    def test_stale_json_part_is_not_overwritten(self):
        # 同名 .part 属于已有结果，必须保留。 / A matching .part is an existing artifact and must be preserved.
        output = self.directory / "gpu.json"
        part = output.with_suffix(".json.part")
        part.write_bytes(b"existing staging file")
        with self.assertRaises(FileExistsError):
            check_output_path(output, "json")
        with self.assertRaises(FileExistsError):
            JsonWriter(output, {}, STARTED, COUNTERS)
        self.assertEqual(part.read_bytes(), b"existing staging file")
        self.assertFalse(output.exists())

    def test_json_streams_to_part_and_publishes_complete_document(self):
        # 采集中行只进入 .part，收尾后正式文件包含头部、窗口和汇总。
        # Rows go into .part during capture. After finalization, the published file contains the header, windows, and result.
        output = self.directory / "gpu.json"
        part = output.with_suffix(".json.part")
        device = {"serial": "phone-1", "vendor": "qualcomm", "gpu_model": "Adreno 740"}
        writer = JsonWriter(output, device, STARTED, COUNTERS)
        self.addCleanup(writer.close)
        writer.write(self.row)
        self.assertIn('"Read Total":null', part.read_text(encoding="utf-8"))
        self.assertFalse(output.exists())

        writer.finish(self.result)
        self.assertEqual(writer.path, output)
        self.assertFalse(part.exists())
        document = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "android_gpu_counter.rows.v1")
        self.assertEqual(document["aggregation"], "hardware_counter_interval")
        self.assertEqual(document["scope"], "device")
        self.assertEqual(document["device"], device)
        self.assertEqual(document["counters"], [
            {"name": "GPU Utilization", "unit": "%", "description": "Busy time"},
            {"name": "Read Total", "unit": "MB/s", "description": "Read bandwidth"},
        ])
        self.assertEqual(document["rows"], [{
            "start_s": 1.0, "end_s": 2.0, "status": "partial",
            "values": {"Read Total": None, "GPU Utilization": 0},
            "sample_count": 1, "invalid_sample_count": 1,
            "valid_counts": {"Read Total": 0, "GPU Utilization": 1},
        }])
        self.assertEqual(document["result"], {
            "status": "partial", "stop_reason": "user_stop", "row_count": 1,
            "ended_at": ENDED, "capture": {"sample_errors": {"partial": 1}},
        })

    def test_json_publish_refuses_target_created_after_streaming_started(self):
        # 写入期间若有其他进程创建目标，发布应保留其内容与完整的 .part。
        # If another process creates the target during writing, publication preserves both its contents and the complete .part.
        output = self.directory / "gpu.json"
        writer = JsonWriter(output, {}, STARTED, COUNTERS)
        self.addCleanup(writer.close)
        writer.write(self.row)
        output.write_bytes(b"someone else's result")
        with self.assertRaises(FileExistsError):
            writer.finish(self.result)
        self.assertEqual(output.read_bytes(), b"someone else's result")
        self.assertEqual(writer.path, output.with_suffix(".json.part"))
        staged = json.loads(writer.path.read_text(encoding="utf-8"))
        self.assertEqual(staged["result"]["status"], "partial")
