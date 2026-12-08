// 查询 kbase 的设备拓扑，建立 vinstr 或 kinstr_prfcnt reader，并把共享缓冲区解码为按事件汇总的窗口读数。
// Queries kbase topology, creates a vinstr or kinstr_prfcnt reader, and decodes shared buffers into per-event window totals.
#include "reader.h"
#include "uapi.h"

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <limits>
#include <poll.h>
#include <sys/mman.h>

namespace agc::mali {
namespace {

constexpr uint32_t monitor_flag = 1u << 1;
constexpr size_t max_mapping = 64u * 1024 * 1024;

Error failure(const char* stage, int number) {
    return {error_code(number, "counter_init_failed"), system_error(stage, number)};
}

uint64_t little_endian(const uint8_t* data, size_t count) {
    uint64_t value = 0;
    for (size_t i = 0; i < count; ++i) value |= uint64_t(data[i]) << (i * 8);
    return value;
}

// GET_GPUPROPS 返回紧凑小端流。32 位键的低两位给出值宽度的 log2，其余位是属性编号。
// GET_GPUPROPS returns a packed little-endian stream. The low two bits of each 32-bit key encode
// the log2 of the value width, and the remaining bits identify the property.
bool parse_properties(const std::vector<uint8_t>& data, Properties& properties) {
    uint64_t shader_present = 0;
    uint64_t groups = 16;
    std::array<uint64_t, 16> masks{};
    for (size_t offset = 0; offset < data.size();) {
        if (data.size() - offset < 4) return false;
        const auto key = static_cast<uint32_t>(little_endian(data.data() + offset, 4));
        offset += 4;
        const size_t size = 1u << (key & 3);
        if (data.size() - offset < size) return false;
        const auto value = little_endian(data.data() + offset, size);
        offset += size;
        const auto code = key >> 2;
        switch (code) {
        case 1: properties.product = static_cast<uint32_t>(value); break;
        case 15: properties.l2_slices = static_cast<uint32_t>(value); break;
        case 25: shader_present = value; break;
        case 29: properties.l2_features = static_cast<uint32_t>(value); break;
        case 55: properties.raw_id = value; break;
        case 62: groups = value; break;
        default:
            if (code >= 64 && code < 80) masks[code - 64] = value;
            break;
        }
    }
    // 合并一致性组掩码获得 shader 核心拓扑，组掩码为空时使用 shader_present。
    // Merge coherency-group masks for the shader topology, using shader_present when the group masks are empty.
    for (size_t i = 0; i < std::min<uint64_t>(groups, masks.size()); ++i) properties.core_mask |= masks[i];
    if (!properties.core_mask) properties.core_mask = shader_present;
    return true;
}

// JM_PRE_R21 从定长 UK 结构读取相同属性，系统调用成功后还需检查 UK 头里的驱动结果。
// JM_PRE_R21 reads the same properties from a fixed UK struct. Even after a successful syscall,
// check the driver status in the UK header.
bool legacy_props(int fd, Properties& properties, Error& error) {
    uapi::LegacyProperties args{};
    args.header = 512 + 14;
    if (ioctl(fd, uapi::props_legacy, &args) < 0) {
        error = failure("Mali legacy GET_GPUPROPS", errno);
        return false;
    }
    if (static_cast<uint32_t>(args.header) != 0) {
        error = {"counter_init_failed", "Mali legacy GET_GPUPROPS returned an error"};
        return false;
    }
    properties.raw_id = args.gpu_id;
    properties.product = args.product_id;
    properties.l2_slices = args.l2_slices;
    properties.l2_features = args.l2_features;
    for (unsigned i = 0; i < std::min(args.core_groups, 16u); ++i) properties.core_mask |= args.group[i].mask;
    if (!properties.core_mask) properties.core_mask = args.shader_present;
    return true;
}

struct Mask {
    uint64_t bits[2]{};
    bool includes(unsigned index) const { return bits[index / 64] & (uint64_t{1} << (index % 64)); }
    void enable(unsigned index) { bits[index / 64] |= uint64_t{1} << (index % 64); }
    bool any() const { return bits[0] || bits[1]; }
};

struct BlockConfig {
    unsigned count = 0;
    Mask mask;
};

using BlockConfigs = std::array<BlockConfig, block_count>;

// 两种 reader 共用块实例汇总规则。仅在启用的事件覆盖完整实例且无重复、无溢出时发布总和。
// Both readers share the aggregation rule. Publish an enabled event only with full instance coverage, no duplicates, and no overflow.
class Totals {
public:
    Totals(const Layout& layout, const BlockConfigs& configs) : layout_(layout), configs_(configs) {}

