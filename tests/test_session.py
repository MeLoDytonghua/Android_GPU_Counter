"""用模拟 ADB 与真实本地管道验证采集停机、结果落盘和调试归档。

Use mocked ADB and real local pipes to verify capture shutdown, result files, and debug archives.
"""

import io
import json
import signal
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from android_gpu_counter.adb import AdbClient
from android_gpu_counter.cli import main
from android_gpu_counter.models import DeviceSummary
from android_gpu_counter.pipeline import ProtocolParser
from android_gpu_counter.session import CaptureSession

from fixtures import baseline, metadata, readings, sample, summary, wire


DRIVER_STDOUT = 'kgsl: stray log {"type":"sample"}\n'
DRIVER_STDERR = '@AGC {"type":"driver diagnostic"}\n'

# 只有收到完整停止命令和 EOF 才返回汇总。 / Send the summary only after the exact stop line and EOF.
COLLECTOR = """
import sys

sys.stdout.buffer.write(sys.argv[1].encode("utf-8"))
sys.stdout.buffer.flush()
sys.stderr.buffer.write(sys.argv[2].encode("utf-8"))
sys.stderr.buffer.flush()
if len(sys.argv) > 3:
    command = sys.stdin.buffer.read()
    if command != b"stop\\n":
        sys.exit("unexpected stop command: " + repr(command))
    sys.stdout.buffer.write(sys.argv[3].encode("utf-8"))
    sys.stdout.buffer.flush()
"""


