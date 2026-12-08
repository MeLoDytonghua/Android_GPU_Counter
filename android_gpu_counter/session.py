"""设备检查与采集生命周期。 / Device checks and capture lifecycle."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from types import FrameType
from typing import BinaryIO

from .adb import AdbClient, AdbError
from .models import CaptureResult, DeviceSummary, ProbeResult, ResultStatus, WindowRecord
from .pipeline import (
    IDENTITY_FIELDS, PREFIX, CapturePipeline, CollectorError, ProtocolError, ProtocolParser,
)
from .writers import CsvWriter, DebugRecorder, JsonWriter, check_output_path, json_line, timestamp

STOP_TIMEOUT_S = 4.0
IDLE_TIMEOUT_S = 30.0
CheckReporter = Callable[[str, str, str], None]


def print_status(message: str) -> None:
    """将日志写到 stderr，确保终端关闭后仍可保存。 / Keep saving if stderr is unavailable."""
    try:
        print(message, file=sys.stderr, flush=True)
    except (OSError, UnicodeError, ValueError):
        pass


def print_check(name: str, status: str, detail: str) -> None:
    print_status(f"[{status}] {name}: {detail}")


def print_error(error: Exception, *, suggest_root: bool = False) -> None:
    """仅在检测到 su 且设备拒绝访问时引导显式提权。

    Suggest explicit elevation only when su is available and the collector reports permission denial.
    """
    print_status(f"[ERROR] {error}")
    if suggest_root and isinstance(error, CollectorError) and error.code == "permission_denied":
        print_status("设备检测到 su，可显式添加 --root 参数重试 / Retry explicitly with --root.")


def prepare_device(
    client: AdbClient, serial: str | None, root: bool, report: CheckReporter | None = None,
) -> tuple[DeviceSummary, str | None, bool, str]:
    """选择设备并部署匹配的采集器，返回设备信息、已验证的 su 模式、su 可用性和产物 ABI。

    Select the device and deploy a matching collector. Return the device details, verified su
    mode, su availability, and the binary's ABI.
    """
    device = client.describe(client.select(serial), gpu_hint=True)
    if report:
        description = f"{device.serial} {device.model} (Android {device.android_version or '-'})"
        report("设备 / Device", "OK", description)
        abis = f"{device.abi or '-'} ({', '.join(device.abi_list) or '-'})"
        report("ABI", "OK" if device.abi or device.abi_list else "WARN", abis)
    # 默认仅检查 su 是否存在，只有显式 --root 才调用 su 验证 UID。
    # By default, only check for su. Invoke su to verify the UID only for an explicit --root.
    has_su = client.has_su(device.serial)
    if report:
        report("su", "OK" if has_su else "INFO", "available" if has_su else "unavailable")
    local = client.collector_path(device)
    if report:
        report("本地采集器 / Collector", "OK", str(local))
    if root and not has_su:
        raise AdbError("已指定 --root，但设备 shell 找不到 su / su is unavailable")
    mode = client.root_mode(device.serial) if root else None
    if root and report:
        report("Root", "OK", f"su {mode} (uid=0)")
    pushed = client.deploy(device.serial, local)
    if report:
        detail = "已推送 / pushed" if pushed else "SHA-256 一致 / reused"
        report("部署 / Deploy", "OK", detail)
    return device, mode, has_su, local.parent.name


def probe_device(client: AdbClient, device: DeviceSummary, mode: str | None) -> ProbeResult:
    """从 stdout 提取唯一探测帧，保留失败探测中的权限和错误详情。

    Extract the single probe frame from stdout and preserve the permission and error details
    from a failed probe.
    """
    response = client.probe(device, mode)
    for line in response.stderr.splitlines():
        print_status(f"[adb stderr] {line}")
    frames = []
    for line in response.stdout.split("\n"):
        frame = ProtocolParser.parse(line)
        if frame is not None:
            frames.append(frame)
        elif line:
            print_status(f"[adb stdout] {line}")
    if len(frames) != 1:
        raise ProtocolError(
            f"probe 应返回一帧 / expected one frame, got {len(frames)} (exit={response.returncode})"
        )
    probe = ProtocolParser.probe(frames[0])
    if response.returncode and probe.ok and probe.supported and probe.ready:
        raise AdbError(f"probe exit={response.returncode}")
    return probe


def _send_stop(process: subprocess.Popen[bytes]) -> None:
    r"""发送并刷新 stop\n，再关闭 stdin 让设备端收到 EOF。重复调用可以安全跳过。

    Write and flush stop\n, then close stdin so the collector receives EOF. Repeated calls
    can safely skip a closed pipe.
    """
    if process.stdin is None or process.stdin.closed:
        return
    try:
        process.stdin.write(b"stop\n")
        process.stdin.flush()
    except OSError:
        # EOF 和退出码仍用于最终判断。 / EOF and the exit code still determine the final outcome.
        pass
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """短时等待 terminate，必要时 kill。 / Wait briefly for terminate, then kill if needed."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)


