// 设备入口打开会话、调度采样、响应停机请求，并向主机发送 @AGC 帧。
// The device entry point opens sessions, schedules samples, handles shutdown, and emits @AGC frames to the host.
// 后端提供硬件读数和派生值，JSON 辅助模块编码帧内容。
// Backends supply readings and derived metrics, and JSON helpers encode the frame payload.
#include "collector.h"
#include "json_writer.h"

#include <cerrno>
#include <charconv>
#include <csignal>
#include <cstdio>
#include <fcntl.h>
#include <poll.h>
#include <unistd.h>

namespace agc {
namespace {

// 信号处理器只设置 sig_atomic_t 标志以保持异步信号安全，资源释放与汇总由主循环完成。
// The handler only sets a sig_atomic_t flag to remain async-signal-safe. The main loop handles cleanup and summary output.
volatile sig_atomic_t stop_signal = 0;

void on_signal(int) { stop_signal = 1; }

bool install_signals() {
    struct sigaction action{};
    sigemptyset(&action.sa_mask);
    action.sa_handler = on_signal;
    if (sigaction(SIGINT, &action, nullptr) || sigaction(SIGTERM, &action, nullptr)) return false;
    // 对端关闭协议管道时，让 write() 返回错误，以便走正常清理路径。
    // When the peer closes the protocol pipe, let write() fail so normal cleanup still runs.
    action.sa_handler = SIG_IGN;
    return sigaction(SIGPIPE, &action, nullptr) == 0;
}

bool emit(int fd, const Object& frame) {
    const std::string line = "@AGC " + frame.str() + '\n';
    size_t offset = 0;
    while (offset < line.size()) {
        const auto written = write(fd, line.data() + offset, line.size() - offset);
        if (written > 0) offset += static_cast<size_t>(written);
        else if (written == 0 || errno != EINTR || interrupted()) return false;
    }
    return true;
}

struct Options {
    bool probe = false;
    bool raw = false;
    int interval = 1000;
    std::string hint;
};

bool parse(int argc, char** argv, Options& options) {
    if (argc < 2) return false;
    const std::string_view cmd(argv[1]);
    if (cmd != "probe" && cmd != "capture") return false;
    options.probe = cmd == "probe";
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg(argv[i]);
        if (arg == "--gpu-model-hint" && i + 1 < argc) {
            options.hint = argv[++i];
        } else if (arg == "--raw" && !options.probe) {
            options.raw = true;
        } else if (arg == "--interval-ms" && !options.probe && i + 1 < argc) {
            const std::string_view value(argv[++i]);
            const auto end = value.data() + value.size();
            const auto parsed = std::from_chars(value.data(), end, options.interval);
            if (parsed.ec != std::errc{} || parsed.ptr != end || options.interval < 1) return false;
        } else {
            return false;
        }
    }
    return true;
}

std::string counter_list(const std::vector<Counter>& counters) {
    std::string list = "[";
    for (const auto& counter : counters) {
        Object item;
        item.string("name", counter.name);
        item.string("unit", counter.unit);
        item.string("description", counter.description);
        item.boolean("is_key", counter.key);
        if (list.size() > 1) list += ',';
        list += item.str();
    }
    return list + ']';
}

Object protocol_header(const char* type) {
    Object frame;
    frame.string("type", type);
    frame.string("protocol_version", "1");
    frame.string("collector_version", "0.1.0");
    return frame;
}

void identity(Object& frame, const Gpu& gpu) {
    frame.string("vendor", gpu.vendor);
    frame.string("gpu_model", gpu.model);
    frame.string("gpu_id", gpu.id);
    frame.string("architecture", gpu.arch);
    frame.string("backend", gpu.backend);
}

// probe 通过同一套初始化和首读验证可用性，先释放后端，再报告身份、权限和指标目录。
// probe checks readiness through the same initialization and first read.
// It releases the backend before reporting identity, permissions, and metrics.
int probe(int fd, Session session) {
    const bool ready = bool(session.backend);
    session.backend.reset();
    const auto& gpu = session.gpu;
    Object frame = protocol_header("probe");
    frame.boolean("ok", ready);
    identity(frame, gpu);
    frame.field("shader_cores", gpu.cores ? std::to_string(*gpu.cores) : "null");
    frame.string("device_node", gpu.node);
    const auto& p = gpu.permissions;
    Object perms;
    perms.boolean("device_exists", p.exists);
    perms.boolean("device_readable", p.readable);
    perms.boolean("device_writable", p.writable);
    perms.integer("device_errno", p.error);
    perms.boolean("perfcounter_sysfs_exists", p.perfcounter_exists);
    perms.boolean("perfcounter_sysfs_writable", p.perfcounter_writable);
    perms.boolean("gpubusy_readable", p.gpubusy_readable);
    frame.field("permissions", perms.str());
    frame.boolean("supported", gpu.supported);
    frame.boolean("ready", ready);
    frame.field("error_code", nullable(session.error.code));
    frame.field("error_message", nullable(session.error.message));
    frame.field("counters", counter_list(gpu.counters));
    return emit(fd, frame) && ready ? 0 : 2;
}

bool sample(int fd, uint64_t seq, uint64_t elapsed, uint64_t duration, const char* status,
            const std::string& error, const Object& values, const Raw* raw) {
    Object frame;
    frame.string("type", "sample");
    frame.integer("seq", seq);
    frame.integer("timestamp_ns", elapsed);
    frame.integer("interval_ns", duration);
    frame.string("status", status);
    frame.field("error", nullable(error));
    frame.field("values", values.str());
    if (raw) {
        Object contents;
        for (const auto& [name, value] : *raw) contents.integer(name, value);
        frame.field("raw", contents.str());
    }
    return emit(fd, frame);
}

int init_error(int fd, const Error& error) {
    Object frame;
    frame.string("type", "error");
    frame.string("stage", "init");
    frame.string("error_code", error.code);
    frame.string("message", error.message);
    emit(fd, frame);
    return 2;
}

int capture(int fd, Session session, const Options& options) {
    if (!session.backend) return init_error(fd, session.error);

    // capture 先发送目录与基线，再逐窗发送派生值。基线提供时间原点和累计计数器的差分起点。
    // capture sends metadata and baseline before the derived windows. The baseline anchors elapsed time and cumulative counter deltas.
    auto metadata = protocol_header("metadata");
    identity(metadata, session.gpu);
    metadata.integer("interval_ms", options.interval);
    metadata.field("counters", counter_list(session.gpu.counters));
    const auto& counters = session.gpu.counters;
    Reading previous = std::move(session.baseline);
    const uint64_t start = previous.time;
    const uint64_t period = static_cast<uint64_t>(options.interval) * 1000000;
    uint64_t last_read = monotonic_ns();
    uint64_t deadline = last_read + period;
    uint64_t count = 0, valid_count = 0, error_count = 0;
    const bool baseline_sent = emit(fd, metadata) &&
        sample(fd, 0, 0, 0, "baseline", {}, {}, options.raw ? &previous.raw : nullptr);
    if (baseline_sent) count = 1;
    const char* reason = baseline_sent ? nullptr : "error";
    StopInput input;
    while (!reason) {
        input.wait(deadline);
        reason = input.reason();
        if (reason) break;
        Reading current;
        std::string error;
        bool read_ok = session.backend->read(current, error, &input);
        const uint64_t read_time = monotonic_ns();
        if (input.reason() || interrupted()) {
            reason = input.reason() ? input.reason() : "signal";
            break;
        }
        // 检查样本结束时刻递增且窗口未早于基线。失败帧用设备单调时钟推进时间轴，指标保持缺失。
        // Require advancing sample end times and windows at or after baseline.
        // Error frames advance the timeline using the device monotonic clock and leave metrics missing.
        if (read_ok && (current.time <= previous.time || current.duration > current.time - start)) {
            error = "Hardware sample timestamps moved backwards or overlap the baseline";
            read_ok = false;
        }
        if (!read_ok) {
            current.time = previous.time + std::max<uint64_t>(1, read_time - last_read);
            current.duration = 0;
        }
        last_read = read_time;
        // 优先使用驱动给出的窗口长度，否则使用相邻读数的结束时刻差。
        // Prefer the driver's explicit window duration and otherwise use the difference between consecutive sample end times.
        const uint64_t duration = current.duration ? current.duration : current.time - previous.time;
        Evaluation result{Values(counters.size()), false};
        if (read_ok) result = session.backend->evaluate(current, previous, duration / 1e9);
        size_t valid = 0;
        Object values;
        for (size_t i = 0; i < counters.size(); ++i) {
            const auto value = result.values[i];
            if (value && std::isfinite(*value)) ++valid;
            values.field(counters[i].name, json(value));
        }
        const char* status;
        if (!read_ok) {
            status = "error";
        } else if (valid == counters.size()) {
            status = "ok";
        } else if (valid) {
            status = "partial";
            error = result.reset ? "Hardware counter reset" : "Some counters are unavailable";
        } else if (result.reset) {
            status = "reset";
            error = "Hardware counter reset";
        } else {
            status = "error";
            error = "No counter could be calculated";
        }
        if (!sample(fd, count, current.time - start, duration, status, error, values,
                    options.raw ? &current.raw : nullptr)) {
            reason = interrupted() ? "signal" : "error";
            break;
        }
        ++count;
        if (valid) ++valid_count;
        else ++error_count;
        if (!read_ok) {
            reason = "error";
            break;
        }
        previous = std::move(current);
        // 用 CLOCK_MONOTONIC 的绝对时刻保持采样节奏，跳过已错过的周期以避免连续补采。
        // Keep an absolute CLOCK_MONOTONIC cadence and skip missed periods to avoid back-to-back catch-up samples.
        const uint64_t now = monotonic_ns();
        deadline += period * (now >= deadline ? (now - deadline) / period + 1 : 1);
    }

    // 先释放硬件计数器，再用 summary 通知主机采集已结束。
    // Release hardware counters before notifying the host of shutdown with summary.
    session.backend.reset();
    Object summary;
    summary.string("type", "summary");
    summary.string("stop_reason", reason);
    summary.integer("sample_count", count);
    summary.integer("valid_samples", valid_count);
    summary.integer("error_samples", error_count);
    emit(fd, summary);
    return 0;
}

} // namespace

