// 将 Mali 产品 ID 映射到硬件块布局与换算参数。reader 用布局取原始事件，Mali 后端用型号参数计算指标。
// Maps Mali product IDs to hardware block layouts and scaling parameters. The reader decodes events
// from the layout, and the Mali backend uses the product parameters to derive metrics.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <initializer_list>
#include <utility>

namespace agc::mali {

// 索引来自 Arm Mali-ProductInfo.xml 与 hardwarelayout XML。 / Indexes come from Arm Mali-ProductInfo.xml and hardwarelayout XML.
enum Block : uint8_t { front, tiler, memory, shader, block_count };
enum Event : size_t {
    BEATS_RD_LSC,
    BEATS_RD_TEX,
    EXEC_CORE_ACTIVE,
    EXEC_INSTR_COUNT,
    EXEC_INSTR_CVT,
    EXEC_INSTR_FMA,
    EXEC_INSTR_SFU,
    FRAG_ACTIVE,
    FRAG_SHADER_THREADS,
    FRAG_WARPS,
    GPU_ACTIVE,
    GPU_ITER_ACTIVE,
    ITER_FRAG_ACTIVE,
    ITER_FRAG_READY_BLOCKED,
    ITER_FRAG_TASK_COMPLETED,
    ITER_TILER_ACTIVE,
    JS0_ACTIVE,
    JS0_TASKS,
    JS1_ACTIVE,
    L2_EXT_READ_BEATS,
    L2_EXT_WRITE_BEATS,
    LS_MEM_ATOMIC,
    LS_MEM_READ_FULL,
    LS_MEM_READ_SHORT,
    LS_MEM_WRITE_FULL,
    LS_MEM_WRITE_SHORT,
    PRIM_CLIPPED,
    PRIM_CULLED,
    PRIM_FACE_CULLED,
    PRIM_FRUSTUM_CULLED,
    PRIM_SAMPLE_CULLED,
    PRIM_SAT_CULLED,
    PRIM_SCISSOR_CULLED,
    PRIM_VISIBLE,
    TEX_COORD_ISSUE,
    TEX_FILT_NUM_OPERATIONS,
    event_count,
};

struct EventInfo { const char* name; Block block; };
inline constexpr EventInfo events[] = {
    {"BEATS_RD_LSC", shader},
    {"BEATS_RD_TEX", shader},
    {"EXEC_CORE_ACTIVE", shader},
    {"EXEC_INSTR_COUNT", shader},
    {"EXEC_INSTR_CVT", shader},
    {"EXEC_INSTR_FMA", shader},
    {"EXEC_INSTR_SFU", shader},
    {"FRAG_ACTIVE", shader},
    {"FRAG_SHADER_THREADS", shader},
    {"FRAG_WARPS", shader},
    {"GPU_ACTIVE", front},
    {"GPU_ITER_ACTIVE", front},
    {"ITER_FRAG_ACTIVE", front},
    {"ITER_FRAG_READY_BLOCKED", front},
    {"ITER_FRAG_TASK_COMPLETED", front},
    {"ITER_TILER_ACTIVE", front},
    {"JS0_ACTIVE", front},
    {"JS0_TASKS", front},
    {"JS1_ACTIVE", front},
    {"L2_EXT_READ_BEATS", memory},
    {"L2_EXT_WRITE_BEATS", memory},
    {"LS_MEM_ATOMIC", shader},
    {"LS_MEM_READ_FULL", shader},
    {"LS_MEM_READ_SHORT", shader},
    {"LS_MEM_WRITE_FULL", shader},
    {"LS_MEM_WRITE_SHORT", shader},
    {"PRIM_CLIPPED", tiler},
    {"PRIM_CULLED", tiler},
    {"PRIM_FACE_CULLED", tiler},
    {"PRIM_FRUSTUM_CULLED", tiler},
    {"PRIM_SAMPLE_CULLED", tiler},
    {"PRIM_SAT_CULLED", tiler},
    {"PRIM_SCISSOR_CULLED", tiler},
    {"PRIM_VISIBLE", tiler},
    {"TEX_COORD_ISSUE", shader},
    {"TEX_FILT_NUM_OPERATIONS", shader},
};

// width 是每个硬件块的槽位数。index 在所属块内定位事件，-1 表示该布局没有此事件。
// width is the number of slots per hardware block. index locates each event in its block, with -1 marking an absent event.
// https://github.com/ARM-software/libGPUCounters/tree/main/specification/database
struct Layout { unsigned width; std::array<int, event_count> index; };

constexpr Layout layout(unsigned width, std::initializer_list<std::pair<Event, int>> indexes) {
    Layout result{width, {}};
    for (auto& index : result.index) index = -1;
    for (const auto& entry : indexes) result.index[entry.first] = entry.second;
    return result;
}

// G625/G925 及 G1/G2 共用本采集器的 128 槽布局，片元、tiler 活跃事件在新版前端布局中有独立位置。
// G625/G925 and G1/G2 share this collector's 128-slot mapping, with separate fragment and
// tiler activity positions in the newer front-end layout.
inline constexpr auto g1 = layout(128, {
    {GPU_ACTIVE, 4}, {GPU_ITER_ACTIVE, 6}, {ITER_FRAG_ACTIVE, 48}, {ITER_FRAG_READY_BLOCKED, 54},
    {ITER_FRAG_TASK_COMPLETED, 50}, {ITER_TILER_ACTIVE, 64},
    {PRIM_FACE_CULLED, 12}, {PRIM_FRUSTUM_CULLED, 13}, {PRIM_SAMPLE_CULLED, 14},
    {PRIM_SCISSOR_CULLED, 70}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_CVT, 28},
    {EXEC_INSTR_FMA, 27}, {EXEC_INSTR_SFU, 29}, {FRAG_ACTIVE, 4}, {FRAG_SHADER_THREADS, 69},
    {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48}, {LS_MEM_READ_FULL, 44}, {LS_MEM_READ_SHORT, 45},
    {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47}, {TEX_FILT_NUM_OPERATIONS, 39},
});

