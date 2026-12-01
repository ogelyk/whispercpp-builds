# Custom setup.py for the pywhispercpp v1.5.2 Windows/Vulkan wheel build.
#
# Based on upstream:
# https://github.com/absadiki/pywhispercpp/blob/v1.5.2/setup.py
#
# Local changes:
# - Set an explicit package version (avoids setuptools-scm deriving a dev version).
# - Discover whisper.dll from the actual CMake build tree instead of assuming
#   a Visual Studio-style ".../bin/Release" directory.
# - Fail with useful diagnostics if DLL discovery or wheel repair fails.

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from setuptools import Extension, find_packages, setup
from setuptools.command.build_ext import build_ext
from setuptools.command.bdist_wheel import bdist_wheel


PLAT_TO_CMAKE = {
    "win32": "Win32",
    "win-amd64": "x64",
    "win-arm32": "ARM",
    "win-arm64": "ARM64",
}

dll_folder = None


class CMakeExtension(Extension):
    def __init__(self, name: str, sourcedir: str = "") -> None:
        super().__init__(name, sources=[])
        self.sourcedir = os.fspath(Path(sourcedir).resolve())


class CMakeBuild(build_ext):
    def build_extension(self, ext: CMakeExtension) -> None:
        ext_fullpath = Path.cwd() / self.get_ext_fullpath(ext.name)
        extdir = ext_fullpath.parent.resolve()

        debug = int(os.environ.get("DEBUG", 0)) if self.debug is None else self.debug
        cfg = "Debug" if debug else "Release"

        cmake_generator = os.environ.get("CMAKE_GENERATOR", "")
        cmake_args = [
            f"-DCMAKE_LIBRARY_OUTPUT_DIRECTORY={extdir}{os.sep}",
            f"-DPython_EXECUTABLE={sys.executable}",
            f"-DCMAKE_BUILD_TYPE={cfg}",
        ]

        if self.editable_mode:
            if sys.platform.startswith("darwin"):
                cmake_args += [
                    "-DCMAKE_INSTALL_RPATH=@loader_path",
                    "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON",
                ]
            elif sys.platform.startswith("linux"):
                cmake_args += [
                    "-DCMAKE_INSTALL_RPATH=$ORIGIN",
                    "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON",
                ]

        build_args = []

        if "CMAKE_ARGS" in os.environ:
            cmake_args += [
                item for item in os.environ["CMAKE_ARGS"].split(" ") if item
            ]

        cmake_args += [
            f"-DEXAMPLE_VERSION_INFO={self.distribution.get_version()}"
        ]

        if self.compiler.compiler_type != "msvc":
            if not cmake_generator or cmake_generator == "Ninja":
                try:
                    import ninja

                    ninja_executable_path = Path(ninja.BIN_DIR) / "ninja"
                    cmake_args += [
                        "-GNinja",
                        f"-DCMAKE_MAKE_PROGRAM:FILEPATH={ninja_executable_path}",
                    ]
                except ImportError:
                    pass
        else:
            single_config = any(
                x in cmake_generator for x in {"NMake", "Ninja"}
            )
            contains_arch = any(
                x in cmake_generator for x in {"ARM", "Win64"}
            )

            if not single_config and not contains_arch:
                cmake_args += ["-A", PLAT_TO_CMAKE[self.plat_name]]

            if not single_config:
                cmake_args += [
                    f"-DCMAKE_LIBRARY_OUTPUT_DIRECTORY_{cfg.upper()}={extdir}"
                ]
                build_args += ["--config", cfg]

        if sys.platform.startswith("darwin"):
            os.environ.setdefault("MACOSX_DEPLOYMENT_TARGET", "14.0")
            cmake_args += [
                f"-DCMAKE_OSX_DEPLOYMENT_TARGET={os.environ['MACOSX_DEPLOYMENT_TARGET']}"
            ]
            archs = re.findall(r"-arch (\S+)", os.environ.get("ARCHFLAGS", ""))
            if archs:
                cmake_args += [
                    "-DCMAKE_OSX_ARCHITECTURES={}".format(";".join(archs))
                ]

        if "CMAKE_BUILD_PARALLEL_LEVEL" not in os.environ:
            if hasattr(self, "parallel") and self.parallel:
                build_args += [f"-j{self.parallel}"]

        build_temp = Path(self.build_temp) / ext.name
        build_temp.mkdir(parents=True, exist_ok=True)

        # Preserve upstream behavior of forwarding environment variables to CMake.
        for key, value in os.environ.items():
            cmake_args.append(f"-D{key}={value}")

        subprocess.run(
            ["cmake", ext.sourcedir, *cmake_args],
            cwd=build_temp,
            check=True,
        )
        subprocess.run(
            ["cmake", "--build", ".", *build_args],
            cwd=build_temp,
            check=True,
        )

        global dll_folder
        if sys.platform.startswith("win"):
            # Search the CMake build directory recursively. This works with
            # Ninja (single-config) and Visual Studio (multi-config) layouts.
            dll_candidates = [
                path
                for path in build_temp.rglob("*")
                if path.is_file() and path.name.lower() == "whisper.dll"
            ]

            if not dll_candidates:
                native_artifacts = [
                    str(path)
                    for path in build_temp.rglob("*")
                    if path.is_file()
                    and path.suffix.lower() in {".dll", ".lib", ".pyd"}
                ]
                raise RuntimeError(
                    "whisper.dll was not found after the CMake build. "
                    f"Build directory: {build_temp}. "
                    f"Native artifacts found: {native_artifacts}"
                )

            # repairwheel's -l argument must be the directory containing the DLL.
            dll_folder = str(dll_candidates[0].parent)
            print(f"Found whisper.dll: {dll_candidates[0]}")
            print(f"DLL search directory for repairwheel: {dll_folder}")


