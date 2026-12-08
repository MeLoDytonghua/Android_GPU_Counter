# 在宿主机发现 NDK、CMake 和 Ninja，为 collector/ 配置各 Android ABI 并将部署产物写入 bin/。
# Finds NDK, CMake, and Ninja on the host, configures collector/ for each Android ABI, and stages deployable binaries in bin/.
"""Cross-compile the collector using an installed Android NDK, CMake and Ninja."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


ABIS = ("arm64-v8a", "armeabi-v7a")
ROOT = Path(__file__).resolve().parents[1]
PLATFORM = "android-24"


# 比较数字版本元组以正确排序并行安装的 SDK 工具。缺少版本属性时使用目录名。
# Compare numeric revision tuples to order side-by-side SDK tools. Use the directory name if revision metadata is missing.
def revision(path):
    props = path / "source.properties"
    if props.is_file():
        match = re.search(r"Pkg\.Revision\s*=\s*([\d.]+)", props.read_text(encoding="utf-8"))
        if match:
            return tuple(map(int, match[1].split(".")))
    return tuple(map(int, re.findall(r"\d+", path.name)))


def tool_paths():
    sdk_roots = [
        Path(os.environ[name]).expanduser()
        for name in ("ANDROID_SDK_ROOT", "ANDROID_HOME")
        if os.environ.get(name)
    ]
    if os.name == "nt":
        if local := os.environ.get("LOCALAPPDATA"):
            sdk_roots.append(Path(local) / "Android" / "Sdk")
        sdk_roots.append(Path("D:/Android/Sdk"))
    else:
        sdk_roots.extend((Path.home() / "Android/Sdk", Path.home() / "Library/Android/sdk"))

    # 接受含 Android CMake toolchain 的 NDK。显式路径优先，自动选择时优先 27 系列，再比较版本。
    # Accept NDK installs with the Android CMake toolchain. Prefer the explicit path, then favor the 27 series before comparing revisions.
    ndk_candidates = []
    cmake_folders = []
    for sdk in sdk_roots:
        ndk_candidates.extend((sdk / "ndk").glob("*/"))
        ndk_candidates.append(sdk / "ndk-bundle")
        cmake_folders.extend((sdk / "cmake").glob("*/"))
    ndk_candidates = [
        path for path in ndk_candidates
        if (path / "build" / "cmake" / "android.toolchain.cmake").is_file()
    ]
    ndk = None
    if explicit := os.environ.get("ANDROID_NDK_HOME"):
        path = Path(explicit).expanduser()
        if (path / "build" / "cmake" / "android.toolchain.cmake").is_file():
            ndk = path
    if ndk is None:
        def preference(path):
            version = revision(path)
            return version[:1] == (27,), version

        ndk = max(ndk_candidates, key=preference, default=None)
    if ndk is None:
        raise RuntimeError("Android NDK not found. Set ANDROID_NDK_HOME or ANDROID_SDK_ROOT.")

    # 从新版到旧版查找 SDK CMake 和 Ninja，优先取同包工具，缺少的工具各自回退到 PATH。
    # Search SDK packages newest first and favor CMake and Ninja from the same package. Either missing tool falls back to PATH.
    suffix = ".exe" if os.name == "nt" else ""
    cmake = ninja = None
    for folder in sorted(cmake_folders, key=revision, reverse=True):
        tools = folder / "bin"
        candidate_cmake, candidate_ninja = (tools / (name + suffix) for name in ("cmake", "ninja"))
        if cmake is None and candidate_cmake.is_file():
            cmake = candidate_cmake
            if candidate_ninja.is_file():
                ninja = candidate_ninja
        if ninja is None and candidate_ninja.is_file():
            ninja = candidate_ninja
    cmake = cmake or shutil.which("cmake")
    ninja = ninja or shutil.which("ninja")
    if not cmake or not ninja:
        raise RuntimeError("CMake and Ninja are required. Install the SDK CMake package or put both on PATH.")
    # 使用同一 NDK 的 llvm-strip 处理 Android ELF，避免依赖宿主机的 strip。
    # Use llvm-strip from the same NDK for Android ELF files without depending on the host's strip.
    strip = next(
        (path for path in (ndk / "toolchains" / "llvm" / "prebuilt").glob(f"*/bin/llvm-strip{suffix}")
         if path.is_file()),
        None,
    )
    if strip is None:
        raise RuntimeError(f"llvm-strip not found in {ndk}")
    return ndk.resolve(), Path(cmake).resolve(), Path(ninja).resolve(), strip.resolve()


def run(*args):
    argv = tuple(map(str, args))
    print(subprocess.list2cmdline(argv), flush=True)
    subprocess.run(argv, check=True)


# Windows 上用最小构建探测 Ninja 能否完成子进程等待，超时才进入直接执行路径。
# On Windows, a minimal build checks whether Ninja can finish waiting for a child. A timeout selects direct execution.
def ninja_can_run(ninja, work):
    if os.name != "nt":
        return True
    probe = work / "ninja-probe"
    probe.mkdir()
    (probe / "build.ninja").write_text(
        "rule probe\n  command = cmd.exe /d /c exit 0\nbuild probe: probe\n",
        encoding="ascii",
    )
    try:
        subprocess.run([ninja], cwd=probe, check=True, capture_output=True, timeout=4)
        return True
    except subprocess.TimeoutExpired:
        # 子进程执行后，部分受限 Windows 环境的 Ninja 等不到退出通知。
        # Some restricted Windows environments leave Ninja waiting for child completion.
        print("Ninja child wait timed out. Running the CMake-generated Ninja commands directly.", flush=True)
        return False


def build_target(cmake, ninja, build, native_ninja):
    if native_ninja:
        run(cmake, "--build", build)
        return
    # Ninja 只展开 CMake 生成的命令，由 Python 按输出顺序执行并检查每条命令的返回值。
    # Ninja only expands the CMake-generated commands. Python executes them in the emitted order and checks each result.
    commands = subprocess.check_output(
        [ninja, "-t", "commands", "android_gpu_collector"], cwd=build, text=True,
    )
    for command in commands.splitlines():
        if command.strip():
            print(command, flush=True)
            subprocess.run(command, cwd=build, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--abis", nargs="+", choices=ABIS, default=ABIS)
    options = parser.parse_args()
    ndk, cmake, ninja, strip = tool_paths()
    print(f"NDK {ndk}\nCMake {cmake}\nNinja {ninja}\nPlatform {PLATFORM}", flush=True)
    with tempfile.TemporaryDirectory(prefix="agc-build-") as directory:
        work = Path(directory)
        native_ninja = ninja_can_run(ninja, work)
        # 回退模式跳过会遇到同一 Ninja 等待问题的 CMake 探测，实际目标仍交给 NDK 编译。
        # The fallback skips CMake probes that would hit the same Ninja wait issue. The NDK still compiles the actual target.
        skip_try_compile = () if native_ninja else (
            "-DCMAKE_CXX_COMPILER_WORKS=TRUE", "-DCMAKE_CXX_ABI_COMPILED=TRUE",
        )
        products = []
        for abi in dict.fromkeys(options.abis):
            # 每个 ABI 使用独立的 CMake 缓存，静态链接 libc++ 便于通过 ADB 单文件部署。
            # Each ABI uses a separate CMake cache and links libc++ statically for single-file ADB deployment.
            build = work / abi
            run(
                cmake, "-S", ROOT / "collector", "-B", build, "-G", "Ninja",
                f"-DCMAKE_MAKE_PROGRAM={ninja}",
                f"-DCMAKE_TOOLCHAIN_FILE={ndk / 'build/cmake/android.toolchain.cmake'}",
                "-DCMAKE_BUILD_TYPE=Release", f"-DANDROID_ABI={abi}",
                f"-DANDROID_PLATFORM={PLATFORM}", "-DANDROID_STL=c++_static",
                *skip_try_compile,
            )
            build_target(cmake, ninja, build, native_ninja)
            executable = build / "android_gpu_collector"
            run(strip, "--strip-unneeded", executable)
            products.append((abi, executable))

        # 全部选定 ABI 完成编译和 --strip-unneeded 后再复制产物，退出上下文时清理临时构建树。
        # Copy artifacts after every selected ABI is built and processed by --strip-unneeded. The context cleans up the temporary build tree.
        for abi, executable in products:
            target = ROOT / "bin" / abi / executable.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(executable, target)
            print(f"Built {target.relative_to(ROOT)} ({target.stat().st_size:,} bytes)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Build failed: {error}", file=sys.stderr)
        sys.exit(1)
