"""验证 AGC 文本解码、采集状态机以及窗口质量与时间。

Verify AGC text decoding, the capture state machine, and window quality and timing.
"""

import unittest

from android_gpu_counter.pipeline import CapturePipeline, CollectorError, ProtocolError, ProtocolParser

from fixtures import MALI_COUNTERS, QCOM_COUNTERS, SECOND_NS, baseline, metadata, readings, sample, summary, wire


class ProtocolParserTests(unittest.TestCase):
    """覆盖协议帧与普通输出的边界。 / Cover the boundary between protocol frames and ordinary output."""

    def test_only_exact_prefix_marks_a_frame(self):
        # 只有行首精确的 @AGC 加空格才进入解码。 / Decode only lines starting with the exact @AGC prefix and space.
        frame = summary(3, 2)
        self.assertEqual(ProtocolParser.parse(wire(frame)), frame)
        for line in ("driver warning\n", '{"type":"summary"}\n', " @AGC {}\n", "@AGC\t{}\n"):
            with self.subTest(line=line):
                self.assertIsNone(ProtocolParser.parse(line))

    def test_rejects_invalid_json_missing_type_and_duplicate_keys(self):
        # JSON 结构、type 类型和嵌套键唯一性都必须校验。
        # Validate JSON structure, the type field, and uniqueness of nested keys.
        cases = (
            ("@AGC {", "invalid AGC JSON"),
            ("@AGC []", "string type"),
            ('@AGC {"type":3}', "string type"),
            ('@AGC {"type":"sample","values":{"Read Total":1,"Read Total":2}}', "duplicate JSON key"),
        )
        for line, error in cases:
            with self.subTest(line=line), self.assertRaisesRegex(ProtocolError, error):
                ProtocolParser.parse(line)