bool interrupted() { return stop_signal != 0; }

// 用 poll(STDIN_FILENO) 监听 stop 行或 EOF，使等待截止时刻的过程可被宿主打断。
// poll(STDIN_FILENO) listens for a stop line or EOF so the host can interrupt the wait for a deadline.
// Mali 等待 dump 时也传入 reader fd，同一处等待同时响应驱动就绪和宿主停机。
// Mali also supplies its reader fd when waiting for a dump, so one wait handles both driver readiness and host shutdown.
void StopInput::wait(uint64_t deadline, int reader) {
    while (!reason_) {
        if (interrupted()) {
            reason_ = "signal";
            return;
        }
        const auto now = monotonic_ns();
        const uint64_t remaining = now < deadline ? deadline - now : 0;
        // 即使信号恰好在 poll 前到达，等待窗口也不超过 25 ms。 / Bound the pre-poll signal race to 25 ms.
        const int ms = static_cast<int>(std::min<uint64_t>(25, (remaining + 999999) / 1000000));
        pollfd fds[] = {{STDIN_FILENO, POLLIN, 0}, {reader, POLLIN, 0}};
        if (poll(fds, 2, ms) < 0) {
            if (errno != EINTR) reason_ = "error";
            continue;
        }
        if (interrupted()) {
            reason_ = "signal";
            return;
        }
        const auto events = fds[0].revents;
        if (events & POLLNVAL) reason_ = "stdin_eof";
        else if (events & (POLLIN | POLLHUP)) {
            char data[256];
            const auto count = read(STDIN_FILENO, data, sizeof(data));
            if (count == 0) reason_ = "stdin_eof";
            if (count < 0 && errno != EINTR && errno != EAGAIN) reason_ = "error";
            for (ssize_t i = 0; i < count; ++i) {
                if (data[i] == '\n') {
                    if (line_ == "stop" || line_ == "stop\r") {
                        reason_ = "stdin_stop";
                        return;
                    }
                    line_.clear();
                } else if (line_.size() < 6) {
                    line_ += data[i];
                }
            }
        } else if (events & POLLERR) reason_ = "error";
        if (fds[1].revents || monotonic_ns() >= deadline) return;
    }
}

} // namespace agc

