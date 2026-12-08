"""采集 Android 全设备 GPU Counter，按 Ctrl+C 保存。 / Capture device-wide Android GPU counters."""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from .adb import AdbClient, AdbError
from .pipeline import CollectorError
from .session import (
    CaptureSession, prepare_device, print_check, print_error, print_status, probe_device,
)
from .writers import json_line


class GpuCounterApp:
    """解析参数并调度设备命令。 / Parse arguments and dispatch device commands."""

    @staticmethod
    def create_argument_parser() -> argparse.ArgumentParser:
        """定义公开命令及选项。 / Define public commands and options."""
        parser = argparse.ArgumentParser(
            description=__doc__, allow_abbrev=False,
            epilog="建议流程 / Workflow: devices → doctor → counters → capture；Ctrl+C 停止录制。",
        )
        commands = parser.add_subparsers(dest="command", required=True, title="命令 / Commands")
        commands.add_parser("devices", allow_abbrev=False, help="列出设备 / list devices")
        doctor = commands.add_parser(
            "doctor", allow_abbrev=False, help="检查采集环境 / check prerequisites",
        )
        counters = commands.add_parser(
            "counters", allow_abbrev=False, help="查看设备指标 / list device counters",
        )
        capture = commands.add_parser(
            "capture", allow_abbrev=False, help="持续采集，Ctrl+C 保存 / capture until Ctrl+C",
        )
        for command in (doctor, counters, capture):
            command.add_argument(
                "--serial", "-s", metavar="SERIAL", help="ADB 设备序列号 / ADB device serial",
            )
            command.add_argument(
                "--root", action="store_true", help="显式使用设备 su / explicitly use device su",
            )
        capture.add_argument(
            "--output", metavar="PATH", type=Path,
            help="输出路径 / output path (default: captures/<timestamp>/gpu.<format>)",
        )
        capture.add_argument(
            "--format", choices=("csv", "json"), default="csv",
            help="结果格式 / output format (default: csv)",
        )
        capture.add_argument(
            "--console", choices=("key", "all", "none"), default="key",
            help="终端显示方式 / console counters (default: key)",
        )
        capture.add_argument(
            "--debug", action="store_true", help="保存原始设备消息 / archive raw device messages",
        )
        return parser

    def run(self, argv: Sequence[str] | None = None) -> int:
        """按解析后的子命令调度。成功返回 0，运行失败返回 1，参数错误由 argparse 以 2 退出。
        capture 只有 completed 返回 0，partial 即使保存了文件也返回 1。

        Dispatch the parsed subcommand. Success returns 0, runtime failure returns 1, and
        argparse exits with 2 for invalid arguments. Only a completed capture returns 0.
        A partial capture returns 1 even if its file was saved.
        """
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        args = self.create_argument_parser().parse_args(argv)
        try:
            client = AdbClient()
            if args.command == "devices":
                return self.list_devices(client)
            if args.command in ("doctor", "counters"):
                return self.inspect_device(
                    client, args.serial, args.root, doctor=args.command == "doctor",
                )
            # 默认结果位于 captures/<本地时间>/gpu.<format>。自定义结果路径时，调试归档仍在该时间目录下。
            # Default output is captures/<local timestamp>/gpu.<format>. Debug archives stay under that
            # timestamp directory even when the result path is customized.
            directory = Path("captures") / datetime.now().strftime("%Y%m%d_%H%M%S")
            output = args.output if args.output is not None else directory / f"gpu.{args.format}"
            result = CaptureSession(
                output, args.format, args.console, serial=args.serial, root=args.root,
                debug_dir=directory / "debug" if args.debug else None,
            ).run(client)
            if result.path is not None:
                retained = result.path.suffix == ".part"
                label = "保留临时文件 / Retained" if retained else "已保存 / Saved"
                print_status(f"{label}: {result.path.resolve()} (status={result.status})")
            else:
                print_status(f"无结果文件 / No result file (status={result.status})")
            if result.debug_path is not None:
                print_status(f"调试归档 / Debug: {result.debug_path.resolve()}")
            errors = json_line(result.capture["sample_errors"])
            print_status(
                f"采集汇总 / Capture: stop_reason={result.stop_reason}, "
                f"samples={result.capture['sample_count']}, rows={result.row_count}, "
                f"span={result.capture['sample_span_s']}s, sample_errors={errors}"
            )
            return 0 if result.status == "completed" else 1
        except KeyboardInterrupt:
            print_status("操作已中断 / Operation interrupted.")
            return 1
        except (AdbError, OSError, ValueError) as exc:
            print_error(exc)
            return 1

    @staticmethod
    def list_devices(client: AdbClient) -> int:
        """保留离线设备，并为在线设备补充属性。 / Keep offline entries and enrich online devices."""
        devices = client.devices()
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(("Serial", "状态 / State", "型号 / Model", "Android", "ABI"))
        failed = False
        for device in devices:
            if device.state == "device":
                try:
                    device = client.describe(device)
                except (AdbError, OSError) as exc:
                    failed = True
                    print_error(exc)
            writer.writerow((
                device.serial, device.state, device.model, device.android_version, device.abi,
            ))
        if not devices:
            print_status("未检测到设备 / No Android devices detected.")
        return int(failed)

    @staticmethod
    def inspect_device(client: AdbClient, serial: str | None, root: bool, *, doctor: bool) -> int:
        """两个子命令共用部署与 probe。doctor 输出分步诊断，counters 把设备指标定义写到 stdout。
        两者都要求 ok、supported 和 ready 才返回成功。

        Both subcommands share deployment and probe. doctor reports diagnostic checks, while
        counters writes device counter definitions to stdout. Success requires ok, supported, and ready.
        """
        suggest_root = False
        try:
            if doctor:
                print_check("adb", "OK", f"{client.executable} ({client.version()})")
            reporter = print_check if doctor else None
            device, mode, has_su, _ = prepare_device(client, serial, root, reporter)
            suggest_root = has_su and not root
            probe = probe_device(client, device, mode)
            if doctor:
                print_check(
                    "GPU", "OK" if probe.supported else "WARN",
                    f"{probe.gpu_model or '-'} (vendor={probe.vendor}, id={probe.gpu_id or '-'}, "
                    f"architecture={probe.architecture or '-'}, shader_cores={probe.shader_cores})",
                )
                print_check("后端 / Backend", "OK" if probe.ready else "WARN", probe.backend or "-")
                print_check("节点权限 / Node permissions", "OK" if probe.ready else "WARN",
                            f"{probe.device_node or '-'} {json_line(probe.permissions)}")
            elif probe.counters:
                writer = csv.writer(sys.stdout, lineterminator="\n")
                writer.writerow(("Counter", "单位 / Unit", "Key", "说明 / Description"))
                for counter in probe.counters:
                    is_key = "yes" if counter.is_key else "no"
                    writer.writerow((counter.name, counter.unit, is_key, counter.description))
            if not (probe.ok and probe.supported and probe.ready):
                raise CollectorError("probe", probe.error_code or "not_ready",
                                     probe.error_message or "设备采集器不可用 / collector is not ready")
        except (AdbError, OSError, ValueError) as exc:
            print_error(exc, suggest_root=suggest_root)
            return 1
        if doctor:
            detail = f"collector={probe.collector_version}, counters={len(probe.counters)}"
            print_check("probe", "OK", detail)
        else:
            print_status(f"指标 / Counters: {len(probe.counters)} ({probe.gpu_model})")
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    """执行命令并返回退出码。 / Execute the command and return its exit code."""
    return GpuCounterApp().run(argv)