// Bifrost 的 G31 和 G71 系列均为 64 槽、JM 前端，纹理工作量采用的事件随布局而异。
// Bifrost G31 and G71 families both use 64 slots and a JM front end, with different texture work events by layout.
inline constexpr auto g31 = layout(64, {
    {GPU_ACTIVE, 6}, {JS0_ACTIVE, 10}, {JS0_TASKS, 9}, {JS1_ACTIVE, 18},
    {PRIM_CLIPPED, 13}, {PRIM_CULLED, 12}, {PRIM_SAT_CULLED, 14}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_COUNT, 28},
    {FRAG_ACTIVE, 4}, {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48}, {LS_MEM_READ_FULL, 44},
    {LS_MEM_READ_SHORT, 45}, {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47},
    {TEX_FILT_NUM_OPERATIONS, 43},
});

inline constexpr auto g71 = layout(64, {
    {GPU_ACTIVE, 6}, {JS0_ACTIVE, 10}, {JS0_TASKS, 9}, {JS1_ACTIVE, 18},
    {PRIM_CLIPPED, 13}, {PRIM_CULLED, 12}, {PRIM_SAT_CULLED, 14}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_COUNT, 28},
    {FRAG_ACTIVE, 4}, {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48}, {LS_MEM_READ_FULL, 44},
    {LS_MEM_READ_SHORT, 45}, {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47}, {TEX_COORD_ISSUE, 40},
});

// G710 系列的 CSF 前端采用 iterator 事件，当前布局仍为每块 64 槽。
// The G710 family's CSF front end uses iterator events and retains 64 slots per block in this mapping.
inline constexpr auto g710 = layout(64, {
    {GPU_ACTIVE, 4}, {GPU_ITER_ACTIVE, 6}, {ITER_FRAG_ACTIVE, 32}, {ITER_FRAG_READY_BLOCKED, 38},
    {ITER_FRAG_TASK_COMPLETED, 34}, {ITER_TILER_ACTIVE, 16},
    {PRIM_CLIPPED, 13}, {PRIM_CULLED, 12}, {PRIM_SAT_CULLED, 14}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_CVT, 28},
    {EXEC_INSTR_FMA, 27}, {EXEC_INSTR_SFU, 29}, {FRAG_ACTIVE, 4}, {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48},
    {LS_MEM_READ_FULL, 44}, {LS_MEM_READ_SHORT, 45}, {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47},
    {TEX_FILT_NUM_OPERATIONS, 39},
});

