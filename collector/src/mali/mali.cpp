// Mali 后端结合 kbase 设备属性选择产品布局和 reader，再把窗口事件换算为协议指标。
// The Mali backend uses kbase device properties to select a product layout and reader,
// then converts window events to protocol metrics.
#include "reader.h"

#include <cerrno>
#include <cctype>
#include <cstdio>
#include <fcntl.h>
#include <inttypes.h>
#include <string_view>

namespace agc {
namespace {

using namespace mali;

constexpr char node[] = "/dev/mali0";
constexpr Counter metrics[] = {
    {"Non-Fragment", "%", "Non-fragment queue active cycles relative to GPU active cycles", true},
    {"Fragment", "%", "Fragment queue active cycles relative to GPU active cycles", true},
    {"Overdraw", "fragments/pixel", "Fragment threads divided by estimated GPU pixels", true},
    {"Pixels Throughput", "cycles/pixel", "GPU active cycles per estimated pixel", false},
    {"Bus Read", "MB/s", "External L2 read bandwidth in MiB per second", true},
    {"Bus Write", "MB/s", "External L2 write bandwidth in MiB per second", true},
    {"L2 Load/Store", "MB/s", "Mean read bandwidth from L2 to shader load/store units", false},
    {"L2 Texture", "MB/s", "Mean read bandwidth from L2 to shader texture units", false},
    {"Input Primitives", "count/s", "Visible and culled primitives per second", false},
    {"Visible Primitives", "count/s", "Visible tiler primitives per second", false},
    {"Culled Primitives", "count/s", "Tiler primitives culled per second", false},
    {"Shader Cycles", "cycles/s", "Mean shader core active cycles per second", true},
    {"Shader Fragment Cycles", "cycles/s", "Mean fragment active cycles per second", false},
    {"Shader Arithmetic Cycles", "cycles/s", "Mean arithmetic instructions per shader core per second", false},
    {"Shader Load/Store Cycles", "cycles/s", "Mean memory operations per shader core per second", false},
    {"Shader Texture Cycles", "cycles/s", "Mean texture operations per shader core per second", false},
};

uint32_t product_key(uint64_t id) {
    if (!id) return 0;
    // GPU_ID 低字的兼容半字节为 0xF 且高字非空时，取扩展的 architecture/product major 字节。
    // 普通编码从高半字提取两段型号字段，二者都归一化为 layouts.h 使用的产品键。
    // When the low-word compatibility nibble is 0xF and the high word is present, take the extended
    // architecture and product major bytes. The regular encoding extracts both fields from the upper
    // half of the low word. Both forms produce a product key for layouts.h.
    // https://github.com/ARM-software/libGPUCounters/blob/main/backend/device/src/device/product_id.cpp
    if (((id >> 28) & 0xf) == 0xf && (id >> 32)) {
        return static_cast<uint32_t>(((id >> 56) & 0xff) << 12 | ((id >> 32) & 0xff));
    }
    return static_cast<uint32_t>((id >> 16) & 0xf00f);
}

const Product* find_product(uint32_t id) {
    for (const auto& product : products) if (product.id == id) return &product;
    return nullptr;
}

std::string normalize(std::string_view name) {
    std::string normalized;
    for (unsigned char c : name) {
        if (std::isalnum(c)) normalized += static_cast<char>(std::tolower(c));
    }
    return normalized;
}

const Product* hinted_product(std::string_view name) {
    const auto text = normalize(name);
    for (const auto& gpu : products) {
        auto model = normalize(gpu.name);
        const auto found = text.find(model);
        if (found == std::string::npos) continue;
        const auto end = found + model.size();
        // 防止 G72 命中 G720，G76 命中 G760 等。 / Keep G72 from matching G720 and similar prefixes.
        if (end == text.size() || !std::isdigit(static_cast<unsigned char>(text[end]))) return &gpu;
    }
    if (text.find("malig720") != std::string::npos) return find_product(0xc000);
    if (text.find("malig715") != std::string::npos) return find_product(0xb002);
    if (text.find("malig925") != std::string::npos) return find_product(0xd000);
    return nullptr;
}

const char* interface_name(Interface interface) {
    switch (interface) {
    case Interface::legacy_jm: return "JM_PRE_R21";
    case Interface::jm: return "JM_POST_R21";
    case Interface::csf: return "CSF";
    }
    return "";
}

class Mali final : public Backend {
public:
    Mali(const Product& product, const Properties& properties, Interface interface)
        : product_(product), csf_(interface == Interface::csf),
          cores_(__builtin_popcountll(properties.core_mask)) {
        // L2_FEATURES 高字节是外部总线位宽的 log2，换算到每 beat 的字节数，供外部带宽使用。
        // The high byte of L2_FEATURES is the log2 of the external bus width in bits. Convert to bytes per beat for external bandwidth.
        const auto log_width = properties.l2_features >> 24;
        if (log_width >= 3 && log_width < 32) ext_bus_bytes_ = double(1u << log_width) / 8;
    }

