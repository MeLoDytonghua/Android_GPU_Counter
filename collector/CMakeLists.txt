# 将协议入口和两个 GPU 后端链接为一个可由 ADB 部署的设备端程序。
# Links the protocol entry point and both GPU backends into one device executable for ADB deployment.
# build_collector.py 逐 ABI 传入 NDK toolchain 和 ANDROID_STL=c++_static，
# 使部署无需另外推送 libc++_shared.so。
# build_collector.py supplies the NDK toolchain and ANDROID_STL=c++_static for each ABI,
# so deployment requires no separate libc++_shared.so.
cmake_minimum_required(VERSION 3.16)
project(android_gpu_collector LANGUAGES CXX)

add_executable(android_gpu_collector
    src/main.cpp
    src/collector.cpp
    src/qcom/kgsl.cpp
    src/mali/mali.cpp
    src/mali/reader.cpp
)
set_target_properties(android_gpu_collector PROPERTIES
    CXX_STANDARD 17
    CXX_STANDARD_REQUIRED ON
    CXX_EXTENSIONS OFF
)
# -Wall/-Wextra 启用常见诊断，-Os 优先缩小 ADB 部署产物。
# -Wall/-Wextra enable common diagnostics, and -Os favors a smaller ADB payload.
target_compile_options(android_gpu_collector PRIVATE -Wall -Wextra -Os)
if(ANDROID)
    # 对齐 Android ELF 装载段，适配使用 16 KiB 页的设备。
    # Align Android ELF load segments for devices that use 16 KiB pages.
    target_link_options(android_gpu_collector PRIVATE -Wl,-z,max-page-size=16384)
endif()
