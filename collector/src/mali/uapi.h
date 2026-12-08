// 声明 reader.cpp 与 Arm kbase 驱动交换的 UAPI 布局和 ioctl 编码。
// Declares the UAPI layouts and ioctl codes exchanged between reader.cpp and the Arm kbase driver.
#pragma once

#include <cstddef>
#include <cstdint>
#include <sys/ioctl.h>

namespace agc::mali::uapi {

// Arm libGPUCounters 内核 ABI，Copyright (c) 2022-2026 Arm Limited, MIT。
// Kernel ABI from Arm libGPUCounters, Copyright (c) 2022-2026 Arm Limited, MIT.
// https://github.com/ARM-software/libGPUCounters/blob/main/LICENSE.md

// JM_PRE_R21 通过旧 UK 请求头传递命令与结果。JM_POST_R21 与 CSF 各有 VERSION_CHECK，
// 之后共用这里的 SET_FLAGS 和 GET_GPUPROPS 布局。
// JM_PRE_R21 carries commands and results through the legacy UK header. JM_POST_R21 and CSF have
// distinct VERSION_CHECK requests, then share the SET_FLAGS and GET_GPUPROPS layouts used here.
// https://github.com/ARM-software/libGPUCounters/tree/main/backend/device/src/device/ioctl
struct Version { uint16_t major, minor; };
struct LegacyVersion { uint64_t header; Version version; };
struct LegacyFlags { uint64_t header; uint32_t flags, pad; };
struct Properties { uint64_t address; uint32_t size, flags; };

// 保留旧 UK 属性布局中影响 ioctl 大小的保留字段。 / Preserve reserved UK property fields that affect ioctl size.
struct LegacyProperties {
    uint64_t header;
    uint32_t product_id;
    uint8_t core_tail[44];
    uint8_t l2_line, l2_size, l2_slices, l2_padding[5];
    uint8_t unused_tiler_thread[40];
    uint64_t shader_present, tiler_present, l2_present, raw_reserved;
    uint32_t l2_features;
    uint32_t other_registers[25];
    uint32_t gpu_id;
    uint32_t thread_and_coherency[5];
    uint32_t groups, core_groups, coherency, pad;
    struct Group { uint64_t mask; uint16_t cores, padding[3]; } group[16];
};
static_assert(sizeof(LegacyProperties) == 536 && offsetof(LegacyProperties, l2_features) == 136 &&
              offsetof(LegacyProperties, gpu_id) == 240 && offsetof(LegacyProperties, group) == 280);

// vinstr 的 setup 指定环形缓冲区容量与硬件块掩码。GET/PUT 用 VinMetadata 标识同一个槽。
// vinstr setup specifies ring capacity and hardware block masks. GET/PUT use VinMetadata to identify the same slot.
struct VinSetup { uint32_t buffers, fe, shader, tiler, memory; };
struct LegacyVinSetup { uint64_t header; VinSetup input; int32_t fd; };
struct VinMetadata { uint64_t time; uint32_t event, index; };

// kinstr_prfcnt 先枚举块和请求版本，再以请求数组建立 reader。KinSetup 的输出描述 mmap 布局。
// kinstr_prfcnt enumerates blocks and request versions before creating a reader from a request array.
// KinSetup returns the layout of the mmap region.
struct KinEnum { uint32_t stride, count; uint64_t items; };
struct KinEnumBlock {
    uint8_t block, set, pad[2];
    uint16_t instances, values;
    uint64_t mask[2];
};
struct KinEnumItem {
    uint16_t type, version;
    uint32_t pad;
    union {
        KinEnumBlock block;
        struct { uint16_t type, pad; uint32_t versions; } request;
    };
};

struct KinRequest {
    uint16_t type, version;
    uint32_t pad;
    union {
        struct { uint8_t block, set, pad[6]; uint64_t mask[2]; } enable;
        struct { uint8_t mode, pad[7]; uint64_t period; } mode;
    };
};
union KinSetup {
    struct { uint32_t count, stride; uint64_t items; } in;
    struct { uint32_t metadata_stride, map_size; } out;
};
struct KinControl { uint16_t command, pad[3]; uint64_t user_data; };
// GET/PUT 使用序号和映射内偏移交换样本所有权。元数据按驱动报告的 stride 遍历。
// GET/PUT use a sequence number and mapping-relative offset to transfer sample ownership.
// Metadata is walked using the stride reported by the driver.
struct KinAccess { uint64_t sequence, offset; };
struct KinHeader { uint16_t type, version; uint32_t pad; };
struct KinSample {
    uint64_t start, stop, sequence, user_data;
    uint32_t flags, pad;
};
struct KinBlock {
    uint8_t block, index, set, pad;
    uint32_t state, values_offset, pad2;
};

// 内核地址槽使用固定宽度的 64 位字段。检查结构大小与旧属性关键偏移，防止 32/64 位 ABI
// 的对齐差异改变 ioctl 请求编号或让 reader 误读映射中的数据。
// Kernel address slots use fixed-width 64-bit fields. Size checks and legacy property offset checks
// catch 32-/64-bit alignment changes that would alter ioctl codes or lead the reader to misread mapped data.
static_assert(sizeof(LegacyVersion) == 16 && sizeof(LegacyVinSetup) == 32);
static_assert(sizeof(Properties) == 16 && sizeof(VinMetadata) == 16 && sizeof(VinSetup) == 20);
static_assert(sizeof(KinEnum) == 16 && sizeof(KinEnumItem) == 32 && sizeof(KinRequest) == 32);
static_assert(sizeof(KinSetup) == 16 && sizeof(KinControl) == 16 && sizeof(KinAccess) == 16);
static_assert(sizeof(KinHeader) == 8 && sizeof(KinSample) == 40 && sizeof(KinBlock) == 16);

constexpr auto version_legacy = _IOWR(0x80, 0, LegacyVersion);
constexpr auto version_jm = _IOWR(0x80, 0, Version);
constexpr auto version_csf = _IOWR(0x80, 0x34, Version);
constexpr auto flags_legacy = _IOWR(0x80, 0x212, LegacyFlags);
constexpr auto flags = _IOW(0x80, 1, uint32_t);
constexpr auto props_legacy = _IOWR(0x80, 0x20e, LegacyProperties);
constexpr auto props = _IOW(0x80, 3, Properties);
constexpr auto vin_setup_legacy = _IOWR(0x80, 0x224, LegacyVinSetup);
constexpr auto vin_setup = _IOW(0x80, 8, VinSetup);
constexpr auto kin_enum = _IOWR(0x80, 0x38, KinEnum);
constexpr auto kin_setup = _IOWR(0x80, 0x39, KinSetup);
// 以下 ioctl 作用于 setup 返回的采样 fd，上面的 setup 和属性查询使用设备 fd。
// The ioctls below operate on the sample fd returned by setup. Setup and property queries use the device fd.
constexpr auto vin_size = _IOR(0xbe, 1, uint32_t);
constexpr auto vin_dump = _IOW(0xbe, 0x10, uint32_t);
constexpr auto vin_clear = _IOW(0xbe, 0x11, uint32_t);
constexpr auto vin_get = _IOR(0xbe, 0x20, VinMetadata);
constexpr auto vin_put = _IOW(0xbe, 0x21, VinMetadata);
constexpr auto vin_version = _IOW(0xbe, 0xff, uint32_t);
constexpr auto kin_control = _IOW(0xbf, 0, KinControl);
constexpr auto kin_get = _IOR(0xbf, 1, KinAccess);
constexpr auto kin_put = _IOW(0xbf, 0x10, KinAccess);

constexpr uint16_t enum_block = 0, enum_request = 1;
constexpr uint16_t req_mode = 0x1000, req_enable = 0x1001;
constexpr uint16_t meta_sample = 0x2000, meta_block = 0x2002;
constexpr uint16_t kin_start = 1, kin_stop = 2, kin_sample_sync = 3, kin_sample_async = 4;
constexpr uint32_t bad_sample = (1u << 30) | 1u;
constexpr uint32_t incomplete_block = (1u << 3) | (1u << 5);

} // namespace agc::mali::uapi