// G715/G720 系列扩为 128 槽，可使用高位的 FRAG_SHADER_THREADS；G720 布局另有 scissor 剔除事件。
// G715/G720 families expand to 128 slots and can use the higher FRAG_SHADER_THREADS slot.
// The G720 mapping also has a scissor-culling event.
inline constexpr auto g715 = layout(128, {
    {GPU_ACTIVE, 4}, {GPU_ITER_ACTIVE, 6}, {ITER_FRAG_ACTIVE, 32}, {ITER_FRAG_READY_BLOCKED, 38},
    {ITER_FRAG_TASK_COMPLETED, 34}, {ITER_TILER_ACTIVE, 16},
    {PRIM_FACE_CULLED, 12}, {PRIM_FRUSTUM_CULLED, 13}, {PRIM_SAMPLE_CULLED, 14}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_CVT, 28},
    {EXEC_INSTR_FMA, 27}, {EXEC_INSTR_SFU, 29}, {FRAG_ACTIVE, 4}, {FRAG_SHADER_THREADS, 69},
    {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48}, {LS_MEM_READ_FULL, 44}, {LS_MEM_READ_SHORT, 45},
    {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47}, {TEX_FILT_NUM_OPERATIONS, 39},
});

inline constexpr auto g720 = layout(128, {
    {GPU_ACTIVE, 4}, {GPU_ITER_ACTIVE, 6}, {ITER_FRAG_ACTIVE, 32}, {ITER_FRAG_READY_BLOCKED, 38},
    {ITER_FRAG_TASK_COMPLETED, 34}, {ITER_TILER_ACTIVE, 16},
    {PRIM_FACE_CULLED, 12}, {PRIM_FRUSTUM_CULLED, 13}, {PRIM_SAMPLE_CULLED, 14},
    {PRIM_SCISSOR_CULLED, 70}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_CVT, 28},
    {EXEC_INSTR_FMA, 27}, {EXEC_INSTR_SFU, 29}, {FRAG_ACTIVE, 4}, {FRAG_SHADER_THREADS, 69},
    {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48}, {LS_MEM_READ_FULL, 44}, {LS_MEM_READ_SHORT, 45},
    {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47}, {TEX_FILT_NUM_OPERATIONS, 39},
});

// 早期 Valhall 仍用 64 槽 JM 布局，算术指标改从 FMA、CVT、SFU 分项取数。
// Early Valhall retains a 64-slot JM layout and draws arithmetic counts from separate FMA, CVT, and SFU events.
inline constexpr auto g77 = layout(64, {
    {GPU_ACTIVE, 6}, {JS0_ACTIVE, 10}, {JS0_TASKS, 9}, {JS1_ACTIVE, 18},
    {PRIM_CLIPPED, 13}, {PRIM_CULLED, 12}, {PRIM_SAT_CULLED, 14}, {PRIM_VISIBLE, 11},
    {L2_EXT_READ_BEATS, 32}, {L2_EXT_WRITE_BEATS, 47},
    {BEATS_RD_LSC, 56}, {BEATS_RD_TEX, 58}, {EXEC_CORE_ACTIVE, 26}, {EXEC_INSTR_CVT, 28},
    {EXEC_INSTR_FMA, 27}, {EXEC_INSTR_SFU, 29}, {FRAG_ACTIVE, 4}, {FRAG_WARPS, 9}, {LS_MEM_ATOMIC, 48},
    {LS_MEM_READ_FULL, 44}, {LS_MEM_READ_SHORT, 45}, {LS_MEM_WRITE_FULL, 46}, {LS_MEM_WRITE_SHORT, 47},
    {TEX_FILT_NUM_OPERATIONS, 39},
});