    template<class Word>
    void add_block(Block block, unsigned index, const uint8_t* values) {
        auto& seen = seen_[block];
        if (seen.includes(index)) {
            duplicate_[block] = true;
            return;
        }
        seen.enable(index);
        ++count_[block];
        for (size_t i = 0; i < event_count; ++i) {
            if (events[i].block != block || layout_.index[i] < 0) continue;
            const auto counter = static_cast<unsigned>(layout_.index[i]);
            if (!configs_[block].mask.includes(counter)) continue;
            Word value;
            std::memcpy(&value, values + counter * sizeof(value), sizeof(value));
            if (std::numeric_limits<uint64_t>::max() - sums_[i] < value) overflow_[i] = true;
            else sums_[i] += value;
        }
    }

    void export_raw(Raw& raw) const {
        for (size_t i = 0; i < event_count; ++i) {
            const auto block = events[i].block;
            if (layout_.index[i] < 0 || !configs_[block].mask.includes(layout_.index[i]) ||
                count_[block] != configs_[block].count || duplicate_[block] || overflow_[i]) continue;
            raw.emplace(events[i].name, sums_[i]);
        }
    }

private:
    const Layout& layout_;
    const BlockConfigs& configs_;
    std::array<uint64_t, event_count> sums_{};
    std::array<bool, event_count> overflow_{};
    std::array<Mask, block_count> seen_{};
    std::array<unsigned, block_count> count_{};
    std::array<bool, block_count> duplicate_{};
};

// setup 返回的采样 fd 与只读共享映射由同一对象持有。析构先解除映射，再由 Fd 关闭采样 fd。
// Owns the sample fd returned by setup and the read-only shared mapping. Destruction unmaps first,
// then Fd closes the sample descriptor.
class MappedReader : public Reader {
public:
    explicit MappedReader(const Layout& layout) : layout_(layout) {}
    ~MappedReader() override {
        if (memory_) munmap(memory_, length_);
    }

    bool map(int fd, size_t length, Error& error) {
        fd_.reset(fd);
        if (length == 0 || length > max_mapping) {
            error = {"counter_init_failed", "Unexpected Mali counter mapping size"};
            return false;
        }
        if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0) {
            error = failure("Mali reader FD_CLOEXEC", errno);
            return false;
        }
        void* ptr = mmap(nullptr, length, PROT_READ, MAP_SHARED, fd, 0);
        if (ptr == MAP_FAILED) {
            error = failure("Mali reader mmap", errno);
            return false;
        }
        memory_ = static_cast<uint8_t*>(ptr);
        length_ = length;
        return true;
    }

