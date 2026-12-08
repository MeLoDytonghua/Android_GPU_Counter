// 实现协议入口和 GPU 后端共用的 fd 管理、设备探测和指标运算。
// Implements shared descriptor management, device discovery, and metric arithmetic for the entry point and GPU backends.
#include "collector.h"

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <utility>

namespace agc {

Fd::~Fd() { reset(); }

int Fd::release() { return std::exchange(fd_, -1); }

void Fd::reset(int fd) {
    if (fd_ >= 0) close(fd_);
    fd_ = fd;
}

// 采样时间和截止时刻共用单调时钟，避免系统墙钟调整干扰窗口计算。
// Sample timestamps and deadlines share a monotonic clock so wall-clock changes cannot skew window calculations.
uint64_t monotonic_ns() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return uint64_t(ts.tv_sec) * 1000000000 + uint64_t(ts.tv_nsec);
}

std::string read_text(const char* path) {
    Fd fd(open(path, O_RDONLY | O_CLOEXEC));
    if (!fd) return {};
    char data[512];
    const auto size = read(fd.get(), data, sizeof(data));
    if (size <= 0) return {};
    std::string result(data, size);
    const auto end = result.find_last_not_of(" \t\r\n");
    if (end == std::string::npos) return {};
    result.resize(end + 1);
    return result;
}

bool exists(const char* path) {
    struct stat info{};
    return stat(path, &info) == 0;
}

std::string hex_id(uint32_t id) {
    char buffer[11];
    std::snprintf(buffer, sizeof(buffer), "0x%08x", static_cast<unsigned>(id));
    return buffer;
}

std::string system_error(const char* action, int number) {
    return std::string(action) + ": " + std::strerror(number);
}

std::string error_code(int number, const char* fallback) {
    if (number == EACCES || number == EPERM) return "permission_denied";
    if (number == ENOENT || number == ENODEV) return "device_not_found";
    return fallback;
}

Permissions permissions(const char* path) {
    Permissions p;
    p.exists = exists(path);
    p.readable = access(path, R_OK) == 0;
    p.writable = access(path, W_OK) == 0;
    return p;
}

// 系统报告中的 GLES 渲染器用于补充型号线索，驱动返回的设备属性仍优先。
// The GLES renderer from the system report supplies a fallback model hint. Driver-reported device properties take precedence.
std::string renderer_name() {
    FILE* stream = popen("/system/bin/dumpsys -t 1 SurfaceFlinger", "r");
    if (!stream) return {};
    std::string renderer;
    char line[1024];
    while (fgets(line, sizeof(line), stream)) {
        const char* text = line + std::strspn(line, " \t");
        if (std::strncmp(text, "GLES:", 5) == 0) renderer = text + 5;
    }
    pclose(stream);
    return renderer;
}

Session open_session(const std::string& hint) {
    // 先问设备节点和内核，再用渲染器字符串补充识别。 / Query device nodes and the kernel before falling back to renderer text.
    if (exists("/dev/kgsl-3d0")) {
        auto qcom = open_kgsl(hint, {});
        if (qcom.error.code == "unsupported_gpu") {
            auto mali = exists("/dev/mali0") ? open_mali(hint, {}) : Session{};
            if (mali.backend || mali.gpu.supported) return mali;
        }
        return qcom;
    }
    if (exists("/dev/mali0")) return open_mali(hint, {});
    auto vendor_of = [](std::string name) {
        for (char& c : name) {
            if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        }
        if (name.find("adreno") != std::string::npos) return 1;
        if (name.find("mali") != std::string::npos || name.find("immortalis") != std::string::npos) return 2;
        return 0;
    };
    const int hinted = vendor_of(hint);
    const auto renderer = hinted ? std::string{} : renderer_name();
    const int vendor = hinted ? hinted : vendor_of(renderer);
    if (vendor == 1) return open_kgsl(hint, renderer);
    if (vendor == 2) return open_mali(hint, renderer);
    Session unknown;
    unknown.error = {"no_supported_gpu", "No KGSL or Mali device node or supported GPU identity found"};
    return unknown;
}

// 缺失输入和零分母让依赖它们的公式返回空值，实测为零的事件仍可参与计算。
// Missing inputs and zero denominators leave dependent metrics empty. A measured zero is still a valid input.
// 算术辅助函数传播缺失值，协议层将残留的非有限结果视为无效并写为 null。
// Arithmetic helpers propagate missing values. The protocol layer treats remaining non-finite results as invalid and writes null.
Number lookup(const Raw& raw, const std::string& name) {
    const auto it = raw.find(name);
    if (it == raw.end()) return {};
    return static_cast<double>(it->second);
}

Number ratio(Number numerator, Number denominator, double scale) {
    if (!numerator || !denominator || *denominator == 0) return {};
    return *numerator / *denominator * scale;
}

Number scaled(Number value, double scale) {
    return value ? Number(*value * scale) : Number{};
}

Number add(Number a, Number b) {
    return a && b ? Number(*a + *b) : Number{};
}

Number percent(Number numerator, Number denominator, bool clamp) {
    const auto value = ratio(numerator, denominator, 100);
    return value && clamp ? Number(std::clamp(*value, 0.0, 100.0)) : value;
}

} // namespace agc
