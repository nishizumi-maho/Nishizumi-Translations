"""PyInstaller build for the desktop app.

    uv sync --locked --extra gui --extra asr --group build
    uv run --no-sync python build_executable.py --clean --self-test

Produces ``dist/NishizumiTranslations/``. The Windows installer in
``installer/jp2subs.iss`` packages that folder.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.resolve()
SRC_DIR = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from jp2subs import __version__, branding, diagnostics  # noqa: E402

BUNDLE_NAME = "NishizumiTranslations"

#: Qt modules in PySide6-Essentials that the app never imports. Each one costs
#: megabytes in the bundle.
EXCLUDED_MODULES = (
    "PySide6.QtConcurrent",
    "PySide6.QtDBus",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtNetwork",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickTest",
    "PySide6.QtQuickWidgets",
    "PySide6.QtSql",
    "PySide6.QtTest",
    "PySide6.QtUiTools",
    "PySide6.QtXml",
    "av",  # 78 MB of codecs nothing here uses, see asr/faster.py
    "IPython",
    "matplotlib",
    "PIL",
    "pytest",
    "setuptools",
    "tkinter",
)

#: Collected with Qt and never loaded: drawing OpenGL without a graphics card,
#: and the translations of dialogs that Windows draws itself.
UNUSED_FILES = ("PySide6/opengl32sw.dll", "PySide6/translations")

#: Data files the libraries read at run time, which PyInstaller cannot see.
REQUIRED = {
    "budoux": ("--collect-data=budoux",),
    "sudachipy": ("--collect-data=sudachipy", "--collect-binaries=sudachipy"),
    "sudachidict_small": ("--collect-data=sudachidict_small",),
}
OPTIONAL = {
    "faster_whisper": ("--collect-submodules=faster_whisper", "--collect-data=faster_whisper"),
    "ctranslate2": ("--collect-binaries=ctranslate2", "--collect-submodules=ctranslate2"),
    "tokenizers": ("--collect-binaries=tokenizers",),
    "onnxruntime": ("--collect-binaries=onnxruntime", "--collect-data=onnxruntime"),
}


def _version_tuple() -> tuple[int, int, int, int]:
    parts = [int(chunk) for chunk in __version__.split(".")[:3] if chunk.isdigit()]
    parts += [0] * (4 - len(parts))
    return (parts[0], parts[1], parts[2], 0)


def write_version_file(build_dir: Path) -> Path:
    """Write the VERSIONINFO resource so the .exe has proper file properties."""

    build_dir.mkdir(parents=True, exist_ok=True)
    target = build_dir / "version_info.txt"
    numbers = _version_tuple()
    target.write_text(
        f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={numbers},
    prodvers={numbers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [StringStruct('CompanyName', {branding.PUBLISHER!r}),
         StringStruct('FileDescription', {branding.APP_NAME!r}),
         StringStruct('FileVersion', {__version__!r}),
         StringStruct('InternalName', {BUNDLE_NAME!r}),
         StringStruct('LegalCopyright', 'MIT licensed'),
         StringStruct('OriginalFilename', {BUNDLE_NAME + '.exe'!r}),
         StringStruct('ProductName', {branding.APP_NAME!r}),
         StringStruct('ProductVersion', {__version__!r})])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""",
        encoding="utf-8",
    )
    return target


def _is_installed(distribution: str) -> bool:
    try:
        metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return False
    return True


def build_command(args: argparse.Namespace, build_dir: Path) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        f"--name={BUNDLE_NAME}",
        f"--{args.mode}",
        "--noconfirm",
        f"--paths={SRC_DIR}",
        f"--specpath={build_dir}",
        "--console" if args.console else "--windowed",
        "--collect-submodules=jp2subs",
    ]

    icon = PROJECT_ROOT / "assets" / ("icon.icns" if platform.system() == "Darwin" else "icon.ico")
    if icon.exists():
        command.append(f"--icon={icon}")
    if platform.system() == "Windows":
        command.append(f"--version-file={write_version_file(build_dir)}")

    command += [f"--exclude-module={name}" for name in EXCLUDED_MODULES]
    for package, options in REQUIRED.items():
        if not importlib.util.find_spec(package):
            raise SystemExit(f"{package} is not installed. Run 'uv sync --extra gui --extra asr --group build' first.")
        command += options
    for package, options in OPTIONAL.items():
        if importlib.util.find_spec(package):
            command += options
        else:
            print(f"  WARNING: {package} is missing, so the bundle will not run faster-whisper models")

    # The bug report reads the versions of these from their metadata.
    command += [f"--copy-metadata={name}" for name in diagnostics.PACKAGES if _is_installed(name)]
    command.append(str(SRC_DIR / "jp2subs" / "gui" / "__main__.py"))
    return command