    // 先等驱动发布样本。capture 同时检查 stdin 停机，初始化首读则直接轮询 reader 并检查信号。
    // Wait for the driver to publish a sample. capture also watches stdin for shutdown, while the
    // baseline read polls the reader directly and checks for signals.
    bool wait_ready(std::string& error, StopInput* input) const {
        const auto deadline = monotonic_ns() + 1000000000;
        if (input) {
            input->wait(deadline, fd_.get());
            if (input->reason()) return false;
        }
        while (!interrupted()) {
            pollfd reader{fd_.get(), POLLIN, 0};
            const auto now = monotonic_ns();
            const auto ms = input || now >= deadline ? 0 :
                static_cast<int>(std::min<uint64_t>(25, (deadline - now + 999999) / 1000000));
            const int rc = poll(&reader, 1, ms);
            if (rc > 0 && (reader.revents & POLLIN)) return true;
            if (rc > 0 || (rc < 0 && errno != EINTR)) {
                error = rc > 0 ? "Mali reader reported a poll error" : system_error("poll Mali reader", errno);
                return false;
            }
            if (input || now >= deadline) {
                error = "Mali reader did not produce a sample within 1 second";
                return false;
            }
        }
        error = "Mali reader interrupted";
        return false;
    }

protected:
    bool io_error(const char* action, std::string& error) {
        read_errno_ = errno;
        error = system_error(action, read_errno_);
        return false;
    }

    bool contains(uint64_t offset, size_t size) const { return offset <= length_ && size <= length_ - offset; }

    const Layout& layout_;
    BlockConfigs configs_{};
    Fd fd_;
    uint8_t* memory_ = nullptr;
    size_t length_ = 0;
};

class Vinstr final : public MappedReader {
public:
    Vinstr(const Layout& layout, const Properties& props) : MappedReader(layout), properties_(props) {}

    bool setup(int device, Interface interface, Error& error) {
        // 每个 vinstr mask bit 代表四个 32 位计数器。 / Each vinstr mask bit enables four 32-bit counters.
        uint32_t enables[block_count]{};
        for (size_t i = 0; i < event_count; ++i) {
            const int index = layout_.index[i];
            if (index < 0) continue;
            const auto block = events[i].block;
            enables[block] |= 1u << (index / 4);
            configs_[block].mask.enable(index);
        }
        configs_[front].count = configs_[tiler].count = 1;
        configs_[memory].count = properties_.l2_slices;
        configs_[shader].count = __builtin_popcountll(properties_.core_mask);

        // 内存不足时按 8、4、2 槽尝试建立环形缓冲区。旧 UK 通过结构返回 fd，新接口通过 ioctl 返回值给出。
        // On ENOMEM, try rings of eight, four, then two slots. Legacy UK returns the fd in the struct,
        // while the newer interface returns it as the ioctl result.
        int reader = -1;
        uint32_t buffers = 8;
        for (; buffers >= 2; buffers >>= 1) {
            uapi::VinSetup args{buffers, enables[front], enables[shader], enables[tiler], enables[memory]};
            if (interface == Interface::legacy_jm) {
                uapi::LegacyVinSetup legacy{512 + 36, args, -1};
                if (ioctl(device, uapi::vin_setup_legacy, &legacy) >= 0) {
                    if (static_cast<uint32_t>(legacy.header) == 0) reader = legacy.fd;
                    if (reader < 0) errno = EINVAL;
                }
            } else {
                reader = ioctl(device, uapi::vin_setup, &args);
            }
            if (reader >= 0 || errno != ENOMEM) break;
        }
        if (reader < 0) {
            error = failure("Mali VINSTR reader setup", errno);
            return false;
        }
        Fd temp(reader);
        uint32_t version = 0;
        if (ioctl(reader, uapi::vin_version, &version) < 0 ||
            ioctl(reader, uapi::vin_size, &buffer_size_) < 0) {
            error = failure("Mali VINSTR reader properties", errno);
            return false;
        }
        // vinstr 的 shader 块按硬件核心位号寻址，稀疏掩码需要为最高有效位之前的空槽留出空间。
        // vinstr shader blocks are addressed by hardware core bit index. Sparse masks need space for holes below the highest set bit.
        const auto last_core = 64 - __builtin_clzll(properties_.core_mask);
        const size_t blocks = 2 + properties_.l2_slices + last_core;
        if (buffer_size_ < blocks * block_bytes || buffer_size_ > max_mapping / buffers) {
            error = {"counter_init_failed", "Mali VINSTR buffer does not match the GPU block layout"};
            return false;
        }
        if (ioctl(reader, uapi::vin_clear, 0) < 0) {
            error = failure("Mali VINSTR clear", errno);
            return false;
        }
        return map(temp.release(), size_t(buffer_size_) * buffers, error);
    }