int main(int argc, char** argv) {
    // dup 保存原 stdout 作为专用协议 fd，再用 dup2 将 fd 1 重定向到 stderr，防止驱动或库的
    // stdout 杂讯混入 @AGC 帧。FD_CLOEXEC 防止外部命令继承协议 fd。
    // dup saves the original stdout as the protocol fd. dup2 redirects fd 1 to stderr to keep
    // driver or library noise out of @AGC frames. FD_CLOEXEC keeps external commands from inheriting the protocol fd.
    const int proto_fd = dup(STDOUT_FILENO);
    if (proto_fd < 0) {
        std::perror("dup stdout");
        return 2;
    }
    agc::Fd protocol(proto_fd);
    if (dup2(STDERR_FILENO, STDOUT_FILENO) < 0 ||
        fcntl(proto_fd, F_SETFD, FD_CLOEXEC) < 0 || !agc::install_signals()) {
        std::perror("initialize protocol");
        return 2;
    }

    agc::Options options;
    if (!agc::parse(argc, argv, options)) {
        const char* message = "Usage: android_gpu_collector probe [--gpu-model-hint MODEL] or "
                              "capture [--interval-ms MS] [--raw] [--gpu-model-hint MODEL]";
        if (argc > 1 && std::string_view(argv[1]) == "probe") {
            agc::Session invalid;
            invalid.error = {"counter_init_failed", message};
            return agc::probe(proto_fd, std::move(invalid));
        }
        return agc::init_error(proto_fd, {"invalid_arguments", message});
    }
    auto session = agc::open_session(options.hint);
    return options.probe ? agc::probe(proto_fd, std::move(session)) :
                           agc::capture(proto_fd, std::move(session), options);
}