class RepairWheel(bdist_wheel):
    def run(self) -> None:
        super().run()
        if sys.platform.startswith("win"):
            self.repair_wheel()

    def repair_wheel(self) -> None:
        global dll_folder

        if not dll_folder or not Path(dll_folder).is_dir():
            raise RuntimeError(
                f"Invalid DLL directory for repairwheel: {dll_folder!r}"
            )

        dlls = sorted(path.name for path in Path(dll_folder).glob("*.dll"))
        if not any(name.lower() == "whisper.dll" for name in dlls):
            raise RuntimeError(
                f"whisper.dll is missing from {dll_folder}. DLLs found: {dlls}"
            )

        wheels = list(Path(self.dist_dir).glob(
            f"{self.distribution.get_name()}*.whl"
        ))
        if len(wheels) != 1:
            raise RuntimeError(
                f"Expected exactly one wheel in {self.dist_dir}, "
                f"found: {[str(path) for path in wheels]}"
            )

        wheel_path = wheels[0]
        print(f"Repairing wheel: {wheel_path}")
        print(f"Using DLL directory: {dll_folder}")

        with tempfile.TemporaryDirectory(prefix="repaired_wheel_") as tmp_dir:
            result = subprocess.run(
                [
                    "repairwheel",
                    str(wheel_path),
                    "-o",
                    tmp_dir,
                    "-l",
                    dll_folder,
                ],
                check=False,
                capture_output=True,
                text=True,
            )

            if result.stdout:
                print("repairwheel stdout:")
                print(result.stdout)
            if result.stderr:
                print("repairwheel stderr:")
                print(result.stderr)

            if result.returncode != 0:
                raise RuntimeError(
                    f"repairwheel failed with exit code {result.returncode}"
                )

            repaired_wheels = list(Path(tmp_dir).glob("*.whl"))
            if len(repaired_wheels) != 1:
                raise RuntimeError(
                    "repairwheel did not produce exactly one wheel. "
                    f"Output directory contents: "
                    f"{[str(path) for path in Path(tmp_dir).iterdir()]}"
                )

            repaired_wheel = repaired_wheels[0]
            self.copy_file(repaired_wheel, wheel_path)
            print(f"Repaired wheel copied to: {wheel_path}")


this_directory = Path(__file__).parent
long_description = (this_directory / "README.md").read_text(encoding="utf-8")

# The release tag is v1.5.2. Explicit version prevents setuptools-scm from
# substituting a checkout-derived development version.
package_version = os.environ.get("PYWHISPERCPP_VERSION", "1.5.2")

setup(
    name="pywhispercpp",
    version=package_version,
    author="absadiki",
    description="Python bindings for whisper.cpp",
    long_description=long_description,
    ext_modules=[CMakeExtension("_pywhispercpp")],
    cmdclass={
        "build_ext": CMakeBuild,
        "bdist_wheel": RepairWheel,
    },
    zip_safe=False,
    python_requires=">=3.8",
    packages=find_packages("."),
    package_dir={"": "."},
    include_package_data=True,
    package_data={"pywhispercpp": ["*.pyi", "py.typed"]},
    long_description_content_type="text/markdown",
    license="MIT",
    entry_points={
        "console_scripts": [
            "pwcpp=pywhispercpp.examples.main:main",
            "pwcpp-assistant=pywhispercpp.examples.assistant:_main",
            "pwcpp-livestream=pywhispercpp.examples.livestream:_main",
            "pwcpp-recording=pywhispercpp.examples.recording:_main",
            "pwcpp-gui=pywhispercpp.examples.gui:_main",
        ]
    },
    project_urls={
        "Documentation": "https://absadiki.github.io/pywhispercpp/",
        "Source": "https://github.com/absadiki/pywhispercpp",
        "Tracker": "https://github.com/absadiki/pywhispercpp/issues",
    },
    install_requires=["numpy", "requests", "tqdm", "platformdirs"],
    extras_require={"examples": ["sounddevice", "webrtcvad"], "gui": ["pyqt5"]},
)