    const char* name() const override { return "vinstr"; }

    bool read(Reading& reading, std::string& error, StopInput* input) override {
        read_errno_ = 0;
        // DUMP 请求窗口，等就绪后 GET 借用对应槽。只在持有该槽期间读取映射，并在解析后 PUT 归还。
        // DUMP requests a window. GET borrows its slot once ready. Read the mapping while holding the slot,
        // then return it with PUT after parsing.
        if (ioctl(fd_.get(), uapi::vin_dump, 0) < 0) {
            return io_error("Mali VINSTR dump", error);
        }
        if (!wait_ready(error, input)) return false;
        uapi::VinMetadata info{};
        if (ioctl(fd_.get(), uapi::vin_get, &info) < 0) {
            return io_error("Mali VINSTR get buffer", error);
        }

        const uint64_t offset = uint64_t(info.index) * buffer_size_;
        if (contains(offset, buffer_size_)) {
            const auto* sample = memory_ + offset;
            Totals totals(layout_, configs_);
            totals.add_block<uint32_t>(front, 0, sample);
            totals.add_block<uint32_t>(tiler, 0, sample + block_bytes);
            for (unsigned i = 0; i < properties_.l2_slices; ++i) {
                totals.add_block<uint32_t>(memory, i, sample + (2 + i) * block_bytes);
            }
            // 由 core_mask 将样本的 shader 槽映射到实际启用的核心。跳过空洞，后续核心仍用原位号计算偏移。
            // Use core_mask to map shader slots to present cores. Skip holes but keep the original bit index for later offsets.
            // https://github.com/ARM-software/libGPUCounters/blob/main/backend/device/src/device/hwcnt/sampler/vinstr/sample_layout.hpp
            for (unsigned i = 0; i < 64; ++i) {
                if (!(properties_.core_mask & (uint64_t{1} << i))) continue;
                totals.add_block<uint32_t>(shader, i, sample + (2 + properties_.l2_slices + i) * block_bytes);
            }
            totals.export_raw(reading.raw);
            reading.time = info.time;
        } else {
            error = "Mali VINSTR sample offset exceeds the mapping";
        }
        if (ioctl(fd_.get(), uapi::vin_put, &info) < 0) {
            return io_error("Mali VINSTR put buffer", error);
        }
        return error.empty();
    }

private:
    static constexpr size_t block_bytes = 64 * sizeof(uint32_t);
    const Properties properties_;
    uint32_t buffer_size_ = 0;
};

class Kinstr final : public MappedReader {
public:
    Kinstr(const Layout& layout, const Properties& props) : MappedReader(layout), properties_(props) {}
    // 仅在 START 成功后发出 STOP。派生类先停会话，随后 MappedReader 解除映射并关闭采样 fd。
    // Send STOP only after START succeeds. The derived class stops the session before MappedReader unmaps and closes the sample fd.
    ~Kinstr() override {
        if (active_) {
            uapi::KinControl stop{uapi::kin_stop, {}, 0};
            if (ioctl(fd_.get(), uapi::kin_control, &stop) < 0) {
                std::fprintf(stderr, "%s\n", system_error("stop Mali KINSTR counters", errno).c_str());
            }
        }
    }

