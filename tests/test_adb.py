"""验证 ADB 设备选择、采集器命令和 CLI 探测中的权限约定。

Verify ADB device selection, collector commands, and permission handling in CLI inspection.
"""

import csv
import io
import shlex
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from android_gpu_counter.adb import REMOTE_COLLECTOR, AdbClient, AdbError
from android_gpu_counter.cli import main
from android_gpu_counter.models import DeviceSummary

from fixtures import QCOM_COUNTERS, metadata, wire


DEVICE_LIST = "List of devices attached\n"
ONLINE = "phone-1\tdevice usb:1-2 product:waffle model:PHB110 device:waffle\n"


class AdbTests(unittest.TestCase):
    """模拟 ADB 调用以检查设备发现、ABI 回退和远端参数。

    Mock ADB calls to check device discovery, ABI fallback, and remote arguments.
    """

    def setUp(self):
        self.client = AdbClient("adb-test")

    def test_devices_long_format_keeps_unavailable_states(self):
        # daemon 日志和残缺行可跳过，未授权、离线和无权限设备须保留。
        # Skip daemon chatter and incomplete lines, while preserving unauthorized, offline, and no-permission devices.
        output = (
            "* daemon started successfully\n" + DEVICE_LIST + ONLINE
            + "phone-2 unauthorized transport_id:2\n"
            + "phone-3 offline\n"
            + "phone-4 no permissions (missing udev rules)\n"
            + "incomplete\n\n"
        )
        with patch("android_gpu_counter.adb.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, output, "")
            devices = self.client.devices()
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["adb-test", "devices", "-l"])
        self.assertEqual(devices, [
            DeviceSummary("phone-1", "device", model="PHB110"),
            DeviceSummary("phone-2", "unauthorized"),
            DeviceSummary("phone-3", "offline"),
            DeviceSummary("phone-4", "no permissions"),
        ])

    def test_device_list_requires_header(self):
        # 缺少 ADB 列表标题是解析失败。 / A missing ADB list header is a parse failure.
        with patch.object(self.client, "_run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "unexpected stdout", "")
            with self.assertRaisesRegex(AdbError, "missing device list header"):
                self.client.devices()

    def test_select_only_online_device(self):
        # 自动选中唯一在线设备，显式选错时报告对应状态或找不到。
        # Auto-select the only online device and report unavailable or unknown explicit targets.
        online = DeviceSummary("phone-1", "device")
        offline = DeviceSummary("phone-2", "unauthorized")
        with patch.object(self.client, "devices", return_value=[offline, online]):
            self.assertEqual(self.client.select(None), online)
            with self.assertRaisesRegex(AdbError, "phone-2.*unauthorized"):
                self.client.select("phone-2")
            with self.assertRaisesRegex(AdbError, "phone-3.*devices"):
                self.client.select("phone-3")

    def test_multi_device_requires_serial(self):
        # 多台在线时要求显式序列号。 / Require an explicit serial when several devices are online.
        first = DeviceSummary("phone-1", "device")
        second = DeviceSummary("phone-2", "device")
        with patch.object(self.client, "devices", return_value=[first, second]):
            with self.assertRaisesRegex(AdbError, "phone-1, phone-2.*--serial"):
                self.client.select(None)
            self.assertEqual(self.client.select("phone-2"), second)

    def test_no_online_device(self):
        # 错误信息区分空列表与已有设备离线。 / Report distinct details for an empty list and an offline device.
        for devices, detail in (
            ([], r"\(none\)"),
            ([DeviceSummary("phone-1", "offline")], r"phone-1 \(offline\)"),
        ):
            with self.subTest(devices=devices):
                with patch.object(self.client, "devices", return_value=devices):
                    with self.assertRaisesRegex(AdbError, detail):
                        self.client.select(None)

    def test_collector_abi_preference_and_32_bit_fallback(self):
        # 优先选 64 位产物，缺失时回退到兼容的 32 位产物，并区分缺产物与不支持的 ABI。
        # Prefer the 64-bit binary, fall back to a compatible 32-bit binary, and distinguish missing builds from unsupported ABIs.
        arm64 = DeviceSummary(
            "phone-1", "device", abi="arm64-v8a", abi_list=("arm64-v8a", "armeabi-v7a"),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("android_gpu_counter.adb.REPO_ROOT", root):
                paths = {
                    abi: root / "bin" / abi / "android_gpu_collector"
                    for abi in ("arm64-v8a", "armeabi-v7a")
                }
                for path in paths.values():
                    path.parent.mkdir(parents=True)
                    path.touch()
                self.assertEqual(self.client.collector_path(arm64), paths["arm64-v8a"])
                paths["arm64-v8a"].unlink()
                self.assertEqual(self.client.collector_path(arm64), paths["armeabi-v7a"])
                for abi in ("armeabi-v7a", "armeabi"):
                    with self.subTest(abi=abi):
                        device = DeviceSummary("phone-1", "device", abi=abi)
                        self.assertEqual(self.client.collector_path(device), paths["armeabi-v7a"])
                with self.assertRaisesRegex(AdbError, "unsupported ABI: x86_64"):
                    self.client.collector_path(DeviceSummary("phone-1", "device", abi="x86_64"))
                paths["armeabi-v7a"].unlink()
                with self.assertRaisesRegex(AdbError, "collector binary missing:.*arm64-v8a"):
                    self.client.collector_path(arm64)

    def test_capture_command_quotes_hint_and_passes_raw_only_when_requested(self):
        # 带空格的 GPU 提示保持单参数，raw 按需开启，三条流保留为管道。
        # Keep the GPU hint with spaces as one argument, enable raw on request, and retain all three pipes.
        hint = "Adreno (TM) 740"
        device = DeviceSummary("phone-1", "device", gpu_model_hint=hint)
        for mode, raw in ((None, False), (None, True), ("-c", True), ("0", False)):
            with (
                self.subTest(mode=mode, raw=raw),
                patch("android_gpu_counter.adb.subprocess.Popen") as popen,
            ):
                result = self.client.start_capture(device, mode, raw=raw)
                self.assertIs(result, popen.return_value)
                command = popen.call_args.args[0]
                self.assertEqual(command[:-1], ["adb-test", "-s", "phone-1", "shell", "-T"])
                remote = shlex.split(command[-1])
                if mode == "-c":
                    self.assertEqual(remote[:2], ["su", "-c"])
                    self.assertEqual(len(remote), 3)
                    remote = shlex.split(remote[2])
                elif mode == "0":
                    self.assertEqual(remote[:2], ["su", "0"])
                    remote = remote[2:]
                expected = [REMOTE_COLLECTOR, "capture", "--interval-ms", "1000"]
                if raw:
                    expected.append("--raw")
                self.assertEqual(remote, [*expected, "--gpu-model-hint", hint])
                for pipe in ("stdin", "stdout", "stderr"):
                    self.assertEqual(popen.call_args.kwargs[pipe], subprocess.PIPE)


class DeviceCommandTests(unittest.TestCase):
    """通过 CLI 检查 doctor 和 counters 的共同探测流程。

    Exercise the shared doctor and counters probe flow through the CLI.
    """

    def run_inspection(self, argv, *, su_available=True, deny=False, root_mode=None):
        """模拟设备属性、su 和 probe 响应，返回输出、退出码及远端命令。

        Simulate device properties, su, and probe responses. Return output, exit status, and remote commands.
        """
        client = AdbClient("adb-test")
        node = "/dev/kgsl-3d0"
        probe = metadata()
        probe.pop("interval_ms")
        probe.update(
            type="probe", ok=not deny, ready=not deny, supported=True, shader_cores=6,
            device_node=node, permissions={"device_readable": not deny},
            error_code="permission_denied" if deny else None,
            error_message=f"open {node}: Permission denied" if deny else None,
        )
        calls = []

        def fake_run(command, **_kwargs):
            calls.append(command[1:])
            if command[1:] == ["version"]:
                return subprocess.CompletedProcess(command, 0, "Android Debug Bridge version 1.0.41", "")
            if command[1:] == ["devices", "-l"]:
                return subprocess.CompletedProcess(command, 0, DEVICE_LIST + ONLINE, "")
            self.assertEqual(command[1:-1], ["-s", "phone-1", "shell", "-T"])
            shell = command[-1]
            if shell == "getprop":
                output = (
                    "[ro.product.cpu.abi]: [arm64-v8a]\n"
                    "[ro.product.cpu.abilist]: [arm64-v8a, armeabi-v7a]\n"
                    "[ro.build.version.release]: [16]\n"
                )
                return subprocess.CompletedProcess(command, 0, output, "")
            if shell == "dumpsys SurfaceFlinger":
                return subprocess.CompletedProcess(command, 0, "", "")
            if shell == "command -v su":
                return subprocess.CompletedProcess(command, int(not su_available), "", "")
            if root_mode is not None:
                if shell == "su -c 'id -u'":
                    uid = "0\n" if root_mode == "-c" else "2000\n"
                    return subprocess.CompletedProcess(command, 0, uid, "")
                if shell == "su 0 id -u":
                    return subprocess.CompletedProcess(command, 0, "0\n", "")
            expected = f"{REMOTE_COLLECTOR} probe"
            if root_mode == "-c":
                expected = f"su -c '{expected}'"
            elif root_mode == "0":
                expected = f"su 0 {expected}"
            self.assertEqual(shell, expected)
            return subprocess.CompletedProcess(command, 2 if deny else 0, wire(probe), "")

        with (
            patch("android_gpu_counter.cli.AdbClient", return_value=client),
            patch("android_gpu_counter.adb.subprocess.run", side_effect=fake_run),
            patch.object(client, "collector_path", return_value=Path("bin/arm64-v8a/android_gpu_collector")),
            patch.object(client, "deploy", return_value=False),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            status = main(argv)
        shell_calls = [call[-1] for call in calls if call[:4] == ["-s", "phone-1", "shell", "-T"]]
        return status, stdout.getvalue(), stderr.getvalue(), shell_calls

    def test_doctor_suggests_root_only_when_su_is_available_and_permission_denied(self):
        # 默认只探测 su 是否可用，权限被拒且 su 可用时才提示 --root。
        # By default, only check for su availability. Suggest --root after permission denial if su exists.
        for available in (True, False):
            with self.subTest(su_available=available):
                status, _, stderr, calls = self.run_inspection(
                    ["doctor"], su_available=available, deny=True,
                )
                self.assertEqual(status, 1)
                self.assertIn("[permission_denied]", stderr)
                self.assertEqual("--root" in stderr, available)
                self.assertIn("command -v su", calls)
                self.assertEqual(calls[-1], f"{REMOTE_COLLECTOR} probe")
                self.assertFalse(any(command.startswith("su ") for command in calls))

    def test_explicit_root_verifies_uid_and_uses_matching_su_syntax(self):
        # 先验证 UID 0，再使用通过验证的 su 格式运行 probe。
        # Verify UID 0 first, then perform the probe with the verified su syntax.
        for mode in ("-c", "0"):
            with self.subTest(mode=mode):
                status, _, stderr, calls = self.run_inspection(
                    ["doctor", "--serial", "phone-1", "--root"], root_mode=mode,
                )
                self.assertEqual(status, 0)
                self.assertIn("[OK] ABI: arm64-v8a (arm64-v8a, armeabi-v7a)", stderr)
                self.assertIn(f"su {mode} (uid=0)", stderr)
                probe = f"{REMOTE_COLLECTOR} probe"
                expected = (
                    ["su -c 'id -u'", f"su -c '{probe}'"]
                    if mode == "-c" else ["su -c 'id -u'", "su 0 id -u", f"su 0 {probe}"]
                )
                self.assertEqual(calls[calls.index("command -v su") + 1:], expected)

    def test_explicit_root_without_su_stops_before_probe(self):
        # 显式 --root 缺少 su 时应在 probe 之前失败。 / An explicit --root request fails before probe if su is missing.
        status, _, stderr, calls = self.run_inspection(["doctor", "--root"], su_available=False)
        self.assertEqual(status, 1)
        self.assertIn("su is unavailable", stderr)
        self.assertEqual(calls[-1], "command -v su")

    def test_counters_prints_device_names_units_and_key_flags(self):
        # 指标清单保留原始名称、单位和重点标记。 / The counter list preserves original names, units, and key flags.
        status, stdout, stderr, _ = self.run_inspection(["counters", "-s", "phone-1"])
        self.assertEqual(status, 0)
        rows = list(csv.reader(io.StringIO(stdout)))
        self.assertEqual(rows[0], ["Counter", "单位 / Unit", "Key", "说明 / Description"])
        self.assertEqual(rows[1:], [
            [name, unit, "yes" if is_key else "no", name] for name, unit, is_key in QCOM_COUNTERS
        ])
        self.assertIn("Counters: 10 (Adreno 740)", stderr)
