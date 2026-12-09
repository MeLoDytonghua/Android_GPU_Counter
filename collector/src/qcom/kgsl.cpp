// Adreno 后端通过 KGSL 识别 GPU、注册全设备硬件事件，并将原始读数换算成协议指标。
// The Adreno backend identifies the GPU through KGSL, registers device-wide events, and converts readings into protocol metrics.
#include "../collector.h"

#include <cerrno>
#include <cctype>
#include <cstdio>
#include <fcntl.h>
#include <sstream>
#include <string_view>
#include <sys/ioctl.h>
#include <unistd.h>

namespace agc {
namespace {

// KGSL UAPI 使用调用进程的原生指针与 size_t/unsigned long 宽度。ioctl 编码包含结构大小，
// 因此 arm32 的请求布局交由内核 compat ioctl 转换。下方断言覆盖两种 ABI 的结构大小。
// KGSL UAPI uses the caller's native pointer, size_t, and unsigned long widths. The ioctl code embeds
// the struct size, so arm32 requests use the kernel's compat ioctl translation. The assertions check both ABI layouts.
// https://android.googlesource.com/kernel/msm.git/+/22ba0d986cb09f28ee9e10f9a90b602802119565/include/uapi/linux/msm_kgsl.h
// Linux Foundation / Qualcomm msm_kgsl.h: GPL-2.0 WITH Linux-syscall-note.
// Google hardware-perfcounter: Copyright 2021 Google LLC, Apache-2.0.
struct DeviceInfo {
    unsigned device_id, chip_id, mmu_enabled;
    unsigned long gmem_base;
    unsigned gpu_id;
    size_t gmem_size;
};
struct Property { unsigned type; DeviceInfo* value; size_t size; };
struct CounterGet { uint32_t group, selector, low, high, pad; };
struct CounterPut { uint32_t group, selector, pad[2]; };
struct CounterData { uint32_t group, selector; uint64_t value; };
struct CounterRead { CounterData* data; uint32_t count, pad[2]; };

constexpr auto get_property = _IOWR(0x09, 0x02, Property);
constexpr auto counter_get = _IOWR(0x09, 0x38, CounterGet);
constexpr auto counter_put = _IOW(0x09, 0x39, CounterPut);
constexpr auto counter_read = _IOWR(0x09, 0x3b, CounterRead);
static_assert(sizeof(Property) == (sizeof(void*) == 8 ? 24 : 12));
static_assert(sizeof(CounterRead) == (sizeof(void*) == 8 ? 24 : 16));
static_assert(sizeof(CounterData) == 16 && sizeof(CounterGet) == 20 && sizeof(CounterPut) == 16);

enum Group : uint32_t { rbbm = 1, pc = 2, hlsq = 4, tse = 6, uche = 8, tp = 9, sp = 10,
                       vbif = 13, bv_pc = 0x2d };

constexpr char node[] = "/dev/kgsl-3d0";
constexpr char model_path[] = "/sys/class/kgsl/kgsl-3d0/gpu_model";
constexpr char enable_path[] = "/sys/class/kgsl/kgsl-3d0/perfcounter";
constexpr char busy_path[] = "/sys/class/kgsl/kgsl-3d0/gpubusy";

constexpr Counter metrics[] = {
    {"GPU Utilization", "%", "Busy time divided by total time from KGSL gpubusy", true},
    {"GPU Bus Busy", "%", "UCHE stalls and external bus beats normalized by active cycles", true},
    {"Shaders Busy", "%", "SP or TP busy cycles normalized by shader capacity", true},
    {"Read Total", "MB/s", "External bus read bandwidth in MiB per second", true},
    {"Write Total", "MB/s", "External bus write bandwidth in MiB per second", true},
    {"Texture L2 Miss", "%", "Texture L2 miss estimate from read beats and requests", true},
    {"Stalled on System Memory", "%", "UCHE arbiter stalls normalized by active cycles", true},
    {"Pre-Clipped Polygons", "K/s", "Tiler input primitives in thousands per second", false},
    {"Vertices Shaded", "K/s", "Vertex shader invocations in thousands per second", false},
    {"Fragments Shaded", "K/s", "Shaded fragments in thousands per second", false},
};

// cores 是着色器处理器（SP）核心数，用于着色器容量归一化。
// cores is the number of shader processor (SP) cores, used to normalize shader capacity.
// bus_scale 把 GPU 活跃周期折算成总线估算分母。uses_vbif 选择 VBIF 事件，其余走 GBIF。
// bus_scale converts GPU active cycles to the bus estimate's denominator. uses_vbif selects VBIF events, otherwise GBIF is used.
// single_channel 只注册并使用 AXI0，双通道型号则合计 AXI0 和 AXI1。
// single_channel registers and uses only AXI0. Dual-channel models sum AXI0 and AXI1.
struct Product {
    unsigned model, generation, cores, bus_scale;
    uint32_t chip;
    const char* name = nullptr;
    bool single_channel = false;
    bool uses_vbif = false;
};

// 型号、chip ID 与 SP 核心数参考 Mesa freedreno_devices.py。generation 选择事件表，702/704 使用 A6xx 选择器。
// Model, chip ID, and SP core count draw on Mesa freedreno_devices.py. generation selects the event table,
// with A6xx selectors for 702/704.
// https://gitlab.freedesktop.org/mesa/mesa/-/raw/main/src/freedreno/common/freedreno_devices.py
// A630 使用 VBIF，其余型号按公开 KGSL GPU 表使用 GBIF。 / A630 uses VBIF; the other models use GBIF per the public KGSL tables.
// 与 Snapdragon Profiler 对照采集时，Adreno 740v2（a7xx_gen2）在 bus_scale = 2 时吻合，
// Adreno 830v2（A8xx，继承 a7xx_gen3）在 bus_scale = 4 时吻合。按 Mesa 子代划分，
// a7xx_gen1/a7xx_gen2 取 2，a7xx_gen3（Adreno 750）及 A8xx 取 4。其余 A7xx/A8xx 型号的系数为推定值，待实机验证。
// Side-by-side captures matched Snapdragon Profiler at bus_scale = 2 on Adreno 740v2 (a7xx_gen2)
// and 4 on Adreno 830v2 (A8xx, which inherits a7xx_gen3). Following the Mesa sub-generation split,
// a7xx_gen1/a7xx_gen2 use 2 and a7xx_gen3 (Adreno 750) and A8xx use 4. Values for all other
// A7xx/A8xx models are inferred and await on-device verification.
constexpr Product products[] = {
    {605, 6, 1, 2, 0, nullptr, true}, {608, 6, 1, 2, 0, nullptr, true},
    {610, 6, 1, 2, 0, nullptr, true}, {612, 6, 1, 2, 0, nullptr, true},
    {613, 6, 1, 2, 0, nullptr, true}, {615, 6, 1, 2, 0}, {616, 6, 1, 2, 0},
    {618, 6, 1, 2, 0}, {619, 6, 1, 2, 0}, {620, 6, 1, 2, 0},
    {621, 6, 2, 2, 0x06020100}, {623, 6, 2, 2, 0x06020300},
    {630, 6, 2, 2, 0, nullptr, false, true}, {635, 6, 2, 2, 0x06030500},
    {640, 6, 2, 2, 0}, {643, 6, 2, 2, 0}, {644, 6, 3, 2, 0},
    {650, 6, 3, 2, 0}, {660, 6, 3, 2, 0}, {662, 6, 3, 2, 0x06060201},
    {663, 6, 3, 2, 0x06060300}, {680, 6, 4, 4, 0}, {690, 6, 8, 4, 0},
    {702, 6, 1, 4, 0x07002000, nullptr, true}, {704, 6, 1, 4, 0x07000400, nullptr, true},
    {722, 7, 1, 2, 0x43020100}, {725, 7, 4, 2, 0x07030002},
    {730, 7, 4, 2, 0x07030001}, {735, 7, 3, 2, 0x43030b00},
    {740, 7, 6, 2, 0x43050a01}, {740, 7, 6, 2, 0x43050b00, "Adreno 740v3"},
    {750, 7, 6, 4, 0x43051401}, {0, 7, 6, 2, 0x43050a00, "Adreno A32"},
    {0, 7, 3, 2, 0x43030c00, "Adreno X1-45"}, {0, 7, 6, 2, 0x43050c01, "Adreno X1-85"},
    {810, 8, 1, 4, 0x44010000}, {829, 8, 4, 4, 0x44030a20},
    {830, 8, 6, 4, 0x44050001}, {830, 8, 6, 4, 0x44050000},
    {840, 8, 6, 4, 0x44050a31}, {0, 8, 6, 4, 0x44070031, "Adreno X2-85"},
    {0, 8, 8, 4, 0x44070041, "Adreno X2-90"},
};

const Product* by_model(unsigned model) {
    if (model) for (const auto& product : products) if (product.model == model) return &product;
    return nullptr;
}

const Product* by_chip(uint32_t chip) {
    if (!chip) return nullptr;
    for (const auto& product : products) if (product.chip == chip) return &product;
    // 精确 chip ID 优先匹配变体，传统编码可再从 core/major/minor 拼出三位型号。
    // Exact chip IDs match variants first. Legacy encodings can also yield a three-digit model from core/major/minor.
    const auto core = chip >> 24;
    const auto major = (chip >> 16) & 0xff;
    const auto minor = (chip >> 8) & 0xff;
    if (core >= 6 && core <= 8 && major < 10 && minor < 10) {
        return by_model(core * 100 + major * 10 + minor);
    }
    return nullptr;
}

struct ModelIdentity {
    const Product* product = nullptr;
    bool identified = false;
};

ModelIdentity from_text(std::string text) {
    for (char& c : text) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    size_t start = text.find("adreno");
    if (start != std::string::npos) start += 6;
    else if (text.rfind("fd", 0) == 0) start = 2;
    else start = 0;
    start = text.find_first_not_of(" \t", start);
    if (start == std::string::npos) return {};
    if (text.compare(start, 4, "(tm)") == 0) start = text.find_first_not_of(" \t", start + 4);
    if (start == std::string::npos) return {};
    const auto digit = [&](size_t i) { return text[i] >= '0' && text[i] <= '9'; };
    if (start + 3 <= text.size() && digit(start) && digit(start + 1) && digit(start + 2) &&
        (start + 3 == text.size() || !digit(start + 3))) {
        return {by_model((text[start] - '0') * 100 + (text[start + 1] - '0') * 10 + text[start + 2] - '0'), true};
    }
    for (const auto& product : products) {
        if (product.model || !product.name) continue;
        std::string needle(product.name + 7);
        for (char& c : needle) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
        if (text.compare(start, needle.size(), needle) == 0) return {&product, true};
    }
    return {};
}

struct Selectors {
    unsigned active, stalls, texture_beats, texture_requests, shader, primitives, vertices;
    double texture_miss_scale;
};
// 事件选择器来自 Mesa a{6,7,8}xx_perfcntrs.xml。A6xx 的 texture_miss_scale 取自 Mesa fd_pps_a6xx.cc 的 0.5，待实机验证。
// A7xx 采用 Mesa fd_pps_a7xx.cc 的 2.0，已在 Adreno 740v2 上与 Snapdragon Profiler 对照确认。
// A8xx 取 1.0，已在 Adreno 830v2（Android 17，非 Root）上与 Snapdragon Profiler 对照确认，
// 取代 Mesa fd_pps_a8xx.cc 从 A7xx 沿用的 2.0。
// Selector IDs come from Mesa a{6,7,8}xx_perfcntrs.xml. A6xx uses texture_miss_scale 0.5 from Mesa fd_pps_a6xx.cc, pending device verification.
// A7xx uses 2.0 from Mesa fd_pps_a7xx.cc, verified side by side with Snapdragon Profiler on Adreno 740v2.
// A8xx uses 1.0, verified side by side with Snapdragon Profiler on Adreno 830v2 (Android 17, non-root),
// replacing the 2.0 factor that Mesa fd_pps_a8xx.cc copied from A7xx.
constexpr Selectors selectors[] = {
    {6, 1, 4, 9, 0, 6, 26, 0.5},
    {6, 1, 4, 9, 0, 6, 25, 2.0},
    {3, 2, 26, 12, 1, 7, 73, 1.0},
};

class Kgsl final : public Backend {
public:
    explicit Kgsl(const Product& product) : product_(product) {}
    ~Kgsl() override {
        // 每次成功的 PERFCOUNTER_GET 都持有一个引用。按注册逆序执行 PERFCOUNTER_PUT，再由 Fd 关闭设备。
        // Each successful PERFCOUNTER_GET holds a reference. Issue PERFCOUNTER_PUT in reverse registration order before Fd closes the device.
        for (auto it = data_.rbegin(); it != data_.rend(); ++it) {
            CounterPut put{it->group, it->selector, {}};
            if (ioctl(fd.get(), counter_put, &put) < 0) {
                std::fprintf(stderr, "KGSL PUT %u:%u: %s\n", put.group, put.selector,
                             system_error("ioctl", errno).c_str());
            }
        }
    }

