"""Cross-compile gamdl 5.0 (Rust + apple-auth C++20) into an Android wheel for Chaquopy."""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

GAMDL_REPO = "https://github.com/glomatico/gamdl.git"
GAMDL_TAG = "v5.0"
CHAQUOPY_TARGET_VERSION = "3.11.17-0"
API_LEVEL = 24

# android_abi -> (rust_target, clang_prefix, wheel_abi_tag)
TARGETS: dict[str, tuple[str, str, str]] = {
    "arm64-v8a": ("aarch64-linux-android", "aarch64-linux-android24", "arm64_v8a"),
    "armeabi-v7a": ("armv7-linux-androideabi", "armv7a-linux-androideabi24", "armeabi_v7a"),
    "x86_64": ("x86_64-linux-android", "x86_64-linux-android24", "x86_64"),
    "x86": ("i686-linux-android", "i686-linux-android24", "x86"),
}


def find_ndk() -> Path:
    for var in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT", "ANDROID_NDK"):
        val = os.environ.get(var)
        if val and Path(val).is_dir():
            return Path(val)
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk:
        ndk_root = Path(sdk) / "ndk"
        if ndk_root.is_dir():
            versions = sorted((p for p in ndk_root.iterdir() if p.is_dir()), reverse=True)
            if versions:
                return versions[0]
    raise RuntimeError("Android NDK not found. Set ANDROID_NDK_HOME or ANDROID_HOME.")


def patch_build_rs(repo: Path) -> None:
    path = repo / "native" / "build.rs"
    src = path.read_text(encoding="utf-8")

    cmake_anchor = '    config.env("CMAKE_BUILD_PARALLEL_LEVEL", "2");'
    cmake_patch = (
        '    config.env("CMAKE_BUILD_PARALLEL_LEVEL", "2");\n'
        '    if target.contains("android") {\n'
        '        if let Ok(tc) = env::var("ANDROID_CMAKE_TOOLCHAIN") {\n'
        '            config.define("CMAKE_TOOLCHAIN_FILE", tc);\n'
        '        }\n'
        '        if let Ok(abi) = env::var("ANDROID_ABI") {\n'
        '            config.define("ANDROID_ABI", abi);\n'
        '        }\n'
        '        config.define("ANDROID_PLATFORM", "android-24");\n'
        '        config.define("ANDROID_STL", "c++_static");\n'
        '        config.define("ANDROID_ARM_NEON", "TRUE");\n'
        '        config.define("CMAKE_BUILD_TYPE", "Release");\n'
        '    }'
    )
    assert cmake_anchor in src, "Expected CMAKE_BUILD_PARALLEL_LEVEL anchor in native/build.rs"
    src = src.replace(cmake_anchor, cmake_patch, 1)

    stdcpp_anchor = '            println!("cargo:rustc-link-lib=stdc++");'
    stdcpp_patch = (
        '            if target.contains("android") {\n'
        '                println!("cargo:rustc-link-lib=c++_static");\n'
        '                println!("cargo:rustc-link-lib=c++abi");\n'
        '                println!("cargo:rustc-link-lib=m");\n'
        '                if target.starts_with("armv7") {\n'
        '                    println!("cargo:rustc-link-lib=atomic");\n'
        '                }\n'
        '                println!("cargo:rustc-link-lib=unwind");\n'
        '                println!("cargo:rustc-link-lib=dl");\n'
        '            } else {\n'
        '                println!("cargo:rustc-link-lib=stdc++");\n'
        '            }'
    )
    assert stdcpp_anchor in src, "Expected stdc++ link anchor in native/build.rs"
    src = src.replace(stdcpp_anchor, stdcpp_patch, 1)
    path.write_text(src, encoding="utf-8")