#: Installed where the app is built, but not part of what is handed out.
NOT_INCLUDED = {
    "altgraph", "av", "iniconfig", "macholib", "pefile", "pluggy", "pyinstaller-hooks-contrib",
    "pytest", "pywin32-ctypes", "ruff", "setuptools",
}  # fmt: skip


def copy_licenses(target: Path) -> int:
    """Put the licence texts of everything in the bundle next to it. Returns how many packages that is."""

    # Texts that some packages, Qt among them, refer to without bringing them.
    shutil.copytree(PROJECT_ROOT / "installer" / "licenses", target)
    wanted = ("licen", "copying", "notice", "legal", "authors")
    count = 0
    for package in metadata.distributions():
        name = package.metadata["Name"].lower().replace("_", "-")
        if name in NOT_INCLUDED or name == "jp2subs":
            continue
        texts = [file for file in package.files or [] if any(word in file.name.lower() for word in wanted)]
        texts = [file for file in texts if file.suffix not in (".py", ".pyc", ".pyi")]
        for number, file in enumerate(texts):
            source = Path(str(package.locate_file(file)))
            if source.is_file():
                folder = target / f"{name}-{package.version}"
                folder.mkdir(parents=True, exist_ok=True)
                place = folder / file.name
                shutil.copyfile(source, place if not place.exists() else folder / f"{number}-{file.name}")
        count += bool(texts)
    for source in (Path(sys.base_prefix) / "LICENSE.txt", Path(sys.base_prefix) / "LICENSE"):
        if source.is_file():
            shutil.copyfile(source, target / "python.txt")
            break
    return count


def build_environment() -> dict[str, str]:
    """PyInstaller fills gaps with libraries it finds on PATH, such as the OpenSSL
    of a Git that happens to be installed. Show it only Python and Windows."""

    environment = dict(os.environ)
    if platform.system() == "Windows":
        windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        environment["PATH"] = os.pathsep.join(str(item) for item in (sys.base_prefix, windows / "System32", windows))
    return environment


def self_test(output: Path) -> int:
    """Start the finished program and let it check that everything it needs is inside."""

    suffix = ".exe" if platform.system() == "Windows" else ""
    program = output / f"{BUNDLE_NAME}{suffix}" if output.is_dir() else output.with_name(BUNDLE_NAME + suffix)
    log = PROJECT_ROOT / "build" / "self-test.txt"
    log.unlink(missing_ok=True)
    environment = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "JP2SUBS_SELF_TEST_LOG": str(log)}
    if platform.system() == "Windows":
        # The part of Qt that people will use. Nothing is shown on the screen.
        environment["QT_QPA_PLATFORM"] = "windows"
    code = subprocess.run([str(program), "--self-test"], env=environment, timeout=300).returncode
    print(log.read_text(encoding="utf-8") if log.exists() else "The program wrote no report.")
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=f"Build the {branding.APP_NAME} executable")
    parser.add_argument("--mode", choices=["onefile", "onedir"], default="onedir")
    parser.add_argument("--console", action="store_true", help="Keep a console window (useful for debugging)")
    parser.add_argument("--clean", action="store_true", help="Remove build/ and dist/ first")
    parser.add_argument("--self-test", action="store_true", help="Start the result and check that it is complete")
    args = parser.parse_args()

    dist_dir = PROJECT_ROOT / "dist"
    build_dir = PROJECT_ROOT / "build"
    if args.clean:
        for directory in (dist_dir, build_dir):
            shutil.rmtree(directory, ignore_errors=True)

    command = build_command(args, build_dir)
    print(f"{branding.APP_NAME} {__version__} on {platform.system()} {platform.machine()}, Python {sys.version.split()[0]}")
    result = subprocess.run(command, cwd=PROJECT_ROOT, env=build_environment())
    if result.returncode != 0:
        print("ERROR: PyInstaller failed.")
        return result.returncode

    output = dist_dir / BUNDLE_NAME
    if output.is_dir():
        for name in UNUSED_FILES:
            path = output / "_internal" / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        for name in ("LICENSE", "THIRD-PARTY-NOTICES.md"):
            shutil.copyfile(PROJECT_ROOT / name, output / name)
        print(f"Licence texts of {copy_licenses(output / 'licenses')} packages")
        total = sum(item.stat().st_size for item in output.rglob("*") if item.is_file())
        print(f"Built {output} ({total / 1024**2:.0f} MB)")
    return self_test(output) if args.self_test else 0


if __name__ == "__main__":
    sys.exit(main())