class CapturePipelineTests(unittest.TestCase):
    """用合成设备帧验证窗口输出和错误统计。 / Verify windows and error counts with synthetic device frames."""

    def setUp(self):
        self.errors = []
        self.pipeline = CapturePipeline(self.errors.append)

    def feed(self, frame):
        """经真实文本解析后把夹具送入状态机。 / Feed fixtures through the text parser into the state machine."""
        return self.pipeline.consume(ProtocolParser.parse(wire(frame)))

    def test_both_backends_keep_counter_order_and_window_quality(self):
        # 两种后端都保留指标顺序，并输出完整、降级与无可用值的窗口。
        # Both backends retain counter order and produce valid, partial, and unavailable windows.
        for vendor, definitions in (("qualcomm", QCOM_COUNTERS), ("mali", MALI_COUNTERS)):
            with self.subTest(vendor=vendor):
                self.pipeline = CapturePipeline(self.errors.append)
                self.errors.clear()
                info = metadata(vendor)
                values = readings(info)
                names = list(values)
                absent, null = names[-2:]
                partial = dict(values)
                del partial[absent]
                partial[null] = None
                self.assertEqual(self.feed(info), ())
                self.assertEqual(
                    tuple((item.name, item.unit, item.is_key) for item in self.pipeline.counters),
                    definitions,
                )
                self.assertEqual(self.feed(baseline()), ())
                valid, = self.feed(sample(1, "ok", values))
                degraded, = self.feed(sample(2, "partial", partial, error="Hardware counter reset"))
                no_values = dict.fromkeys(values)
                reset, = self.feed(sample(3, "reset", no_values, error="Hardware counter reset"))
                error, = self.feed(sample(4, "error", no_values, error="driver read failed"))
                self.assertEqual(self.feed(summary(5, 2, 2, reason="error")), ())

                self.assertEqual(
                    [(row.start_s, row.end_s, row.status, row.sample_count, row.invalid_sample_count)
                     for row in (valid, degraded, reset, error)],
                    [(0, 1, "valid", 1, 0), (1, 2, "partial", 1, 1),
                     (2, 3, "unavailable", 1, 1), (3, 4, "unavailable", 1, 1)],
                )
                self.assertEqual(list(valid.values), names)
                self.assertEqual(valid.values, values)
                self.assertEqual(valid.valid_counts, dict.fromkeys(names, 1))
                self.assertEqual(degraded.values, {**values, absent: None, null: None})
                self.assertEqual(degraded.valid_counts, {**valid.valid_counts, absent: 0, null: 0})
                for row in (reset, error):
                    self.assertEqual(row.values, no_values)
                    self.assertEqual(row.valid_counts, dict.fromkeys(names, 0))
                self.assertEqual(self.pipeline.sample_count, 5)
                self.assertEqual(self.pipeline.baseline_count, 1)
                self.assertEqual(self.pipeline.sample_span_s, 4.0)
                self.assertEqual(self.pipeline.sample_errors, {"partial": 1, "reset": 1, "error": 1})
                self.assertTrue(any("Hardware counter reset" in line for line in self.errors))
                self.assertTrue(any("driver read failed" in line for line in self.errors))

    def test_non_finite_and_non_numeric_values_are_rejected_per_counter(self):
        # 逐个丢弃非法值并保留同窗的合法读数，包括零。 / Drop bad readings individually and keep usable values, including zero.
        info = metadata()
        values = readings(info)
        names = list(values)
        invalid = dict(zip(names[1:6], (float("nan"), float("inf"), float("-inf"), True, "42")))
        self.feed(info)
        self.feed(baseline())
        row, = self.feed(sample(1, "ok", {**values, **invalid}))
        self.assertEqual(row.status, "partial")
        self.assertEqual(row.invalid_sample_count, 1)
        self.assertEqual(row.values, {**values, **dict.fromkeys(invalid)})
        self.assertEqual(row.values[names[0]], 0)
        self.assertEqual(row.valid_counts, {**dict.fromkeys(names, 1), **dict.fromkeys(invalid, 0)})
        self.assertEqual(self.pipeline.sample_errors, {"invalid_values": 1})
        self.assertIn("non-finite or non-numeric", self.errors[0])

    def test_ok_frame_with_missing_readings_is_degraded(self):
        # ok 帧中缺列也要标记 partial。 / An ok frame with a missing reading still yields a partial window.
        info = metadata()
        values = readings(info)
        name = next(reversed(values))
        self.feed(info)
        self.feed(baseline())
        del values[name]
        row, = self.feed(sample(1, "ok", values))
        self.assertEqual(row.status, "partial")
        self.assertIsNone(row.values[name])
        self.assertEqual(row.valid_counts[name], 0)
        self.assertEqual(self.pipeline.sample_errors, {"missing_values": 1})

    def test_sequence_and_timestamp_gap_emits_one_empty_second(self):
        # 序号跳过且设备时间空了一秒时补一行 missing，下一窗保持原始时间。
        # A skipped sequence with a one-second time gap yields one missing row and preserves the next window's timing.
        info = metadata()
        values = readings(info)
        self.feed(info)
        self.feed(baseline())
        self.feed(sample(1, "ok", values))
        missing, resumed = self.feed(sample(3, "ok", values))
        self.assertEqual((missing.start_s, missing.end_s, missing.time_ms), (1.0, 2.0, 1000.0))
        self.assertEqual(missing.status, "missing")
        self.assertEqual((missing.sample_count, missing.invalid_sample_count), (0, 0))
        self.assertEqual(missing.values, dict.fromkeys(values))
        self.assertEqual(missing.valid_counts, dict.fromkeys(values, 0))
        self.assertEqual((resumed.start_s, resumed.end_s, resumed.status), (2.0, 3.0, "valid"))
        self.assertEqual(resumed.values, values)
        self.assertEqual(self.pipeline.missing_samples, 1)
        self.assertEqual(self.pipeline.sample_errors, {"missing_sequence": 1})

    def test_uses_device_timing_and_rejects_duplicate_or_backwards_samples(self):
        # 使用设备实报时间，丢弃重复序号、倒退时间和零时长。
        # Use reported device times and drop duplicate sequences, backwards timestamps, and zero durations.
        info = metadata()
        values = readings(info)
        self.feed(info)
        self.feed(baseline())
        row, = self.feed(sample(
            1, "ok", values, timestamp_ns=1_250_000_000, interval_ns=SECOND_NS,
        ))
        self.assertEqual((row.start_s, row.end_s, row.time_ms), (0.25, 1.25, 250.0))
        self.assertEqual(self.feed(sample(1, "ok", values)), ())
        self.assertEqual(self.feed(sample(2, "ok", values, timestamp_ns=SECOND_NS)), ())
        self.assertEqual(self.feed(sample(3, "ok", values, interval_ns=0)), ())
        self.assertEqual(self.pipeline.sample_errors, {"out_of_order_sequence": 1, "invalid_timing": 2})
        self.assertEqual(self.pipeline.sample_span_s, 1.25)

    def test_metadata_change_cannot_replace_counter_definitions(self):
        # 首帧 metadata 锁定指标定义，后续定义不得替换。 / The first metadata locks the counter definitions against replacement.
        original = metadata("qualcomm")
        self.feed(original)
        self.feed(baseline())
        with self.assertRaisesRegex(ProtocolError, "repeated capture metadata"):
            self.feed(metadata("mali"))
        self.assertEqual(self.pipeline.metadata, original)
        self.assertEqual(len(self.pipeline.counters), 10)

    def test_rejects_incompatible_metadata(self):
        # 不兼容的协议版本、周期或重复指标不会建立采集状态。
        # Reject incompatible protocol versions, intervals, and duplicate counters before locking metadata.
        for changes, error in (
            ({"protocol_version": "2"}, "unsupported protocol version"),
            ({"interval_ms": 500}, "expected 1000"),
            ({"counters": metadata()["counters"][:1] * 2}, "duplicate counter"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ProtocolError, error):
                self.feed({**metadata(), **changes})
        self.assertIsNone(self.pipeline.metadata)

    def test_requires_metadata_then_baseline_and_declared_counter_names(self):
        # 强制 metadata、baseline 和 sample 的顺序，并拒绝未声明指标。
        # Require metadata, baseline, and samples in order, and reject undeclared counters.
        info = metadata()
        values = readings(info)
        with self.assertRaisesRegex(ProtocolError, "frame before metadata"):
            self.feed(baseline())
        self.feed(info)
        with self.assertRaisesRegex(ProtocolError, "missing baseline"):
            self.feed(sample(1, "ok", values))
        with self.assertRaisesRegex(ProtocolError, "invalid baseline"):
            self.feed(baseline(interval_ns=1))
        self.feed(baseline())
        with self.assertRaisesRegex(ProtocolError, "undeclared counters"):
            self.feed(sample(1, "ok", {**values, "Unknown Counter": 1}))

    def test_raw_mode_requires_a_raw_object(self):
        # 调试模式的 baseline 也必须带 raw 对象。 / Debug mode requires a raw object even on baseline.
        self.pipeline = CapturePipeline(self.errors.append, expect_raw=True)
        self.feed(metadata())
        for frame in (baseline(), baseline(raw=[])):
            with self.subTest(frame=frame), self.assertRaisesRegex(ProtocolError, "invalid frame fields"):
                self.feed(frame)
        self.assertEqual(self.feed(baseline(raw={"SP_BUSY_CYCLES": 42})), ())

    def test_summary_validation_and_trailing_missing_samples(self):
        # 汇总计数须自洽，尾部缺样只计数，合法汇总结束采集。
        # Require consistent summary counts, count trailing gaps without rows, and close the stream on a valid summary.
        info = metadata()
        self.feed(info)
        self.feed(baseline())
        self.feed(sample(1, "ok", readings(info)))
        with self.assertRaisesRegex(ProtocolError, "inconsistent collector summary counts"):
            self.feed(summary(2, 5))
        self.assertIsNone(self.pipeline.summary)
        self.assertEqual(self.feed(summary(3, 2)), ())
        self.assertEqual(self.pipeline.missing_samples, 1)
        self.assertEqual(self.pipeline.sample_errors, {"missing_sequence": 1})
        self.assertIn("1 trailing sample", self.errors[0])
        with self.assertRaisesRegex(ProtocolError, "frame after summary"):
            self.feed(sample(2, "ok", readings(info)))

    def test_collector_error_frame_reports_original_code(self):
        # 保留设备错误码和对应诊断。 / Preserve the collector's error code and diagnostic details.
        frame = {
            "type": "error", "stage": "init", "error_code": "permission_denied",
            "message": "open /dev/mali0: Permission denied",
        }
        with self.assertRaisesRegex(CollectorError, "init.*open /dev/mali0") as raised:
            self.feed(frame)
        self.assertEqual(raised.exception.code, "permission_denied")