    bool read(Reading& reading, std::string& error, StopInput* input = nullptr) override {
        if (!reader->read(reading, error, input)) return false;
        if (!reading.time) {
            error = "Mali reader returned an invalid timestamp";
            return false;
        }
        return true;
    }

    Evaluation evaluate(const Reading& current, const Reading&, double dt) const override {
        // Mali 驱动提交的是 dump 窗口的增量，并按实例求和。 / The Mali reader returns per-window counts summed across instances.
        const auto d = [&](Event event) { return lookup(current.raw, events[event].name); };
        // 队列活跃占比参考 Arm 按产品定义的原始事件与派生公式。G715 用 GPU_ITER_ACTIVE 避开勘误。
        // Queue activity ratios draw on Arm's per-product events and expressions. G715 uses GPU_ITER_ACTIVE for the erratum.
        // https://arm-software.github.io/libGPUCounters/
        const auto active = d(product_.active_erratum ? GPU_ITER_ACTIVE : GPU_ACTIVE);
        // 非片元在 JM 取 JS1，在 CSF 取 tiler iterator。片元在 JM 取 JS0，
        // 在 CSF 则从排队周期扣除就绪但受阻的周期，并将差值下限设为 0。
        // Non-fragment uses JS1 on JM and the tiler iterator on CSF. Fragment uses JS0 on JM.
        // On CSF, subtract ready-but-blocked cycles from queued cycles and floor the result at zero.
        const auto nonfrag = d(csf_ ? ITER_TILER_ACTIVE : JS1_ACTIVE);
        auto frag = d(csf_ ? ITER_FRAG_ACTIVE : JS0_ACTIVE);
        if (csf_) {
            const auto blocked = d(ITER_FRAG_READY_BLOCKED);
            frag = frag && blocked ? Number(std::max(0.0, *frag - *blocked)) : Number{};
        }
        // 按 Arm 像素估算公式，每个已完成的片元任务按完整方形区域计像素，覆盖不满时可能高估。
        // 缺少直接片元线程事件的布局用 FRAG_WARPS × warp_width 估算线程数。
        // Arm's pixel estimate counts a full square region per completed fragment task and may overestimate partial regions.
        // Layouts without a direct fragment-thread event estimate threads as FRAG_WARPS × warp_width.
        const auto tasks = d(csf_ ? ITER_FRAG_TASK_COMPLETED : JS0_TASKS);
        const auto pixels = scaled(tasks, product_.task_size * product_.task_size);
        const auto frag_threads = product_.layout.index[FRAG_SHADER_THREADS] >= 0 ? d(FRAG_SHADER_THREADS) :
                                  scaled(d(FRAG_WARPS), product_.warp_width);
        // Tiler 的剔除与裁剪分类随代际变化。汇总本次可用分类，并与可见数一起估算输入图元。
        // Tiler culling and clipping categories vary by generation. Sum the available categories,
        // then combine with the visible count to estimate input primitives.
        const auto visible = d(PRIM_VISIBLE);
        Number culled;
        for (Event event : {PRIM_CULLED, PRIM_CLIPPED, PRIM_SAT_CULLED, PRIM_FACE_CULLED,
                            PRIM_FRUSTUM_CULLED, PRIM_SAMPLE_CULLED, PRIM_SCISSOR_CULLED}) {
            const auto value = d(event);
            if (value) culled = culled ? add(culled, value) : value;
        }
        constexpr double mib = 1024 * 1024;
        const auto ext = [&](Event event) {
            return ext_bus_bytes_ ? ratio(d(event), dt, *ext_bus_bytes_ / mib) : Number{};
        };
        const auto mean_rate = [&](Number sum, double factor = 1) { return ratio(sum, dt * cores_, factor); };
        // 按代际选算术计数。Bifrost 使用 EXEC_INSTR_COUNT，其余合计 FMA、CVT 与 SFU 指令。
        // LS 汇总 full/short 的读写及原子操作。纹理优先取布局中的过滤操作，缺对应事件的布局用坐标发射。
        // Select arithmetic events by generation. Use EXEC_INSTR_COUNT on Bifrost and sum FMA, CVT,
        // and SFU instructions elsewhere. LS sums full/short reads, writes, and atomics. Texture uses
        // filter operations where the layout defines them, or coordinate issues where it does not.
        const auto arithmetic = product_.bifrost ? d(EXEC_INSTR_COUNT) :
            add(add(d(EXEC_INSTR_FMA), d(EXEC_INSTR_CVT)), d(EXEC_INSTR_SFU));
        const auto ls = add(add(d(LS_MEM_READ_FULL), d(LS_MEM_READ_SHORT)),
            add(add(d(LS_MEM_WRITE_FULL), d(LS_MEM_WRITE_SHORT)), d(LS_MEM_ATOMIC)));
        const auto texture = product_.layout.index[TEX_FILT_NUM_OPERATIONS] >= 0
            ? d(TEX_FILT_NUM_OPERATIONS) : d(TEX_COORD_ISSUE);
        return {{
            // Non-Fragment / Fragment：分别用队列周期 / GPU 活跃周期 × 100。
            // Non-Fragment / Fragment: respective queue cycles / GPU active cycles × 100.
            percent(nonfrag, active),
            percent(frag, active),
            // Overdraw = 片元线程数 / 估算像素数。Pixels Throughput = GPU 活跃周期 / 估算像素数。
            // Overdraw = fragment threads / estimated pixels. Pixels Throughput = GPU active cycles / estimated pixels.
            ratio(frag_threads, pixels),
            ratio(active, pixels),
            // Bus Read / Bus Write：将 L2 各实例合计的外部 beats 按设备总线宽度换算为 MiB/s。
            // Bus Read / Bus Write: convert external beats summed across L2 slices to MiB/s using the device's bus width.
            ext(L2_EXT_READ_BEATS),
            ext(L2_EXT_WRITE_BEATS),
            // L2 Load/Store / L2 Texture：按 Arm 的每个内部 beat 16 字节换算，再除以窗口秒数及核心数。
            // L2 Load/Store / L2 Texture: use Arm's 16 bytes per internal beat, then divide by window seconds and shader core count.
            mean_rate(d(BEATS_RD_LSC), 16 / mib),
            mean_rate(d(BEATS_RD_TEX), 16 / mib),
            // Input、Visible、Culled Primitives 分别输出输入、可见和剔除图元的每秒速率。
            // Input, Visible, and Culled Primitives report the respective primitive counts per second.
            ratio(add(visible, culled), dt),
            ratio(visible, dt),
            ratio(culled, dt),
            // 五项 Shader 指标均按窗口秒数和核心数归一化。前两项取核心或片元活跃周期，随后三项取
            // 算术指令、加载/存储操作、纹理过滤或坐标发射。字段沿用 Cycles，后三项按事件数计算。
            // All five Shader metrics normalize by window seconds and core count. The first two use core
            // and fragment active cycles. The last three use arithmetic instructions, load/store operations,
            // and texture filter operations or coordinate issues. Those three use event counts under the existing Cycles names.
            mean_rate(d(EXEC_CORE_ACTIVE)),
            mean_rate(d(FRAG_ACTIVE)),
            mean_rate(arithmetic),
            mean_rate(ls),
            mean_rate(texture),
        }, false};
    }

