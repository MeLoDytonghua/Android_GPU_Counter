// 为 Mali 后端提供设备属性查询和统一的窗口读数接口，底层 ioctl 与 mmap 由 reader.cpp 管理。
// Supplies device property queries and a common window-reading interface to the Mali backend.
// reader.cpp manages the underlying ioctls and mappings.
#pragma once

#include "../collector.h"
#include "layouts.h"

namespace agc::mali {

// VERSION_CHECK 确定 kbase 接口世代，对应 JM_PRE_R21、JM_POST_R21 和 CSF。
// VERSION_CHECK identifies the kbase interface generation as JM_PRE_R21, JM_POST_R21, or CSF.
enum class Interface { legacy_jm, jm, csf };

// 汇总驱动报告的原始 GPU_ID 与产品号，并记录解码样本需要的 L2 和 shader 拓扑。
// Holds the raw GPU_ID and product ID from the driver, plus the L2 and shader topology needed to decode samples.
struct Properties {
    uint64_t raw_id = 0;
    uint64_t core_mask = 0;
    uint32_t product = 0;
    uint32_t l2_slices = 0;
    uint32_t l2_features = 0;
};

bool query_properties(int fd, Interface& interface, Properties& properties, Error& error);

// reader 持有采样 fd 和映射，read() 返回按硬件块实例汇总的当前窗口事件。
// The reader owns the sample fd and mapping. read() returns current-window events summed across hardware block instances.
class Reader {
public:
    virtual ~Reader() = default;
    virtual bool read(Reading& reading, std::string& error, StopInput* input) = 0;
    virtual const char* name() const = 0;
    int read_errno() const { return read_errno_; }
protected:
    int read_errno_ = 0;
};

// 工厂函数借用设备 fd 建立 reader。调用方让设备 fd 活到 reader 清理之后。
// The factories borrow the device fd to create a reader. The caller keeps the device fd alive through reader cleanup.
std::unique_ptr<Reader> make_kinstr(int fd, const Product& product, const Properties& properties, Error& error);
std::unique_ptr<Reader> make_vinstr(int fd, Interface interface, const Product& product,
                                   const Properties& properties, Error& error);

} // namespace agc::mali