// warp_width 表示一个 warp 的线程数，供缺少直接片元线程事件的布局换算线程数。
// warp_width is the number of threads per warp, used to estimate fragment threads on layouts without a direct thread counter.
// task_size 是片元任务覆盖的方形区域边长，32 或 64 像素，平方后得到每任务的估算像素数。
// task_size is the edge length of a fragment task's square region, 32 or 64 pixels. Its square estimates pixels per task.
// active_erratum 标记 G715 系列 GPU_ACTIVE 误计空闲 CSF 异步操作，改用 GPU_ITER_ACTIVE。
// active_erratum marks the G715 family's GPU_ACTIVE overcount of idle CSF asynchronous operations. Use GPU_ITER_ACTIVE instead.
// https://arm-software.github.io/libGPUCounters/immortalis-g715_and_mali-g715_counter_reference.html
struct Product {
    uint32_t id;
    const char* name;
    const char* architecture;
    const Layout& layout;
    unsigned warp_width, task_size;
    bool bifrost, active_erratum;
};

inline constexpr Product products[] = {
    {0x7003, "Mali-G31", "Bifrost", g31, 4, 32, true, false},
    {0x7000, "Mali-G51", "Bifrost", g31, 4, 32, true, false},
    {0x7002, "Mali-G52", "Bifrost", g31, 8, 32, true, false},
    {0x6000, "Mali-G71", "Bifrost", g71, 4, 32, true, false},
    {0x6001, "Mali-G72", "Bifrost", g71, 4, 32, true, false},
    {0x7001, "Mali-G76", "Bifrost", g31, 8, 32, true, false},
    {0x9003, "Mali-G57", "Valhall", g77, 16, 32, false, false},
    {0x9000, "Mali-G77", "Valhall", g77, 16, 32, false, false},
    {0x9004, "Mali-G68", "Valhall", g77, 16, 32, false, false},
    {0x9002, "Mali-G78", "Valhall", g77, 16, 32, false, false},
    {0x9005, "Mali-G78AE", "Valhall", g77, 16, 32, false, false},
    {0xa004, "Mali-G310", "Valhall", g710, 16, 32, false, false},
    {0xa003, "Mali-G510", "Valhall", g710, 16, 32, false, false},
    {0xa007, "Mali-G610", "Valhall", g710, 16, 32, false, false},
    {0xa002, "Mali-G710", "Valhall", g710, 16, 32, false, false},
    {0xb003, "Mali-G615", "Valhall", g715, 16, 32, false, true},
    {0xb002, "Immortalis-G715", "Valhall", g715, 16, 32, false, true},
    {0xc001, "Mali-G620", "5th Generation", g720, 16, 64, false, false},
    {0xc000, "Immortalis-G720", "5th Generation", g720, 16, 64, false, false},
    {0xd001, "Mali-G625", "5th Generation", g1, 16, 64, false, false},
    {0xd000, "Immortalis-G925", "5th Generation", g1, 16, 64, false, false},
    {0xe003, "Mali G1-Pro", "5th Generation", g1, 16, 64, false, false},
    {0xe001, "Mali G1-Premium", "5th Generation", g1, 16, 64, false, false},
    {0xe000, "Mali G1-Ultra", "5th Generation", g1, 16, 64, false, false},
    {0xf003, "Mali G2-Pro", "5th Generation", g1, 16, 64, false, false},
    {0xf001, "Mali G2-Premium", "5th Generation", g1, 16, 64, false, false},
    {0xf005, "Mali G2-Ultra", "5th Generation", g1, 16, 64, false, false},
    // Arm libGPUCounters product_id.cpp 中的附加产品 ID。 / Additional IDs from Arm libGPUCounters product_id.cpp.
    {0x9001, "Mali-G57", "Valhall", g77, 16, 32, false, false},
    {0xf000, "Mali G2-Ultra", "5th Generation", g1, 16, 64, false, false},
};

} // namespace agc::mali
