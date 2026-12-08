"""通过 CLI 入口验证参数、命令调度和默认输出位置。

Verify arguments, command dispatch, and default output locations through the CLI entry point.
"""

import argparse
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from android_gpu_counter.cli import GpuCounterApp, main
from android_gpu_counter.models import CaptureResult, DeviceSummary


class CliTests(unittest.TestCase):
    """以模拟 ADB 和采集会话验证用户可见的命令行行为。

    Verify user-visible CLI behavior with mocked ADB and capture sessions.
    """

    def setUp(self):
        self.parser = GpuCounterApp.create_argument_parser()

    def test_all_subcommands_and_capture_defaults(self):
        # 固定四个子命令及采集的 CSV、重点指标和非 Root 默认值。
        # Pin the four subcommands and the CSV, key-counter, and non-root capture defaults.
        self.assertEqual(
            self.parser.parse_args(["devices"]), argparse.Namespace(command="devices"),
        )
        for command in ("doctor", "counters"):
            with self.subTest(command=command):
                self.assertEqual(
                    self.parser.parse_args([command]),
                    argparse.Namespace(command=command, serial=None, root=False),
                )
        self.assertEqual(
            self.parser.parse_args(["capture"]),
            argparse.Namespace(
                command="capture", serial=None, root=False, output=None, format="csv",
                console="key", debug=False,
            ),
        )

    def test_serial_aliases_and_explicit_root(self):
        # 设备操作命令接受两种序列号参数和显式 --root。
        # Device-specific commands accept both serial spellings and explicit --root.
        for command in ("doctor", "counters", "capture"):
            for flag in ("--serial", "-s"):
                with self.subTest(command=command, flag=flag):
                    args = self.parser.parse_args([command, flag, "phone-1", "--root"])
                    self.assertEqual(args.serial, "phone-1")
                    self.assertTrue(args.root)

    def test_capture_format_console_and_output_options(self):
        # 支持的文件格式和终端显示模式均可与自定义输出、调试组合使用。
        # Each supported format and console mode can be combined with a custom output and debug mode.
        for file_format in ("csv", "json"):
            for console in ("key", "all", "none"):
                with self.subTest(file_format=file_format, console=console):
                    path = Path(f"results/session.{file_format}")
                    args = self.parser.parse_args([
                        "capture", "--output", str(path), "--format", file_format,
                        "--console", console, "--debug",
                    ])
                    self.assertEqual((args.output, args.format, args.console), (path, file_format, console))
                    self.assertTrue(args.debug)

    def test_invalid_arguments_exit_before_adb(self):
        # 无效参数由 argparse 以 2 退出，早于 ADB 初始化。 / Invalid arguments exit with argparse code 2 before ADB setup.
        cases = (
            ([], "required"),
            (["list"], "invalid choice"),
            (["capture", "--format", "xml"], "invalid choice"),
            (["capture", "--console", "quiet"], "invalid choice"),
            (["capture", "--output"], "expected one argument"),
            (["capture", "--ser", "phone-1"], "unrecognized arguments"),
            (["capture", "--raw"], "unrecognized arguments"),
            (["devices", "-s", "phone-1"], "unrecognized arguments"),
            (["doctor", "--debug"], "unrecognized arguments"),
        )
        for argv, detail in cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as stderr:
                with patch("android_gpu_counter.cli.AdbClient") as adb:
                    with self.assertRaises(SystemExit) as raised:
                        main(argv)
                    adb.assert_not_called()
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(detail, stderr.getvalue())

    def test_mismatched_output_suffix_fails_before_device_access(self):
        # 后缀错误须在创目录和访问设备之前报出。 / Reject mismatched suffixes before creating directories or accessing the device.
        with TemporaryDirectory() as directory:
            for path, file_format in (("gpu.json", "csv"), ("gpu.csv", "json"), ("gpu", "csv")):
                with (
                    self.subTest(path=path, file_format=file_format),
                    patch("android_gpu_counter.cli.AdbClient") as adb,
                    redirect_stderr(io.StringIO()) as stderr,
                ):
                    output = Path(directory) / "results" / path
                    status = main(["capture", "--output", str(output), "--format", file_format])
                    self.assertEqual(adb.return_value.mock_calls, [])
                    self.assertEqual(status, 1)
                    self.assertIn(f"output suffix must be .{file_format}", stderr.getvalue())
                    self.assertFalse(output.parent.exists())

    def test_capture_passes_options_and_keeps_debug_under_captures(self):
        # 冻结时间验证默认路径，并确认自定义输出时调试目录仍在 captures 下。
        # Freeze the clock to check the default path and keep the debug directory under captures with custom output.
        result = CaptureResult(
            "completed", "user_stop", 1, "2026-01-02T03:04:06+00:00",
            {"sample_errors": {}, "sample_count": 2, "sample_span_s": 1.0},
        )
        with (
            patch("android_gpu_counter.cli.datetime") as clock,
            patch("android_gpu_counter.cli.AdbClient") as adb,
            patch("android_gpu_counter.cli.CaptureSession") as session,
            redirect_stderr(io.StringIO()),
        ):
            clock.now.return_value = datetime(2026, 1, 2, 3, 4, 5)
            session.return_value.run.return_value = result
            self.assertEqual(main(["capture"]), 0)
            self.assertEqual(main([
                "capture", "-s", "phone-1", "--root", "--format", "json",
                "--output", "elsewhere/gpu.json", "--console", "none", "--debug",
            ]), 0)
        directory = Path("captures/20260102_030405")
        self.assertEqual(
            session.call_args_list[0].args, (directory / "gpu.csv", "csv", "key"),
        )
        self.assertEqual(
            session.call_args_list[0].kwargs, {"serial": None, "root": False, "debug_dir": None},
        )
        session.assert_called_with(
            Path("elsewhere/gpu.json"), "json", "none", serial="phone-1", root=True,
            debug_dir=directory / "debug",
        )
        session.return_value.run.assert_called_with(adb.return_value)

    def test_devices_entry_point_prints_online_and_unavailable_devices(self):
        # 在线设备补充属性，未授权设备仍列出。 / Enrich online devices and still list unauthorized devices.
        online = DeviceSummary("phone-1", "device")
        offline = DeviceSummary("phone-2", "unauthorized")
        with (
            patch("android_gpu_counter.cli.AdbClient") as adb,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            client = adb.return_value
            client.devices.return_value = [online, offline]
            client.describe.return_value = DeviceSummary(
                "phone-1", "device", model="PHB110", android_version="16", abi="arm64-v8a",
            )
            self.assertEqual(main(["devices"]), 0)
            client.describe.assert_called_once_with(online)
        self.assertIn("phone-1,device,PHB110,16,arm64-v8a", stdout.getvalue())
        self.assertIn("phone-2,unauthorized,,,", stdout.getvalue())
