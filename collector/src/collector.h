// 定义协议入口与 KGSL、Mali 后端共享的设备身份、采样窗口和资源所有权契约。
// Defines the device identity, sampling-window, and resource ownership contracts shared by the entry point and GPU backends.
#pragma once

#include <algorithm>
#include <cstdint>
#include <map>
#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace agc {

// Fd 独占 fd 并在析构时关闭。get() 只借用，release() 交出所有权且不关闭，reset() 先关闭旧 fd。
// Fd owns and closes a descriptor. get() borrows it, release() hands it off without closing it,
// and reset() closes the old descriptor before replacing it.
class Fd {
public:
    explicit Fd(int fd = -1) : fd_(fd) {}
    ~Fd();
    Fd(const Fd&) = delete;
    Fd& operator=(const Fd&) = delete;
    int get() const { return fd_; }
    explicit operator bool() const { return fd_ >= 0; }
    int release();
    void reset(int fd = -1);
private:
    int fd_;
};

// 原始数据按事件名索引。派生指标用空 optional 表示缺失，使真实的零仍可报告。
// Raw data is keyed by event name. An empty optional marks missing metrics so measured zeros remain reportable.
using Raw = std::map<std::string, uint64_t>;
using Number = std::optional<double>;
using Values = std::vector<Number>;

// 定义指标名称、单位和说明，key 指示默认终端视图是否显示该指标。
// Describes a metric's name, unit, and meaning. key selects it for the default terminal view.
struct Counter {
    const char* name;
    const char* unit;
    const char* description;
    bool key;
};

// 记录当前进程对设备节点和 KGSL sysfs 的访问诊断，error 保留打开设备时的 errno。
// Records device-node and KGSL sysfs access diagnostics for the current process, with errno from open() in error.
struct Permissions {
    bool exists = false;
    bool readable = false;
    bool writable = false;
    int error = 0;
    bool perfcounter_exists = false;
    bool perfcounter_writable = false;
    bool gpubusy_readable = false;
};

// 保存设备身份和指标目录。supported 表示找到匹配布局，Session 表示后端是否就绪。
// Carries identity and metric metadata. supported marks a matching layout, while Session indicates backend readiness.
struct Gpu {
    std::string vendor = "unknown";
    std::string model;
    std::string id;
    std::string arch;
    std::string backend;
    std::string node;
    std::optional<unsigned> cores;
    bool supported = false;
    Permissions permissions;
    std::vector<Counter> counters;
};

struct Error {
    std::string code;
    std::string message;
};

// time 是单调时钟上的样本结束时刻，单位为纳秒。duration 为 0 时用相邻读数的时间差作为窗口长度。
// time is the sample end on the monotonic clock in nanoseconds. A zero duration selects the time between readings.
// KGSL raw 含累计硬件事件与驱动提供的 gpubusy 值，Mali raw 则含 dump 窗口计数。
// KGSL raw holds cumulative hardware events and driver-reported gpubusy values. Mali raw holds dump-window counts.
struct Reading {
    Raw raw;
    uint64_t time = 0;
    uint64_t duration = 0;
};

// values 与 Gpu::counters 同序。reset 标记检测到计数器回退，未受影响的指标仍可用。
// values follow Gpu::counters order. reset records a counter rollback, and unaffected metrics remain usable.
struct Evaluation {
    Values values;
    bool reset = false;
};

// 入口和可轮询的后端共享停机状态，使采样间隔和驱动等待都能响应宿主停止请求。
// Shares stop state between the entry point and pollable backends so both waits can respond to host shutdown.
class StopInput {
public:
    void wait(uint64_t deadline, int reader = -1);
    const char* reason() const { return reason_; }
private:
    std::string line_;
    const char* reason_ = nullptr;
};

// read() 负责硬件 I/O，evaluate() 按后端的窗口语义和实际秒数生成派生指标。
// read() performs hardware I/O. evaluate() derives metrics using the backend's window semantics and actual duration in seconds.
class Backend {
public:
    virtual ~Backend() = default;
    virtual bool read(Reading& sample, std::string& error, StopInput* input = nullptr) = 0;
    virtual Evaluation evaluate(const Reading& current, const Reading& previous,
                                double seconds) const = 0;
};

// backend 非空表示初始化及基线读取成功。Session 独占后端，失败时仍保留已取得的身份和错误。
// A non-null backend indicates successful initialization and baseline acquisition.
// Session owns the backend and retains identity and error details on failure.
struct Session {
    Gpu gpu;
    Error error;
    Reading baseline;
    std::unique_ptr<Backend> backend;
};

uint64_t monotonic_ns();
bool interrupted();
std::string read_text(const char* path);
bool exists(const char* path);
std::string hex_id(uint32_t id);
std::string system_error(const char* action, int number);
std::string error_code(int number, const char* fallback);
Permissions permissions(const char* path);
std::string renderer_name();
Session open_session(const std::string& hint);
Session open_kgsl(const std::string& hint, const std::string& renderer);
Session open_mali(const std::string& hint, const std::string& renderer);
Number lookup(const Raw& raw, const std::string& name);
Number ratio(Number numerator, Number denominator, double scale = 1);
Number scaled(Number value, double scale);
Number add(Number a, Number b);
Number percent(Number numerator, Number denominator, bool clamp = false);

} // namespace agc
