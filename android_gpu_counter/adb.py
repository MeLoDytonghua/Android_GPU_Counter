"""ADB 设备发现、采集器部署与进程启动。 / ADB discovery, deployment, and process launch."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .models import INTERVAL_MS, DeviceSummary

REPO_ROOT = Path(__file__).resolve().parent.parent
REMOTE_COLLECTOR = "/data/local/tmp/android_gpu_collector"
ABI_DIRECTORIES = {
    "arm64-v8a": "arm64-v8a",
    "armeabi-v7a": "armeabi-v7a",
    "armeabi": "armeabi-v7a",
}


class AdbError(RuntimeError):
    """ADB 或设备准备失败。 / ADB or device preparation failed."""


class AdbClient:
    """封装 ADB 传输，设备命令始终绑定序列号，采集进程交给调用方管理。

    Wrap ADB transport, always target device commands by serial, and hand the capture process
    to the caller to manage.
    """

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or self.find_executable()

    @staticmethod
    def find_executable() -> str:
        """依次从 PATH、ANDROID_SDK_ROOT、ANDROID_HOME、LOCALAPPDATA 下的 Android/Sdk，
        以及用户目录下的 Android/Sdk 和 Library/Android/sdk 查找 adb。

        Look for adb in PATH, then under ANDROID_SDK_ROOT, ANDROID_HOME, Android/Sdk in
        LOCALAPPDATA, and finally Android/Sdk and Library/Android/sdk under the home directory.
        """
        executable = shutil.which("adb")
        if executable:
            return executable
        name = "adb.exe" if os.name == "nt" else "adb"
        roots = [Path(value) for key in ("ANDROID_SDK_ROOT", "ANDROID_HOME")
                 if (value := os.environ.get(key))]
        if local_app_data := os.environ.get("LOCALAPPDATA"):
            roots.append(Path(local_app_data) / "Android" / "Sdk")
        home_dir = Path.home()
        roots.extend((home_dir / "Android" / "Sdk", home_dir / "Library" / "Android" / "sdk"))
        for root in roots:
            candidate = root / "platform-tools" / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.resolve())
        raise AdbError(
            "找不到 adb；请安装 Android SDK Platform-Tools 并配置 PATH 或 ANDROID_SDK_ROOT。"
        )

    def _command(self, *args: str, serial: str | None = None) -> list[str]:
        target = ["-s", serial] if serial is not None else []
        return [self.executable, *target, *args]

    def _run(
        self, *args: str, serial: str | None = None, timeout: float = 10,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """同步命令有超时约束，check=False 时由调用方解释非零退出码。

        Short-lived commands have a timeout. With check=False, the caller interprets nonzero exit codes.
        """
        try:
            result = subprocess.run(
                self._command(*args, serial=serial), stdin=subprocess.DEVNULL,
                capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb {args[0]} 超时 / timed out ({timeout:g}s)") from exc
        if check and result.returncode:
            detail = result.stderr.strip() or result.stdout.strip()
            raise AdbError(f"adb {args[0]} (exit={result.returncode}): {detail}")
        return result

    def version(self) -> str:
        return self._run("version").stdout.strip().replace("\n", " | ")

    def devices(self) -> list[DeviceSummary]:
        """解析 adb devices -l，保留不可用设备的状态。 / Parse all listed device states."""
        output = self._run("devices", "-l").stdout
        _, header, entries = output.partition("List of devices attached")
        if not header:
            raise AdbError("无法解析 adb devices -l / missing device list header")
        devices = []
        for line in entries.splitlines():
            fields = line.split()
            if len(fields) < 2:
                continue
            serial, state, *details = fields
            if state == "no" and details[:1] == ["permissions"]:
                state = "no permissions"
            model = next((value[6:] for value in details if value.startswith("model:")), "")
            devices.append(DeviceSummary(serial, state, model=model))
        return devices

    def select(self, serial: str | None) -> DeviceSummary:
        """指定序列号时要求设备处于 device 状态，省略时只有恰好一台在线设备才自动选择。

        A specified serial must be in the device state. Auto-selection requires exactly one online device.
        """
        devices = self.devices()
        if serial is not None:
            for device in devices:
                if device.serial == serial and device.state == "device":
                    return device
                if device.serial == serial:
                    raise AdbError(f"设备 {serial} 状态为 {device.state}；请检查 USB 调试授权与连接。")
            raise AdbError(f"找不到设备 {serial}；请运行 devices 查看设备序列号。")
        online = [device for device in devices if device.state == "device"]
        if len(online) == 1:
            return online[0]
        if online:
            serials = ", ".join(device.serial for device in online)
            raise AdbError(f"有多台在线设备 ({serials})，请使用 --serial 或 -s 指定设备。")
        states = ", ".join(f"{device.serial} ({device.state})" for device in devices)
        raise AdbError(f"没有可用的 Android 设备 ({states or 'none'})；请检查连接并授权 USB 调试。")

    def shell(
        self, serial: str, command: str, *, check: bool = True, timeout: float = 10,
    ) -> subprocess.CompletedProcess[str]:
        """用 -T 禁用 PTY，保留 shell 的标准流边界。 / Disable the PTY with -T to preserve shell stream boundaries."""
        return self._run("shell", "-T", command, serial=serial, timeout=timeout, check=check)

    def describe(self, device: DeviceSummary, *, gpu_hint: bool = False) -> DeviceSummary:
        """用 getprop 补充设备属性，命令失败则停止。可选地从 SurfaceFlinger 的 GLES 行提取型号提示。

        Enrich the device with getprop properties and stop if that command fails. Optionally
        extract a model hint from the SurfaceFlinger GLES line.
        """
        result = self.shell(device.serial, "getprop")
        # 只采用符合属性格式的行，缺失的型号回退到设备列表，其余属性留空。
        # Use well-formed property lines only. A missing model falls back to the device list, and other fields stay empty.
        props = dict(re.findall(r"^\[([^\]]+)\]: \[(.*)\]$", result.stdout, re.MULTILINE))
        hint = ""
        if gpu_hint:
            # SurfaceFlinger 非零退出时仍可读取已有 stdout，无有效提示时由采集器自行探测 GPU。
            # Check any available SurfaceFlinger stdout even on nonzero exit. With no hint, the collector probes the GPU itself.
            try:
                surface = self.shell(device.serial, "dumpsys SurfaceFlinger", check=False)
                match = re.search(r"^\s*GLES:\s*([^\r\n]+)", surface.stdout, re.MULTILINE)
                if match:
                    parts = match[1].strip().split(",", 2)
                    hint = (parts[1] if len(parts) > 1 else parts[0]).strip()
            except AdbError:
                pass
        return replace(
            device, model=props.get("ro.product.model") or device.model,
            manufacturer=props.get("ro.product.manufacturer", ""),
            android_version=props.get("ro.build.version.release", ""),
            abi=props.get("ro.product.cpu.abi", ""),
            abi_list=tuple(abi.strip() for abi in props.get("ro.product.cpu.abilist", "").split(",")
                           if abi.strip()),
            board_platform=props.get("ro.board.platform", ""), gpu_model_hint=hint,
        )

    @staticmethod
    def collector_path(device: DeviceSummary) -> Path:
        """优先主 ABI，再按 abi_list 尝试兼容项。armeabi 与 armeabi-v7a 共用 32 位产物。

        Try the primary ABI first, then compatible entries in abi_list. armeabi and armeabi-v7a
        share the 32-bit binary.
        """
        abis = dict.fromkeys(ABI_DIRECTORIES[abi] for abi in (device.abi, *device.abi_list)
                             if abi in ABI_DIRECTORIES)
        candidates = [REPO_ROOT / "bin" / abi / "android_gpu_collector" for abi in abis]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        if candidates:
            paths = ", ".join(str(path) for path in candidates)
            raise AdbError(f"缺少设备 ABI 对应的采集器 / collector binary missing: {paths}")
        raise AdbError(f"不支持的设备 ABI / unsupported ABI: {device.abi or '-'} {device.abi_list}")

    def has_su(self, serial: str) -> bool:
        """仅用 command -v su 查询可用性，严禁在默认路径调用 su。

        Check availability with command -v su only. The default path must never invoke su.
        """
        return self.shell(serial, "command -v su", check=False).returncode == 0

    def root_mode(self, serial: str) -> str:
        """仅由 --root 路径调用，依次尝试 su -c 和 su 0，复用成功返回 UID 0 的格式。

        Call only for --root. Try su -c followed by su 0, and reuse the syntax that successfully
        reports UID 0.
        """
        for mode, command in (("-c", "su -c 'id -u'"), ("0", "su 0 id -u")):
            result = self.shell(serial, command, check=False)
            if result.returncode == 0 and "0" in result.stdout.splitlines():
                return mode
        raise AdbError("su 未授予 UID 0 / root unavailable；请检查设备端 Root 授权。")

    def deploy(self, serial: str, local: Path) -> bool:
        """远端可执行文件的 SHA-256 一致时返回 False，否则完成部署后返回 True。

        Return False when the remote executable has the same SHA-256. Return True after deploying it.
        """
        digest = hashlib.sha256()
        with local.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        remote = self.shell(
            serial, f"if [ -x {REMOTE_COLLECTOR} ]; then sha256sum {REMOTE_COLLECTOR}; fi",
            check=False,
        )
        if remote.returncode == 0 and any(
            line.split()[:1] == [digest.hexdigest()] for line in remote.stdout.splitlines()
        ):
            return False
        # 先推送到独立 .part，赋予执行权限后用同目录 mv -f 原子替换正式路径。
        # Push to a unique .part, grant execute permission, then atomically replace the final path with mv -f.
        staging = f"{REMOTE_COLLECTOR}.{uuid4().hex}.part"
        try:
            self._run("push", str(local), staging, serial=serial, timeout=60)
            self.shell(serial, f"chmod 755 {staging} && mv -f {staging} {REMOTE_COLLECTOR}")
        except (AdbError, OSError, KeyboardInterrupt):
            # 尽力清理本次暂存文件，保留原部署错误。 / Try to remove this staging file and preserve the deployment error.
            try:
                self.shell(serial, f"rm -f {staging}", check=False, timeout=2)
            except (AdbError, OSError):
                pass
            raise
        return True

    @staticmethod
    def collector_command(
        device: DeviceSummary, subcommand: str, mode: str | None, *args: str,
    ) -> str:
        """为设备端 shell 引用参数，并只按已验证的模式调用 su。

        Quote remote shell arguments and use su only with a verified mode.
        """
        command = [REMOTE_COLLECTOR, subcommand, *args]
        if device.gpu_model_hint:
            command.extend(("--gpu-model-hint", device.gpu_model_hint))
        if mode == "-c":
            command = ["su", "-c", shlex.join(command)]
        elif mode == "0":
            command = ["su", "0", *command]
        return shlex.join(command)

    def probe(
        self, device: DeviceSummary, mode: str | None,
    ) -> subprocess.CompletedProcess[str]:
        """把退出码和探测帧交给调用方共同判断。 / Let the caller interpret the exit code together with the probe frame."""
        return self.shell(device.serial, self.collector_command(device, "probe", mode), check=False)

    def start_capture(
        self, device: DeviceSummary, mode: str | None, *, raw: bool,
    ) -> subprocess.Popen[bytes]:
        """返回带三个管道的 ADB 进程供会话管理。Windows 创建独立进程组，POSIX 创建独立会话。
        隔离 Ctrl+C 可让主机通过 stdin 请求优雅停机，为设备端释放硬件计数器留出时间。

        Return the ADB process and its three pipes to the session. Use a new process group on
        Windows and a new session on POSIX. Isolating Ctrl+C lets the host request a graceful stop
        over stdin and gives the device collector time to release hardware counters.
        """
        args = ["--interval-ms", str(INTERVAL_MS)]
        if raw:
            args.append("--raw")
        remote = self.collector_command(device, "capture", mode, *args)
        return subprocess.Popen(
            self._command("shell", "-T", remote, serial=device.serial),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