class CaptureSessionTests(unittest.TestCase):
    """以本地子进程模拟设备端采集器，验证主机采集生命周期。

    Use a local subprocess as the device collector to exercise the host capture lifecycle.
    """

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.client = Mock(spec=AdbClient)
        self.device = DeviceSummary("phone-1", "device", abi="arm64-v8a")
        self.client.select.return_value = self.device
        self.client.describe.return_value = self.device
        self.client.has_su.return_value = True
        self.client.collector_path.return_value = Path("bin/arm64-v8a/android_gpu_collector")
        self.client.deploy.return_value = False
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch("android_gpu_counter.session.IDLE_TIMEOUT_S", 5.0))

    def start_fake_collector(self, frames, *, stop_summary=None, noise=False):
        """启动带真实 stdin、stdout、stderr 的夹具进程，并注册兜底清理。

        Launch the fixture process with real stdin, stdout, and stderr pipes and register fallback cleanup.
        """
        stdout = (DRIVER_STDOUT if noise else "") + "".join(wire(frame) for frame in frames)
        argv = [sys.executable, "-X", "utf8", "-c", COLLECTOR, stdout, DRIVER_STDERR if noise else ""]
        if stop_summary is not None:
            argv.append(wire(stop_summary))
        process = subprocess.Popen(
            argv, cwd=self.directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        def close_process():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()

        self.addCleanup(close_process)
        self.client.start_capture.return_value = process
        return process

    def make_session(self, console="none", filename="gpu.json"):
        """创建输出到独立临时目录的 JSON 会话。 / Create a JSON capture session in the test's temporary directory."""
        return CaptureSession(
            self.directory / filename, "json", console, serial=None, root=False, debug_dir=None,
        )

    def read_result(self, output):
        """读取已发布文件，同时确认结果格式和暂存文件清理。 / Read the published file and check its schema and staging cleanup."""
        self.assertTrue(output.is_file())
        self.assertEqual(list(self.directory.rglob("*.part")), [])
        document = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "android_gpu_counter.rows.v1")
        return document

    def test_both_collectors_handle_sigint_and_wait_for_summary(self):
        # 两种后端都须收到停止命令和 EOF 后返回汇总，主机会话等待其正常退出。
        # For both backends, the fixture returns a summary only after the stop command and EOF, and the host waits for clean exit.
        for vendor, count in (("qualcomm", 10), ("mali", 16)):
            with self.subTest(vendor=vendor), redirect_stdout(io.StringIO()) as stdout:
                info = metadata(vendor)
                values = readings(info)
                tail = summary(3, 2)
                process = self.start_fake_collector(
                    [info, baseline(), sample(1, "ok", values), sample(2, "ok", values)], stop_summary=tail,
                )
                session = self.make_session("key", f"{vendor}.json")
                write = session._write
                previous_handler = signal.getsignal(signal.SIGINT)

                def write_and_stop(row):
                    write(row)
                    if row.end_s == 2.0:
                        signal.raise_signal(signal.SIGINT)

                # 在主线程处理第二行时触发信号。 / Raise SIGINT on the main thread after saving row two.
                with patch.object(session, "_write", side_effect=write_and_stop):
                    result = session.run(self.client)
                self.assertIs(signal.getsignal(signal.SIGINT), previous_handler)
                self.client.start_capture.assert_called_with(self.device, None, raw=False)
                self.client.root_mode.assert_not_called()
                self.assertTrue(process.stdin.closed)
                self.assertEqual(process.returncode, 0)
                self.assertEqual((result.status, result.stop_reason, result.row_count), ("completed", "user_stop", 2))
                self.assertFalse(result.capture["forced_stop"])
                self.assertEqual(
                    result.capture["collector_summary"], {key: tail[key] for key in tail if key != "type"},
                )
                document = self.read_result(result.path)
                self.assertEqual(document["device"]["serial"], "phone-1")
                self.assertEqual(document["device"]["collector_abi"], "arm64-v8a")
                self.assertEqual(document["device"]["vendor"], vendor)
                self.assertEqual([counter["name"] for counter in document["counters"]], list(values))
                self.assertEqual(len(document["counters"]), count)
                self.assertEqual([row["values"] for row in document["rows"]], [values, values])
                self.assertEqual(document["result"]["status"], "completed")
                self.assertEqual(document["result"]["stop_reason"], "user_stop")
                shown = {item["name"]: values[item["name"]] for item in info["counters"] if item["is_key"]}
                console_rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
                self.assertEqual([row["values"] for row in console_rows], [shown, shown])

    def test_cli_debug_archives_raw_readings_and_driver_noise(self):
        # 调试归档保留原始文本与大整数，正常结果只包含处理后的指标。
        # Keep original lines and large integers in the debug archive, and only processed counters in the result.
        info = metadata()
        values = readings(info)
        values["Read Total"] = None
        first_raw = {"SP_BUSY_CYCLES": 2**54 + 3}
        second_raw = {"SP_BUSY_CYCLES": 21, "gpubusy_busy": 0}
        frames = [
            info, baseline(raw=first_raw),
            sample(1, "partial", values, raw=second_raw, error="Hardware counter reset"),
            summary(2, 1),
        ]
        self.start_fake_collector(frames, noise=True)
        with chdir(self.directory), patch("android_gpu_counter.cli.AdbClient", return_value=self.client):
            status = main([
                "capture", "--format", "json", "--console", "none", "--debug",
                "--output", "results/gpu.json",
            ])
        self.assertEqual(status, 1)
        self.client.start_capture.assert_called_once_with(self.device, None, raw=True)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertIn("[adb stdout] " + DRIVER_STDOUT.strip(), self.stderr.getvalue())
        self.assertIn("[adb stderr] " + DRIVER_STDERR.strip(), self.stderr.getvalue())
        debug, = self.directory.glob("captures/*/debug")
        self.assertEqual({file.name for file in debug.iterdir()}, {"session.json", "messages.jsonl"})
        manifest = json.loads((debug / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "android_gpu_counter.debug.v1")
        self.assertEqual((manifest["status"], manifest["capture_status"], manifest["raw"]), ("closed", "partial", True))
        output = self.directory / "results" / "gpu.json"
        self.assertEqual(Path(manifest["output"]), output.resolve())
        messages = [
            json.loads(line) for line in (debug / "messages.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(manifest["message_count"], len(frames) + 2)
        self.assertEqual([item["seq"] for item in messages], list(range(len(frames) + 2)))
        self.assertEqual([item["line"] for item in messages if item["event"] == "stdout_noise"], [DRIVER_STDOUT])
        self.assertEqual([item["line"] for item in messages if item["event"] == "stderr"], [DRIVER_STDERR])
        protocol = [ProtocolParser.parse(item["line"]) for item in messages if item["event"] == "protocol"]
        self.assertEqual(protocol, frames)
        self.assertEqual([frame["raw"] for frame in protocol if frame["type"] == "sample"], [first_raw, second_raw])
        document = self.read_result(output)
        self.assertEqual(document["result"]["status"], "partial")
        self.assertEqual(document["result"]["capture"]["sample_errors"], {"partial": 1})
        row, = document["rows"]
        self.assertEqual(row["values"], values)
        self.assertEqual(row["status"], "partial")
        self.assertNotIn("raw", row)

    def test_no_valid_readings_publishes_failed_json(self):
        # 全窗无有效读数仍发布结果，状态为 failed。 / Publish the result as failed even when every reading is unavailable.
        info = metadata("mali")
        values = dict.fromkeys(readings(info))
        self.start_fake_collector([
            info, baseline(), sample(1, "error", values, error="device read failed"),
            summary(2, 0, 1, reason="error"),
        ])
        result = self.make_session().run(self.client)
        self.assertEqual((result.status, result.stop_reason, result.row_count), ("failed", "error", 1))
        document = self.read_result(result.path)
        self.assertEqual(document["result"]["status"], "failed")
        self.assertFalse(document["result"]["capture"]["has_values"])
        self.assertEqual(document["result"]["capture"]["sample_errors"], {"error": 1})
        self.assertEqual(document["rows"][0]["status"], "unavailable")
        self.assertEqual(document["rows"][0]["values"], values)

    def test_protocol_error_preserves_rows_already_written_and_retains_summary(self):
        # 重复 metadata 中断后续采样写入，保留已写行和最终汇总。
        # Repeated metadata stops new rows from being written while preserving saved rows and the final summary.
        original = metadata()
        other = metadata("mali")
        values = readings(original)
        tail = summary(3, 2)
        self.start_fake_collector([
            original, baseline(), sample(1, "ok", values), other, sample(2, "ok", readings(other)), tail,
        ])
        result = self.make_session().run(self.client)
        self.assertEqual((result.status, result.stop_reason, result.row_count), ("partial", "capture_error", 1))
        document = self.read_result(result.path)
        self.assertEqual(document["device"]["vendor"], "qualcomm")
        self.assertEqual([row["values"] for row in document["rows"]], [values])
        capture = document["result"]["capture"]
        self.assertIn("repeated capture metadata", capture["errors"][0])
        self.assertEqual(capture["collector_summary"]["sample_count"], 3)

    def test_broken_stdout_pipe_does_not_interrupt_file_writes(self):
        # 预览流断开仅记录终端错误，结果文件照常完成。 / A broken preview stream records a console error and still completes the result.
        info = metadata("mali")
        values = readings(info)
        self.start_fake_collector([
            info, baseline(), sample(1, "ok", values), sample(2, "ok", values), summary(3, 2),
        ])
        terminal = Mock(spec=io.TextIOBase)
        terminal.write.side_effect = BrokenPipeError("closed terminal")
        with redirect_stdout(terminal):
            result = self.make_session("all").run(self.client)
        terminal.write.assert_called_once()
        self.assertEqual((result.status, result.row_count), ("completed", 2))
        self.assertEqual(result.capture["console_error"], "closed terminal")
        self.assertIn("console output closed: closed terminal", self.stderr.getvalue())
        document = self.read_result(result.path)
        self.assertEqual([row["values"] for row in document["rows"]], [values, values])