    bool setup(int device, Error& error) {
        // 枚举分两步，先向驱动取得条目个数和步长，再分配缓冲区读取条目。
        // Enumerate in two calls: query item count and stride, then allocate the buffer and fetch the entries.
        uapi::KinEnum args{};
        if (ioctl(device, uapi::kin_enum, &args) < 0) {
            error = failure("Mali KINSTR enumerate size", errno);
            return false;
        }
        if (args.stride < sizeof(uapi::KinEnumItem) || args.stride > 4096 || !args.count || args.count > 1024) {
            error = {"counter_init_failed", "Unexpected Mali KINSTR enumeration shape"};
            return false;
        }
        const auto count = args.count;
        const auto stride = args.stride;
        std::vector<uint8_t> items(size_t(count) * stride);
        args.items = reinterpret_cast<uintptr_t>(items.data());
        if (ioctl(device, uapi::kin_enum, &args) < 0) {
            error = failure("Mali KINSTR enumerate counters", errno);
            return false;
        }

        if (!configure(items, stride, count, error)) return false;
        // 使用手动采样模式和逐块启用掩码，采样时机由主循环控制。
        // Use manual sampling with per-block enable masks so the main loop controls sample timing.
        std::vector<uapi::KinRequest> requests;
        uapi::KinRequest manual{};
        manual.type = uapi::req_mode;
        manual.mode.mode = 0;
        requests.push_back(manual);
        for (unsigned block = 0; block < block_count; ++block) {
            const auto& config = configs_[block];
            if (!config.mask.any()) continue;
            uapi::KinRequest enable{};
            enable.type = uapi::req_enable;
            enable.enable.block = static_cast<uint8_t>(block);
            enable.enable.mask[0] = config.mask.bits[0];
            enable.enable.mask[1] = config.mask.bits[1];
            requests.push_back(enable);
        }
        if (requests.size() == 1) {
            error = {"counter_init_failed", "No matching Arm KINSTR counters on this device"};
            return false;
        }
        requests.emplace_back();
        uapi::KinSetup setup{};
        setup.in = {static_cast<uint32_t>(requests.size()), sizeof(uapi::KinRequest),
                    reinterpret_cast<uintptr_t>(requests.data())};
        const int reader = ioctl(device, uapi::kin_setup, &setup);
        if (reader < 0) {
            error = failure("Mali KINSTR reader setup", errno);
            return false;
        }
        // 用采样 fd 建立共享映射，映射长度和元数据步长由 setup 返回。校验完再 START。
        // Map the shared region through the sample fd. setup returns the mapping size and metadata stride.
        // Validate them before START.
        if (!map(reader, setup.out.map_size, error)) return false;
        stride_ = setup.out.metadata_stride;
        if (stride_ < sizeof(uapi::KinHeader) + sizeof(uapi::KinSample) || stride_ > length_) {
            error = {"counter_init_failed", "Unexpected Mali KINSTR metadata item size"};
            return false;
        }
        uapi::KinControl start{uapi::kin_start, {}, 0};
        if (ioctl(fd_.get(), uapi::kin_control, &start) < 0) {
            error = failure("start Mali KINSTR counters", errno);
            return false;
        }
        active_ = true;
        return true;
    }

    const char* name() const override { return "kinstr_prfcnt"; }