class ConsoleOutput:
    """原始 stdout 被重定向时，让后台线程持有独立 fd。采集线程只投递到有界队列，
    终端背压导致队列溢出时停掉预览，采样落盘和停机继续进行。交互终端或替换流直接写入。

    When the original stdout is redirected, a worker thread owns a duplicated fd. The capture
    thread only enqueues data to a bounded queue. If console backpressure fills the queue,
    preview stops while file writes and shutdown continue. Write directly to terminals or replacement streams.
    """

    def __init__(self) -> None:
        self.error: str | None = None
        self.stream = sys.stdout
        self.pending: queue.Queue[bytes] = queue.Queue(maxsize=32)
        self.closing = threading.Event()
        self.thread: threading.Thread | None = None
        if self.stream is None:
            self.error = "stdout is unavailable"
            return
        try:
            if self.stream is not sys.__stdout__ or self.stream.isatty():
                return
            fd = os.dup(self.stream.fileno())
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            return
        thread = threading.Thread(target=self._drain, args=(fd,), daemon=True)
        try:
            thread.start()
        except RuntimeError as exc:
            os.close(fd)
            self.error = str(exc)
        else:
            self.thread = thread

    def _drain(self, fd: int) -> None:
        # 使用独立文件描述符避免解释器退出时等待 stdout 的缓冲锁。
        # A separate descriptor avoids holding stdout's buffer lock at interpreter exit.
        try:
            while True:
                try:
                    line = memoryview(self.pending.get(timeout=0.1))
                except queue.Empty:
                    if self.closing.is_set():
                        return
                    continue
                while line:
                    line = line[os.write(fd, line):]
        except OSError as exc:
            self.error = str(exc)
        finally:
            os.close(fd)

    def write(self, line: str) -> None:
        if self.error is not None:
            return
        try:
            if self.thread is None:
                print(line, file=self.stream, flush=True)
            else:
                self.pending.put_nowait((line + "\n").encode("utf-8", errors="backslashreplace"))
        except queue.Full:
            self.error = "stdout output queue is full"
        except (OSError, ValueError) as exc:
            self.error = str(exc)

    def close(self) -> None:
        # 写端可能仍被下游堵住，收尾只限时等待，由写线程负责关闭复制的 fd。
        # Downstream backpressure can still block writes. Bound the join and let the worker close its duplicated fd.
        if self.thread is not None:
            self.closing.set()
            self.thread.join(timeout=0.5)
            if self.thread.is_alive() and self.error is None:
                self.error = "stdout stopped accepting data"