    // 事件分组覆盖 GPU 活跃、UCHE、着色器、图元与外部总线。只把注册成功的事件加入批量读清单。
    // Groups cover GPU activity, UCHE, shaders, geometry, and the external bus. Only successful registrations enter the batch read list.
    void activate() {
        data_.reserve(18);
        names_.reserve(18);
        const bool a8 = product_.generation == 8;
        const bool a6 = product_.generation == 6;
        const auto& s = selectors[product_.generation - 6];
        add_counter(rbbm, s.active, a8 ? "RBBM_US_STATUS_MASKED" : "RBBM_STATUS_MASKED");
        add_counter(uche, s.stalls, "UCHE_STALL_CYCLES_ARBITER");
        add_counter(uche, s.texture_beats, "UCHE_VBIF_READ_BEATS_TP");
        add_counter(uche, s.texture_requests, "UCHE_READ_REQUESTS_TP");
        sp_active_ = add_counter(sp, s.shader, "SP_BUSY_CYCLES");
        add_counter(tp, s.shader, "TP_BUSY_CYCLES");
        add_counter(tse, s.primitives, a8 ? "TSE_BE_INPUT_PRIM" : "TSE_INPUT_PRIM");
        add_counter(pc, s.vertices, a8 ? "PC_S_VS_INVOCATIONS" : "PC_VS_INVOCATIONS");
        // A7xx/A8xx 的顶点计数可合并分箱通道。A6xx 片元优先按 quad 换算，否则用 pixel 计数。
        // A7xx/A8xx vertex counts can include the binning path. A6xx prefers quad-based fragment counts and otherwise uses pixel counts.
        if (!a6) bv_active_ = add_counter(bv_pc, s.vertices, "BV_PC_VS_INVOCATIONS");
        if (a6) {
            quads_ = add_counter(hlsq, 8, "HLSQ_QUADS");
            if (!quads_) add_counter(hlsq, 19, "HLSQ_PIXELS");
        } else {
            add_counter(sp, 101, "SP_PIXELS");
        }
        // A8xx 同时尝试注册全通道带宽事件。总线忙碌估算仍使用下方逐通道事件。
        // A8xx also attempts all-channel bandwidth events. The bus-busy estimate still uses the per-channel events below.
        if (a8) {
            read_all_ = add_counter(vbif, 150, "GBIF_READ_BEAT_ALL_CHANNELS");
            write_all_ = add_counter(vbif, 151, "GBIF_WRITE_BEAT_ALL_CHANNELS");
        }
        const bool old_bus = product_.uses_vbif;
        read_names_ = old_bus ? BusNames{"VBIF_AXI0_READ_DATA_BEATS_TOTAL", "VBIF_AXI1_READ_DATA_BEATS_TOTAL"}
                              : BusNames{"GBIF_AXI0_READ_DATA_BEATS_TOTAL", "GBIF_AXI1_READ_DATA_BEATS_TOTAL"};
        write_names_ = old_bus ? BusNames{"VBIF_AXI0_WRITE_DATA_BEATS_TOTAL", "VBIF_AXI1_WRITE_DATA_BEATS_TOTAL"}
                               : BusNames{"GBIF_AXI0_WRITE_DATA_BEATS_TOTAL", "GBIF_AXI1_WRITE_DATA_BEATS_TOTAL"};
        add_counter(vbif, old_bus ? 63 : 34, read_names_.first);
        add_counter(vbif, old_bus ? 84 : 46, write_names_.first);
        if (!product_.single_channel) {
            add_counter(vbif, old_bus ? 64 : 35, read_names_.second);
            add_counter(vbif, old_bus ? 85 : 47, write_names_.second);
        }
    }