def fetch_chaquopy_python_libs(abi: str, dest_dir: Path) -> Path:
    """Download Chaquopy's official Android target zip and extract libpython3(.11).so."""
    url = (
        f"https://repo1.maven.org/maven2/com/chaquo/python/target/"
        f"{CHAQUOPY_TARGET_VERSION}/target-{CHAQUOPY_TARGET_VERSION}-{abi}.zip"
    )
    zip_path = dest_dir / f"target-{abi}.zip"
    urllib.request.urlretrieve(url, zip_path)
    lib_dir = dest_dir / "pylibs"
    lib_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"jniLibs/{abi}/"
    with zipfile.ZipFile(zip_path, "r") as zin:
        for name in zin.namelist():
            if name.startswith(prefix) and name.endswith(".so"):
                fname = Path(name).name
                if fname.startswith("libpython"):
                    (lib_dir / fname).write_bytes(zin.read(name))
    assert (lib_dir / "libpython3.so").is_file(), f"Missing libpython3.so in {url}"
    assert (lib_dir / "libpython3.11.so").is_file(), f"Missing libpython3.11.so in {url}"
    return lib_dir


def retag_wheel(wheel_path: Path, platform_tag: str, out_dir: Path) -> Path:
    """Rewrite wheel filename, WHEEL Tag, and RECORD hashes for Chaquopy Android pip."""
    name = wheel_path.name
    match = re.match(r"^(.+?)-(cp\d+-abi3)-.+\.whl$", name)
    assert match, f"Unexpected wheel filename: {name}"
    new_tag = f"{match.group(2)}-{platform_tag}"
    dest = out_dir / f"{match.group(1)}-{new_tag}.whl"

    entries: list[tuple[str, bytes]] = []
    record_name = ""
    with zipfile.ZipFile(wheel_path, "r") as zin:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename.endswith(".dist-info/WHEEL"):
                text = data.decode("utf-8")
                text = re.sub(r"^Tag: .*$", f"Tag: {new_tag}", text, flags=re.MULTILINE)
                data = text.encode("utf-8")
            elif info.filename.endswith(".dist-info/RECORD"):
                record_name = info.filename
                continue
            entries.append((info.filename, data))

    record_lines: list[str] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for fname, data in entries:
            zout.writestr(fname, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            record_lines.append(f"{fname},sha256={digest},{len(data)}")
        if record_name:
            record_lines.append(f"{record_name},,")
            zout.writestr(record_name, ("\n".join(record_lines) + "\n").encode("utf-8"))
    return dest


def verify_wheel_needed(wheel_path: Path, readelf: Path, work_dir: Path) -> None:
    """Print DT_NEEDED entries for bundled .so files and guard against libc++_shared.so."""
    if not readelf.is_file():
        print(f"Skipping DT_NEEDED check (readelf not found: {readelf})")
        return
    with zipfile.ZipFile(wheel_path, "r") as zin:
        so_members = [n for n in zin.namelist() if n.endswith(".so")]
        assert so_members, f"No .so files found in {wheel_path}"
        for member in so_members:
            so_path = work_dir / Path(member).name
            so_path.write_bytes(zin.read(member))
            out = subprocess.check_output([str(readelf), "-d", str(so_path)], text=True)
            needed = re.findall(r"Shared library:\s+\[([^\]]+)\]", out)
            print(f"DT_NEEDED for {member}: {needed}")
            assert "libc++_shared.so" not in needed, (
                f"{member} unexpectedly depends on libc++_shared.so: {needed}"
            )
            assert "libpython3.11.so" in needed, (
                f"{member} missing libpython3.11.so dependency: {needed}"
            )
            assert all("/" not in lib for lib in needed), (
                f"{member} contains absolute/relative path in DT_NEEDED: {needed}"
            )


def build_wheel(abi: str, out_dir: Path) -> Path:
    if abi not in TARGETS:
        raise ValueError(f"Unsupported ABI {abi!r}; choose from {', '.join(TARGETS)}")
    rust_target, clang_prefix, wheel_abi = TARGETS[abi]
    ndk = find_ndk()
    host_tag = "linux-x86_64" if sys.platform.startswith("linux") else "darwin-x86_64"
    bin_dir = ndk / "toolchains" / "llvm" / "prebuilt" / host_tag / "bin"
    toolchain_cmake = ndk / "build" / "cmake" / "android.toolchain.cmake"
    assert bin_dir.is_dir(), f"NDK LLVM bin not found: {bin_dir}"
    assert toolchain_cmake.is_file(), f"NDK CMake toolchain not found: {toolchain_cmake}"

    cc = str(bin_dir / f"{clang_prefix}-clang")
    cxx = str(bin_dir / f"{clang_prefix}-clang++")
    ar = str(bin_dir / "llvm-ar")

    with tempfile.TemporaryDirectory(prefix=f"gamdl-{abi}-") as tmp:
        tmp_path = Path(tmp)
        pylib_dir = fetch_chaquopy_python_libs(abi, tmp_path)
        repo = tmp_path / "gamdl"
        raw_out = tmp_path / "dist"
        subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", GAMDL_TAG, "--recursive", GAMDL_REPO, str(repo)],
            check=True,
        )
        patch_build_rs(repo)

        # Stage vendored Python bindings (apple_auth + kotone) just like PEP 517 backend does.
        sys.path.insert(0, str(repo / "build_support"))
        import stage_vendor  # type: ignore[import-not-found]

        stage_vendor.stage(repo)

        env = os.environ.copy()
        triple_upper = rust_target.upper().replace("-", "_")
        triple_lower = rust_target.replace("-", "_")
        env[f"CARGO_TARGET_{triple_upper}_LINKER"] = cc
        env[f"CC_{triple_lower}"] = cc
        env[f"CXX_{triple_lower}"] = cxx
        env[f"AR_{triple_lower}"] = ar
        env["ANDROID_ABI"] = abi
        env["ANDROID_API_LEVEL"] = str(API_LEVEL)
        env["ANDROID_CMAKE_TOOLCHAIN"] = str(toolchain_cmake)
        env["PYO3_CROSS_PYTHON_VERSION"] = "3.11"
        rustflags = [
            f"-Lnative={pylib_dir}",
            "-C", f"link-arg=-L{pylib_dir}",
            "-C", "link-arg=-Wl,--no-as-needed",
            "-C", "link-arg=-lpython3.11",
            "-C", "link-arg=-Wl,--as-needed",
        ]
        if abi in {"arm64-v8a", "x86_64"}:
            rustflags += ["-C", "link-arg=-Wl,-z,max-page-size=16384"]
        elif abi == "armeabi-v7a":
            rustflags += [
                "-C", "link-arg=-latomic",
                "-C", "link-arg=-Wl,--exclude-libs,libunwind.a",
            ]
        env["RUSTFLAGS"] = " ".join(rustflags)

        subprocess.run(
            [
                sys.executable,
                "-m",
                "maturin",
                "build",
                "--release",
                "--target",
                rust_target,
                "--compatibility",
                "off",
                "--out",
                str(raw_out),
            ],
            cwd=str(repo),
            env=env,
            check=True,
        )

        wheels = list(raw_out.glob("gamdl-*.whl"))
        assert len(wheels) == 1, f"Expected 1 wheel in {raw_out}, found {wheels}"
        final = retag_wheel(wheels[0], f"android_{API_LEVEL}_{wheel_abi}", out_dir)
        verify_wheel_needed(final, bin_dir / "llvm-readelf", tmp_path)
        print(f"Built Android wheel: {final}")
        return final


def main() -> None:
    parser = argparse.ArgumentParser(description="Build gamdl 5.0 Android wheel for one ABI")
    parser.add_argument("--abi", required=True, choices=sorted(TARGETS))
    parser.add_argument("--out", type=Path, default=Path("android/app/wheels"))
    args = parser.parse_args()
    build_wheel(args.abi, args.out.resolve())


if __name__ == "__main__":
    main()