class CaptureSession:
    """管理一次采集的进程、协议状态、结果写入器和可选调试归档。

    Own the process, protocol state, result writer, and optional debug archive for one capture.
    """

    def __init__(
        self, output: Path, file_format: str, console: str, *, serial: str | None,
        root: bool, debug_dir: Path | None,
    ) -> None:
        self.output = output
        self.file_format = file_format
        self.console = console
        self.serial = serial
        self.root = root
        self.debug_dir = debug_dir
        self.started_at = timestamp()
        self.device: dict[str, object] = {}
        self.suggest_root = False
        self.pipeline = CapturePipeline(
            lambda message: print_status(f"[ERROR] {message}"), expect_raw=debug_dir is not None,
        )
        self.writer: CsvWriter | JsonWriter | None = None
        self.debug: DebugRecorder | None = None
        self.writer_failed = False
        self.debug_failed = False
        self.console_output: ConsoleOutput | None = None
        self.errors: list[str] = []
        self.row_count = 0
        self.has_values = False
        self.interrupted = False
        self.stop_reason = "capture_error"
        self.adb_returncode: int | None = None
        self.forced_stop = False

    def _on_interrupt(self, _signum: int, _frame: FrameType | None) -> None:
        # 信号处理器只置标记，接收循环负责发送停止指令并继续排空管道。
        # The signal handler only sets a flag. The receive loop sends the stop command and drains the pipes.
        self.interrupted = True

    def _fail(self, error: Exception, stage: str) -> None:
        print_error(error, suggest_root=self.suggest_root)
        if len(self.errors) < 16:
            self.errors.append(f"{stage}: {str(error)[:480]}")
        self.stop_reason = "capture_error"

    def run(self, client: AdbClient) -> CaptureResult:
        """先预检输出路径，再部署采集器并接收数据，最终发布结果、关闭归档并恢复 SIGINT 处理器。

        Check output paths before deployment, then receive capture data, publish the result,
        close the archive, and restore the SIGINT handler.
        """
        started = time.monotonic()
        previous_handler = None
        try:
            check_output_path(self.output, self.file_format)
            if self.debug_dir is not None:
                self.debug = DebugRecorder(self.debug_dir, {
                    "started_at": self.started_at, "output": str(self.output.resolve()),
                    "requested_serial": self.serial, "root": self.root, "raw": True,
                    "format": self.file_format, "console": self.console,
                })
            device, mode, has_su, collector_abi = prepare_device(
                client, self.serial, self.root, print_check,
            )
            self.suggest_root = has_su and not self.root
            self.device = {**asdict(device), "collector_abi": collector_abi}
            previous_handler = signal.signal(signal.SIGINT, self._on_interrupt)
            print_status("等待采集数据，按 Ctrl+C 结束 / Waiting for samples; Ctrl+C to stop.")
            process = client.start_capture(device, mode, raw=self.debug is not None)
            self._receive(process)
        except KeyboardInterrupt:
            self.stop_reason = "user_stop"
            print_status("操作已中断 / Operation interrupted.")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            self._fail(exc, "capture")
        finally:
            try:
                result = self._finish(started)
            finally:
                if previous_handler is not None:
                    signal.signal(signal.SIGINT, previous_handler)
        return result

    def _receive(self, process: subprocess.Popen[bytes]) -> None:
        """stdout 和 stderr 各由一个线程读取，每个线程关闭自己的管道并通知 EOF。
        主线程串行处理事件，在停止请求之后继续接收 summary 和剩余输出。

        One reader per stream drains stdout or stderr, closes its pipe, and reports EOF.
        The main thread handles events in order and keeps reading summary and remaining output
        after a stop request.
        """
        events: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=256)
        done = threading.Event()

        def enqueue(stream: str, line: str | None) -> None:
            while not done.is_set():
                try:
                    events.put((stream, line), timeout=0.1)
                    return
                except queue.Full:
                    continue

        def read_pipe(stream: str, pipe: BinaryIO) -> None:
            try:
                with pipe:
                    for line in pipe:
                        enqueue(stream, line.decode("utf-8", errors="replace"))
            except OSError as exc:
                enqueue("reader_error", f"{stream}: {exc}")
            finally:
                enqueue(stream, None)

        threads = []
        try:
            for stream, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
                assert pipe is not None
                reader = threading.Thread(target=read_pipe, args=(stream, pipe), daemon=True)
                reader.start()
                threads.append(reader)
            last_frame = time.monotonic()
            deadline = None
            stop_sent = False
            open_pipes = 2
            while open_pipes or process.poll() is None:
                now = time.monotonic()
                if self.interrupted and not stop_sent:
                    if not self.errors:
                        self.stop_reason = "user_stop"
                        print_status("正在停止，等待采集器汇总 / Stopping; waiting for summary.")
                    _send_stop(process)
                    stop_sent = True
                    deadline = now + STOP_TIMEOUT_S
                if deadline is None:
                    # 缺帧超时或接收失败时请求优雅停机。收到 summary 后也限时等待退出。
                    # Request a graceful stop on an idle timeout or receive error. Bound exit waiting after summary as well.
                    if self.pipeline.summary is None and now - last_frame >= IDLE_TIMEOUT_S:
                        self._fail(AdbError("等待 AGC 帧超时 / timed out waiting for frames"), "receive")
                    if self.errors:
                        _send_stop(process)
                        stop_sent = True
                        deadline = now + STOP_TIMEOUT_S
                    elif self.pipeline.summary is not None or not open_pipes:
                        deadline = now + STOP_TIMEOUT_S
                elif now >= deadline:
                    # 优雅收尾超时后才强制终止，再给读取线程短时间排空剩余事件。
                    # Force termination only after the graceful shutdown deadline, then briefly drain remaining events.
                    if self.forced_stop:
                        break
                    error = AdbError("采集器收尾超时 / collector shutdown timed out")
                    self._fail(error, "stop")
                    self.forced_stop = True
                    _terminate(process)
                    deadline = time.monotonic() + 1

                try:
                    stream, line = events.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    open_pipes -= 1
                    continue
                if stream == "stdout" and line.startswith(PREFIX):
                    last_frame = time.monotonic()
                self._handle_line(stream, line)
        finally:
            try:
                _send_stop(process)
                if process.poll() is None:
                    try:
                        process.wait(timeout=STOP_TIMEOUT_S)
                    except subprocess.TimeoutExpired:
                        self.forced_stop = True
                        _terminate(process)
                self.adb_returncode = process.returncode
            finally:
                done.set()
                for reader in threads:
                    reader.join(timeout=0.25)

        if self.adb_returncode and not self.forced_stop:
            self._fail(AdbError(f"adb shell exited with code {self.adb_returncode}"), "adb exit")
        summary = self.pipeline.summary
        if not self.errors:
            if summary is None:
                self._fail(ProtocolError("缺少 summary / capture ended without a summary"), "summary")
            else:
                self.stop_reason = "user_stop" if self.interrupted else summary["stop_reason"]

    def _handle_line(self, stream: str, line: str) -> None:
        # 先记录原始事件，再解码协议。只有 stdout 中精确匹配前缀的行允许进入解析器。
        # Record raw events before decoding. Only stdout lines with the exact prefix reach the parser.
        is_protocol = stream == "stdout" and line.startswith(PREFIX)
        event = "protocol" if is_protocol else "stdout_noise" if stream == "stdout" else stream
        if self.debug is not None and not self.debug_failed:
            try:
                self.debug.record(event, line)
            except (OSError, ValueError) as exc:
                self.debug_failed = True
                self._fail(exc, "debug archive")
        if stream == "reader_error":
            self._fail(AdbError(line), "receive")
        if not is_protocol:
            if detail := line.rstrip("\r\n"):
                print_status(f"[adb {stream}] {detail}")
            return
        try:
            frame = ProtocolParser.parse(line)
            assert frame is not None
            if self.errors:
                # 停止生成结果行后，仍可验证并保留最后的设备汇总。
                # Preserve a validated device summary even after result rows stop being produced.
                if frame["type"] == "summary" and self.pipeline.summary is None:
                    self.pipeline.record_summary(frame)
                return
            rows = self.pipeline.consume(frame)
        except (ValueError, OverflowError) as exc:
            self._fail(exc, "protocol")
            return
        try:
            if frame["type"] == "metadata":
                self._open_writer(frame)
            for row in rows:
                self._write(row)
        except (OSError, ValueError) as exc:
            self.writer_failed = True
            self._fail(exc, "output")

    def _open_writer(self, metadata: dict[str, object]) -> None:
        """在 metadata 锁定指标定义后打开结果写入器。 / Open the writer once metadata locks the counter definitions."""
        for field in ("collector_version", *IDENTITY_FIELDS):
            self.device[field] = metadata[field]
        self.writer = (
            CsvWriter(self.output, self.pipeline.counters) if self.file_format == "csv"
            else JsonWriter(self.output, self.device, self.started_at, self.pipeline.counters)
        )
        if self.console != "none":
            self.console_output = ConsoleOutput()
        print_status(f"正在采集 / Capturing: {self.device['gpu_model']} ({self.device['backend']})")

    def _write(self, row: WindowRecord) -> None:
        # 先持久化完整行，再按终端配置投影指标，行数只统计成功写入的窗口。
        # Save the full row before selecting console counters, and count only successfully written windows.
        assert self.writer is not None
        self.writer.write(row)
        self.row_count += 1
        self.has_values |= any(value is not None for value in row.values.values())
        if self.console_output is None:
            return
        values = {
            counter.name: row.values[counter.name]
            for counter in self.pipeline.counters if self.console == "all" or counter.is_key
        }
        self.console_output.write(json_line({
            "start_s": row.start_s, "end_s": row.end_s, "status": row.status, "values": values,
        }))

    def _result(self, elapsed_s: float, ended_at: str) -> CaptureResult:
        """没有落盘的可用值时为 failed。有可用值且出现主机、采样或设备汇总错误
        时为 partial，其余为 completed。终端预览故障单独记录。

        The session is failed if no written row contains a usable value. With usable values,
        host, sample, or collector summary errors make it partial. Other sessions are completed.
        Preview failures are recorded separately.
        """
        pipeline = self.pipeline
        summary = pipeline.summary
        collector_failed = summary and (summary["error_samples"] or summary["stop_reason"] == "error")
        degraded = self.errors or pipeline.sample_errors or collector_failed
        status: ResultStatus = "failed" if not self.has_values else "partial" if degraded else "completed"
        capture = {
            "collection_elapsed_s": round(elapsed_s, 3), "sample_count": pipeline.sample_count,
            "baseline_count": pipeline.baseline_count, "sample_span_s": pipeline.sample_span_s,
            "row_count": self.row_count, "missing_samples": pipeline.missing_samples,
            "has_values": self.has_values, "metadata_received": pipeline.metadata is not None,
            "sample_errors": dict(pipeline.sample_errors), "errors": list(self.errors),
            "console_error": self.console_output.error if self.console_output else None,
            "collector_summary": summary,
            "adb_returncode": self.adb_returncode, "forced_stop": self.forced_stop,
        }
        return CaptureResult(
            status, self.stop_reason, self.row_count, ended_at, capture,
            self.writer.path if self.writer is not None else None,
            self.debug.directory if self.debug is not None else None,
        )

    def _finish(self, started: float) -> CaptureResult:
        """结束预览并关闭结果与归档，已有输出写入故障时跳过结果发布。

        Close the preview, result, and archive. Skip result publication after an output write failure.
        """
        elapsed_s = time.monotonic() - started
        ended_at = timestamp()
        if self.console_output is not None:
            self.console_output.close()
            if error := self.console_output.error:
                print_status(f"[WARN] 终端数据输出已关闭 / console output closed: {error}")
        if self.writer is not None:
            try:
                if not self.writer_failed:
                    self.writer.finish(self._result(elapsed_s, ended_at))
            except (OSError, ValueError) as exc:
                self._fail(exc, "output finish")
            finally:
                try:
                    self.writer.close()
                except OSError as exc:
                    self._fail(exc, "output close")
        if self.debug is not None:
            try:
                complete = (
                    self.pipeline.summary is not None
                    and not self.debug_failed and not self.forced_stop
                )
                self.debug.finish(self._result(elapsed_s, ended_at), self.device, complete=complete)
            except (OSError, ValueError) as exc:
                self._fail(exc, "debug finish")
        return self._result(elapsed_s, ended_at)