    bool read(Reading& reading, std::string& error, StopInput* = nullptr) override {
        if (data_.empty()) {
            error = last_error_.empty() ? "No KGSL hardware counter could be registered" : last_error_;
            error_number = activation_denied_ ? EACCES : 0;
            return false;
        }
        CounterRead request{data_.data(), static_cast<uint32_t>(data_.size()), {}};
        if (ioctl(fd.get(), counter_read, &request) < 0) {
            error_number = errno;
            error = system_error("KGSL PERFCOUNTER_READ", error_number);
            return false;
        }
        for (size_t i = 0; i < data_.size(); ++i) reading.raw.emplace(names_[i], data_[i].value);
        // gpubusy 提供驱动已配对的忙碌与总时间，本次读数直接用于利用率计算。
        // gpubusy provides driver-paired busy and total times. The current pair is used directly for utilization.
        std::istringstream sysfs(read_text(busy_path));
        uint64_t busy = 0, total = 0;
        if (sysfs >> busy >> total) {
            reading.raw.emplace("gpubusy_busy", busy);
            reading.raw.emplace("gpubusy_total", total);
        }
        reading.time = monotonic_ns();
        return true;
    }

    Evaluation evaluate(const Reading& current, const Reading& previous, double dt) const override {
        Evaluation result;
        // 对注册的累计事件逐项做差。IFPC（帧间断电）等重置可能让 GBIF 读数回退。
        // 回退事件标为缺失，窗口记录 reset；其它事件仍可参与计算，无需推断计数器位宽。
        // Difference each registered cumulative event. Resets such as IFPC (inter-frame power collapse)
        // can make GBIF readings decrease. Omit the affected deltas and flag reset while retaining other
        // events, without relying on an assumed wrap width.
        Raw delta;
        for (const char* name : names_) {
            const auto cur = current.raw.find(name);
            const auto prev = previous.raw.find(name);
            if (cur == current.raw.end() || prev == previous.raw.end()) continue;
            if (cur->second < prev->second) result.reset = true;
            else delta.emplace(name, cur->second - prev->second);
        }
        const auto d = [&](const char* key) { return lookup(delta, key); };
        const auto bus = [&](BusNames names) {
            const auto first = d(names.first);
            return product_.single_channel ? first : add(first, d(names.second));
        };
        const auto read_beats = bus(read_names_);
        const auto write_beats = bus(write_names_);
        const auto active = d(product_.generation == 8 ? "RBBM_US_STATUS_MASKED" : "RBBM_STATUS_MASKED");
        const auto stalls = d("UCHE_STALL_CYCLES_ARBITER");
        // RBBM 活跃周期是共同基准，分别乘以每型号总线系数与每 SP 的容量系数 2。
        // RBBM active cycles are the common base, scaled by the model's bus factor and the capacity factor of two per SP, respectively.
        const auto bus_cycles = scaled(active, product_.bus_scale);
        const auto shader_cycles = scaled(active, 2 * product_.cores);
        const auto shader = d("SP_BUSY_CYCLES");
        const auto shader_busy = (!sp_active_ || (shader && *shader == 0)) ? d("TP_BUSY_CYCLES") : shader;
        auto vertices = d(product_.generation == 8 ? "PC_S_VS_INVOCATIONS" : "PC_VS_INVOCATIONS");
        if (bv_active_) vertices = add(vertices, d("BV_PC_VS_INVOCATIONS"));
        const auto fragments = product_.generation == 6
            ? (quads_ ? scaled(d("HLSQ_QUADS"), 4) : d("HLSQ_PIXELS")) : d("SP_PIXELS");
        constexpr double mb_per_beat = 32.0 / (1024 * 1024);
        const double texture_miss_scale = selectors[product_.generation - 6].texture_miss_scale;
        // 输出顺序与 metrics 一致。以下带宽与忙碌度是基于这些事件的采集器口径。
        // Output follows metrics order. The bandwidth and busy ratios below are the collector's interpretations of these events.
        result.values = {
            // GPU Utilization = gpubusy 忙碌时间 / 总时间 × 100。
            // GPU Utilization = gpubusy busy time / total time × 100.
            percent(lookup(current.raw, "gpubusy_busy"), lookup(current.raw, "gpubusy_total")),
            // GPU Bus Busy = (UCHE 仲裁停顿周期 + 逐通道读写 beats) / 折算总线周期 × 100。
            // GPU Bus Busy = (UCHE arbiter stall cycles + per-channel read/write beats) / scaled bus cycles × 100.
            percent(add(stalls, add(read_beats, write_beats)), bus_cycles, true),
            // Shaders Busy = 着色器忙碌周期 / 折算着色器周期 × 100。SP 未注册或差值为零时用 TP。
            // Shaders Busy = shader busy cycles / scaled shader cycles × 100.
            // Use TP if SP was not registered or its delta is zero.
            percent(shader_busy, shader_cycles, true),
            // Read Total / Write Total：各自将读写 beats 按每 beat 32 字节换算成 MiB/s。
            // 全通道事件注册成功时直接采用，否则用逐通道合计。
            // Read Total and Write Total convert the respective beats to MiB/s at 32 bytes per beat.
            // Use the all-channel event if it registered successfully, otherwise use the per-channel total.
            ratio(read_all_ ? d("GBIF_READ_BEAT_ALL_CHANNELS") : read_beats, dt, mb_per_beat),
            ratio(write_all_ ? d("GBIF_WRITE_BEAT_ALL_CHANNELS") : write_beats, dt, mb_per_beat),
            // Texture L2 Miss = 纹理路径读 beats × 代际系数 / 纹理读请求数 × 100。
            // Stalled on System Memory = UCHE 仲裁停顿周期 / 折算总线周期 × 100。
            // percent(..., true) 将这些估算百分比限制在 0–100。
            // Texture L2 Miss = texture-path read beats × generation scale / texture read requests × 100.
            // Stalled on System Memory = UCHE arbiter stall cycles / scaled bus cycles × 100.
            // percent(..., true) clamps these estimated percentages to 0–100.
            percent(scaled(d("UCHE_VBIF_READ_BEATS_TP"), texture_miss_scale), d("UCHE_READ_REQUESTS_TP"), true),
            percent(stalls, bus_cycles, true),
            // Pre-Clipped Polygons、Vertices Shaded、Fragments Shaded 分别取 TSE 输入图元、
            // PC（可合计 BV_PC）顶点调用、HLSQ/SP 片元计数，再按窗口秒数换算为 K/s。
            // Pre-Clipped Polygons, Vertices Shaded, and Fragments Shaded use TSE input primitives,
            // PC vertex invocations (including BV_PC when enabled), and HLSQ/SP fragment counts, in thousands per window second.
            ratio(d(product_.generation == 8 ? "TSE_BE_INPUT_PRIM" : "TSE_INPUT_PRIM"), dt, 0.001),
            ratio(vertices, dt, 0.001),
            ratio(fragments, dt, 0.001),
        };
        return result;
    }