    // C++ 按成员声明的逆序析构。将 reader 放在 device 后，使停机、解除映射和采样 fd 关闭先完成。
    // C++ destroys members in reverse declaration order. Placing reader after device lets it stop, unmap,
    // and close the sample fd before the device fd closes.
    Fd device;
    std::unique_ptr<Reader> reader;

private:
    const Product& product_;
    bool csf_;
    unsigned cores_;
    Number ext_bus_bytes_;
};

void set_product(Gpu& gpu, const Product* product) {
    if (!product) return;
    gpu.supported = true;
    gpu.model = product->name;
    gpu.arch = product->architecture;
    gpu.counters.assign(std::begin(metrics), std::end(metrics));
}

} // namespace

Session open_mali(const std::string& hint, const std::string& renderer) {
    Session session;
    auto& gpu = session.gpu;
    gpu.vendor = "mali";
    gpu.node = node;
    Fd fd(open(node, O_RDWR | O_CLOEXEC));
    const int open_error = fd ? 0 : errno;
    gpu.permissions = permissions(node);
    gpu.permissions.error = open_error;

    if (!fd) {
        set_product(gpu, hinted_product(hint.empty() ? renderer : hint));
        session.error = {error_code(open_error, "counter_init_failed"), system_error("open /dev/mali0", open_error)};
        return session;
    }
    gpu.permissions.exists = gpu.permissions.readable = gpu.permissions.writable = true;
    Interface interface{};
    Properties properties{};
    if (!query_properties(fd.get(), interface, properties, session.error)) {
        set_product(gpu, hinted_product(hint.empty() ? renderer : hint));
        return session;
    }
    if (properties.raw_id) {
        char id[19];
        std::snprintf(id, sizeof(id), "0x%08" PRIx64, properties.raw_id);
        gpu.id = id;
    }
    const uint32_t key = product_key(properties.raw_id);
    const auto* product = find_product(key ? key : properties.product);
    if (!product && !key && !properties.product) product = hinted_product(hint.empty() ? renderer : hint);
    if (!product) {
        session.error = {"unsupported_gpu", "Mali product ID has no supported Arm hardware layout"};
        return session;
    }
    set_product(gpu, product);
    if (properties.core_mask) gpu.cores = __builtin_popcountll(properties.core_mask);
    if (!properties.core_mask || properties.l2_slices == 0 || properties.l2_slices > 64) {
        session.error = {"counter_init_failed", "Invalid Mali shader core mask or L2 slice count"};
        return session;
    }

    auto backend = std::make_unique<Mali>(*product, properties, interface);
    Error last_error;
    // reader 创建成功后还要取得含有效事件的首窗，才能发布会话。失败会清理该 reader 再考虑回退。
    // Publish the session only after a new reader returns a first window containing usable events.
    // On failure, destroy the reader before considering a fallback.
    const auto attempt = [&](auto make_reader) {
        Error error;
        backend->reader = make_reader(error);
        if (backend->reader) {
            std::string message;
            Reading reading;
            if (backend->read(reading, message) && !reading.raw.empty()) {
                gpu.backend = backend->reader->name();
                session.baseline = std::move(reading);
                return true;
            }
            error = {error_code(backend->reader->read_errno(), "counter_init_failed"),
                     message.empty() ? "Mali reader returned no available counters" : message};
            backend->reader.reset();
        }
        if (last_error.code != "permission_denied" || error.code == "permission_denied") last_error = error;
        std::fprintf(stderr, "%s: %s\n", interface_name(interface), error.message.c_str());
        return false;
    };
    // 新 JM 和 CSF 优先尝试 kinstr_prfcnt。vinstr 只支持这里的 64 槽布局，
    // 在未收到停机信号时可用于回退，也可作为旧 JM 的唯一入口。
    // Prefer kinstr_prfcnt on newer JM and CSF. vinstr is limited to the 64-slot layouts here.
    // It is the fallback while no stop signal is pending and the only path used for legacy JM.
    bool ready = false;
    if (interface != Interface::legacy_jm) {
        gpu.backend = "kinstr_prfcnt";
        ready = attempt([&](Error& error) { return make_kinstr(fd.get(), *product, properties, error); });
    }
    if (!ready && product->layout.width == 64 && !interrupted()) {
        gpu.backend = "vinstr";
        ready = attempt([&](Error& error) { return make_vinstr(fd.get(), interface, *product, properties, error); });
    }
    if (!ready) {
        session.error = last_error.code.empty() ?
            Error{"counter_init_failed", "Mali GPU requires a KINSTR reader"} : last_error;
        return session;
    }
    backend->device.reset(fd.release());
    session.backend = std::move(backend);
    return session;
}

} // namespace agc