    bool read(Reading& reading, std::string& error, StopInput* input) override {
        read_errno_ = 0;
        // 每次手动请求带递增的 user_data 用于匹配返回样本。优先异步请求以便在 poll 等待时响应停机。
        // Tag each manual request with increasing user_data to match its sample. Prefer async requests so shutdown can interrupt the poll wait.
        uapi::KinControl dump{uapi::kin_sample_async, {}, ++request_id_};
        if (ioctl(fd_.get(), uapi::kin_control, &dump) < 0) {
            // 驱动不接受 SAMPLE_ASYNC 时尝试 SAMPLE_SYNC，后续仍通过 GET/PUT 消费共享区样本。
            // Try SAMPLE_SYNC when the driver rejects SAMPLE_ASYNC, then consume the shared sample via GET/PUT as usual.
            if (errno == EINVAL || errno == ENOTTY || errno == EOPNOTSUPP) {
                dump.command = uapi::kin_sample_sync;
                if (ioctl(fd_.get(), uapi::kin_control, &dump) < 0) {
                    return io_error("Mali KINSTR request sample", error);
                }
            } else {
                return io_error("Mali KINSTR request sample", error);
            }
        }
        if (!wait_ready(error, input)) return false;
        uapi::KinAccess access{};
        if (ioctl(fd_.get(), uapi::kin_get, &access) < 0) {
            return io_error("Mali KINSTR get sample", error);
        }
        const bool parsed = parse(access, reading);
        // 所有已取得的 sample 都必须归还，即使 metadata 无效。 / Return every acquired sample, including malformed metadata.
        if (ioctl(fd_.get(), uapi::kin_put, &access) < 0) {
            return io_error("Mali KINSTR put sample", error);
        }
        if (!parsed) error = "Mali KINSTR returned invalid or incomplete sample metadata";
        return parsed;
    }

private:
    bool configure(const std::vector<uint8_t>& items, unsigned stride, unsigned count, Error& error) {
        // 对照产品布局和设备拓扑检查默认 set，只启用采集器认识且驱动允许的槽位。
        // Check the default set against the product layout and device topology. Enable only known slots advertised by the driver.
        constexpr unsigned index_limit = 128;
        const unsigned expected[] = {1, 1, properties_.l2_slices,
                                    static_cast<unsigned>(__builtin_popcountll(properties_.core_mask))};
        for (unsigned i = 0; i < count; ++i) {
            uapi::KinEnumItem item{};
            std::memcpy(&item, items.data() + size_t(i) * stride, sizeof(item));
            if (item.type == uapi::enum_request && item.request.type < 2 && !(item.request.versions & 1)) {
                error = {"counter_init_failed", "Mali KINSTR request protocol version 0 unavailable"};
                return false;
            }
            if (item.type != uapi::enum_block || item.version != 0) continue;
            const auto& block = item.block;
            if (!block.instances || block.block >= block_count || block.set != 0) continue;
            if (block.values != layout_.width || block.values > index_limit ||
                block.instances != expected[block.block] || configs_[block.block].count) {
                error = {"counter_init_failed", "Mali KINSTR block topology does not match Arm layout"};
                return false;
            }
            auto& config = configs_[block.block];
            config.count = block.instances;
            const Mask available{{block.mask[0], block.mask[1]}};
            for (size_t e = 0; e < event_count; ++e) {
                const int index = layout_.index[e];
                if (events[e].block == block.block && index >= 0 && available.includes(index)) {
                    config.mask.enable(index);
                }
            }
        }
        return true;
    }

    bool parse(const uapi::KinAccess& access, Reading& reading) const {
        // 从 GET 返回的映射偏移按 stride 读取元数据，核对序号、请求标识、窗口时间与状态。
        // 样本条目提供窗口时间，块条目给出各实例的 64 位计数器位置，完成标记确认列表读全。
        // Read metadata by stride from the GET offset and check sequence, request tag, window times, and state.
        // The sample entry carries window times, block entries locate per-instance 64-bit values,
        // and the end marker confirms the list is complete.
        Totals totals(layout_, configs_);
        bool have_sample = false, end = false;
        constexpr unsigned max_items = 512;
        for (unsigned i = 0; i < max_items; ++i) {
            if (!contains(access.offset, stride_) ||
                uint64_t(i) * stride_ > length_ - access.offset - stride_) break;
            const auto* item = memory_ + access.offset + size_t(i) * stride_;
            uapi::KinHeader head{};
            std::memcpy(&head, item, sizeof(head));
            if (head.type == 0) {
                end = true;
                break;
            }
            if (head.version != 0) continue;
            if (head.type == uapi::meta_sample) {
                uapi::KinSample sample{};
                std::memcpy(&sample, item + sizeof(head), sizeof(sample));
                if (have_sample || sample.sequence != access.sequence || sample.user_data != request_id_ ||
                    (sample.flags & uapi::bad_sample) || !sample.stop || sample.stop < sample.start) return false;
                reading.time = sample.stop;
                reading.duration = sample.stop - sample.start;
                have_sample = true;
            } else if (head.type == uapi::meta_block) {
                uapi::KinBlock block{};
                std::memcpy(&block, item + sizeof(head), sizeof(block));
                if (block.block >= block_count || block.set != 0 || !configs_[block.block].count ||
                    (block.state & uapi::incomplete_block)) continue;
                if (block.index >= 128 ||
                    !contains(block.values_offset, layout_.width * sizeof(uint64_t))) return false;
                totals.add_block<uint64_t>(static_cast<Block>(block.block), block.index,
                                           memory_ + block.values_offset);
            }
        }
        if (!end || !have_sample) return false;
        totals.export_raw(reading.raw);
        return true;
    }