    Fd fd;
    int error_number = 0;

private:
    using BusNames = std::pair<const char*, const char*>;

    bool add_counter(Group group, unsigned selector, const char* name) {
        CounterGet request{group, selector, 0, 0, 0};
        if (ioctl(fd.get(), counter_get, &request) < 0) {
            const int number = errno;
            activation_denied_ |= number == EACCES || number == EPERM;
            last_error_ = system_error("KGSL PERFCOUNTER_GET", number);
            std::fprintf(stderr, "%s (%u:%u %s)\n", last_error_.c_str(), group, selector, name);
            return false;
        }
        data_.push_back({group, selector, 0});
        names_.push_back(name);
        return true;
    }

    const Product& product_;
    std::vector<CounterData> data_;
    std::vector<const char*> names_;
    std::string last_error_;
    BusNames read_names_{}, write_names_{};
    bool read_all_ = false, write_all_ = false, quads_ = false, bv_active_ = false, sp_active_ = false;
    bool activation_denied_ = false;
};

} // namespace

Session open_kgsl(const std::string& hint, const std::string& renderer) {
    Session session;
    auto& gpu = session.gpu;
    gpu.vendor = "qualcomm";
    gpu.backend = "kgsl";
    gpu.node = node;
    Fd device(open(node, O_RDWR | O_CLOEXEC));
    const int open_error = device ? 0 : errno;
    auto& p = gpu.permissions;
    p = permissions(node);
    p.error = open_error;
    if (device) p.exists = p.readable = p.writable = true;
    p.gpubusy_readable = !read_text(busy_path).empty();
    p.perfcounter_exists = exists(enable_path);
    p.perfcounter_writable = access(enable_path, W_OK) == 0;

    DeviceInfo info{};
    Property property{1, &info, sizeof(info)};
    if (device && ioctl(device.get(), get_property, &property) < 0) {
        std::fprintf(stderr, "%s\n", system_error("KGSL DEVICE_GETPROPERTY", errno).c_str());
        info = {};
    }
    const auto sysfs = read_text(model_path);
    const auto sysfs_identity = from_text(sysfs);
    // 优先信任 DEVICE_GETPROPERTY 的 chip_id 与 gpu_id，其次解析 sysfs gpu_model。
    // 仅在内核未指向旧代且 sysfs 未识别时才尝试主动传入的 hint，最后尝试 SurfaceFlinger GLES。
    // Prefer chip_id and gpu_id from DEVICE_GETPROPERTY, then parse sysfs gpu_model.
    // If the kernel does not identify an older generation and sysfs is inconclusive, try the explicit hint, then SurfaceFlinger GLES.
    const Product* product = by_chip(info.chip_id);
    if (!product) product = by_model(info.gpu_id);
    const unsigned kernel_core = info.chip_id >> 24;
    const bool unsupported_kernel = (kernel_core >= 2 && kernel_core < 6) ||
                                    (info.gpu_id >= 200 && info.gpu_id < 600);
    if (!product && !unsupported_kernel) {
        product = sysfs_identity.product;
        if (!sysfs_identity.identified) {
            product = from_text(hint).product;
            if (!product) product = from_text(renderer.empty() ? renderer_name() : renderer).product;
        }
    }
    if (info.chip_id) gpu.id = hex_id(info.chip_id);
    if (product) {
        gpu.supported = true;
        gpu.cores = product->cores;
        gpu.arch = "A" + std::to_string(product->generation) + "xx";
        const auto* sysfs_product = sysfs_identity.product;
        if (sysfs_product && sysfs_product->model == product->model) gpu.model = sysfs;
        else if (product->name) gpu.model = product->name;
        else gpu.model = "Adreno " + std::to_string(product->model);
        gpu.counters.assign(std::begin(metrics), std::end(metrics));
    } else {
        gpu.model = sysfs.empty() ? hint : sysfs;
    }
    if (!device) {
        session.error = {error_code(open_error, "counter_init_failed"), system_error("open /dev/kgsl-3d0", open_error)};
        return session;
    }
    if (!product) {
        session.error = {"unsupported_gpu", "KGSL GPU identity has no supported Adreno counter layout"};
        return session;
    }
    // 仅在驱动提供并关闭可选的 sysfs 开关时尝试启用。真正的可采集性由事件注册及首读验证。
    // Try the optional sysfs switch only if the driver exposes it disabled. Registration and the first read establish readiness.
    if (p.perfcounter_exists && read_text(enable_path) == "0") {
        Fd enable(open(enable_path, O_WRONLY | O_CLOEXEC));
        if (!enable || write(enable.get(), "1", 1) != 1) {
            const int number = errno;
            p.perfcounter_writable = false;
            std::fprintf(stderr, "%s\n", system_error("enable KGSL perfcounter sysfs", number).c_str());
        } else {
            p.perfcounter_writable = true;
        }
    }

    auto backend = std::make_unique<Kgsl>(*product);
    backend->fd.reset(device.release());
    backend->activate();
    std::string error;
    if (backend->read(session.baseline, error)) session.backend = std::move(backend);
    else session.error = {error_code(backend->error_number, "counter_init_failed"), error};
    return session;
}

} // namespace agc