    const Properties properties_;
    uint32_t stride_ = 0;
    uint64_t request_id_ = 0;
    bool active_ = false;
};

} // namespace

// 先尝试旧 JM UK ABI，再尝试新 JM 和 CSF。后两者共用打包属性，在分配缓冲区前先询问长度。
// Try the legacy JM UK ABI first, then newer JM and CSF. The latter two share packed properties
// and report the required buffer size before allocation.
bool query_properties(int fd, Interface& interface, Properties& properties, Error& error) {
    uapi::LegacyVersion legacy{};
    uapi::Version version{};
    if (ioctl(fd, uapi::version_legacy, &legacy) == 0 && legacy.version.major) {
        interface = Interface::legacy_jm;
        uapi::LegacyFlags flags{512 + 18, monitor_flag, 0};
        if (ioctl(fd, uapi::flags_legacy, &flags) < 0 && errno != EPERM && errno != EINVAL && errno != EFAULT) {
            error = failure("Mali legacy SET_FLAGS", errno);
            return false;
        }
        return legacy_props(fd, properties, error);
    }
    if (ioctl(fd, uapi::version_jm, &version) == 0 && version.major) {
        interface = Interface::jm;
    } else {
        const int jm_error = errno;
        version = {};
        if (ioctl(fd, uapi::version_csf, &version) < 0 || !version.major) {
            const int csf_error = errno;
            const auto denied = [](int number) { return number == EPERM || number == EACCES; };
            error = failure("Mali kbase VERSION_CHECK", denied(jm_error) ? jm_error :
                            denied(csf_error) ? csf_error : EPROTONOSUPPORT);
            return false;
        }
        interface = Interface::csf;
    }

    uint32_t flags = monitor_flag;
    if (ioctl(fd, uapi::flags, &flags) < 0 && errno != EPERM && errno != EINVAL) {
        error = failure("Mali SET_FLAGS", errno);
        return false;
    }
    uapi::Properties args{};
    const int size = ioctl(fd, uapi::props, &args);
    if (size < 0) {
        error = failure("Mali GET_GPUPROPS size", errno);
        return false;
    }
    if (size == 0 || size > 65536) {
        error = {"counter_init_failed", "Unexpected Mali kbase property buffer size"};
        return false;
    }
    std::vector<uint8_t> data(static_cast<size_t>(size));
    args.address = reinterpret_cast<uintptr_t>(data.data());
    args.size = static_cast<uint32_t>(data.size());
    const int read_size = ioctl(fd, uapi::props, &args);
    if (read_size < 0) {
        error = failure("Mali GET_GPUPROPS", errno);
        return false;
    }
    if (read_size > size || !parse_properties(data, properties)) {
        error = {"counter_init_failed", "Malformed Mali kbase property buffer"};
        return false;
    }
    return true;
}

std::unique_ptr<Reader> make_kinstr(int fd, const Product& product, const Properties& properties, Error& error) {
    auto reader = std::make_unique<Kinstr>(product.layout, properties);
    if (!reader->setup(fd, error)) return {};
    return reader;
}

std::unique_ptr<Reader> make_vinstr(int fd, Interface interface, const Product& product,
                                   const Properties& properties, Error& error) {
    auto reader = std::make_unique<Vinstr>(product.layout, properties);
    if (!reader->setup(fd, interface, error)) return {};
    return reader;
}

} // namespace agc::mali
