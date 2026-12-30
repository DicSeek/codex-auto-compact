"""Build the source and portable Windows archives in a fresh, isolated staging directory."""
import os
import struct
import subprocess
import sys
import tempfile
import zipfile
from importlib.metadata import distribution
from pathlib import Path

import build_release as source

APP = "CodexAutoCompact"
VERSION = source.VERSION
ARCHIVE = source.PORTABLE
EXTRAS = ("LICENSE", "auto_compact.ico", "uia_compact.ps1", "Portable.txt")


def version_resource():
    version = tuple(map(int, VERSION.split("."))) + (0,)
    return f"""VSVersionInfo(ffi=FixedFileInfo(filevers={version}, prodvers={version}, mask=63,
        flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)), kids=[
    StringFileInfo([StringTable('040904B0', [
        StringStruct('FileDescription', 'Codex Auto Compact'), StringStruct('FileVersion', '{VERSION}'),
        StringStruct('ProductName', 'Codex Auto Compact'), StringStruct('ProductVersion', '{VERSION}'),
        StringStruct('OriginalFilename', '{APP}.exe')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])"""


def build(work):
    import tkinter

    # Some Windows venvs omit the base interpreter's Tcl search paths.
    env = os.environ.copy()
    for kind, version in (("tcl", tkinter.TclVersion), ("tk", tkinter.TkVersion)):
        library = Path(sys.base_prefix) / "tcl" / f"{kind}{version}"
        if library.is_dir():
            env[kind.upper() + "_LIBRARY"] = str(library)
    directory = work / "sources"
    directory.mkdir()
    for name in source.FILES:
        (directory / name).write_bytes(source.payload(name))
    info = work / "version.txt"
    info.write_text(version_resource(), encoding="ascii")
    subprocess.run([sys.executable, "-m", "PyInstaller", "--windowed", "--onedir", "--noupx",
                    "--workpath", str(work / "build"), "--distpath", str(work / "bin"), "--specpath", str(work),
                    "--name", APP, "--version-file", str(info), "--icon", str(directory / "auto_compact.ico"),
                    str(directory / "control_panel.py")], check=True, cwd=directory, env=env)
    base = work / "bin" / APP
    data = (base / (APP + ".exe")).read_bytes()
    pe = struct.unpack_from("<I", data, 60)[0]
    if data[pe:pe+6] != b"PE\x00\x00\x64\x86" or not (base / "_internal").is_dir():
        raise ValueError("Expected an x64 Windows executable with runtime")
    for name in EXTRAS:
        (base / name).write_bytes(source.payload(name))
    (base / "Python-LICENSE.txt").write_bytes((Path(sys.base_prefix) / "LICENSE.txt").read_bytes())
    package = distribution("pyinstaller")
    license_path = next(p for p in package.files if p.as_posix().endswith(".dist-info/licenses/COPYING.txt"))
    (base / "PyInstaller-COPYING.txt").write_bytes(package.locate_file(license_path).read_bytes())
    items = {}
    for path in sorted(base.rglob("*")):
        if path.is_symlink() or base not in path.resolve().parents:
            raise ValueError(f"Redirected file: {path.name}")
        if path.is_dir():
            continue
        name = path.relative_to(base).as_posix()
        if (path.suffix.lower() in (".log", ".lock", ".stop", ".show", ".jsonl", ".sqlite", ".toml")
                or path.name.endswith(("state.json", "panel_settings.json"))):
            raise ValueError(f"Unexpected monitor data: {name}")
        items[name] = path
    for component in ("_tkinter.pyd", "_tcl_data/init.tcl", "_tk_data/tk.tcl", "_sqlite3.pyd"):
        if "_internal/" + component not in items:
            raise ValueError(f"Missing runtime component: {component}")
    archive = work / ARCHIVE
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for name, path in items.items():
            bundle.write(path, name)
    with zipfile.ZipFile(archive) as bundle:
        if bundle.namelist() != list(items) or bundle.testzip():
            raise ValueError("ZIP manifest or CRC mismatch")
        for name, path in items.items():
            if bundle.read(name) != path.read_bytes():
                raise ValueError(f"Verification failed: {name}")
    for name in source.FILES:
        if (directory / name).read_bytes() != source.payload(name):
            raise ValueError(f"Changed during build: {name}")
    print(f"{len(items)} portable files verified")
    return archive


def main():
    if sys.platform != "win32":
        raise SystemExit("Build the portable archive on Windows x64")
    source.validate_versions()
    commit = source.revision()
    output = source.ROOT / "dist" / ("v" + VERSION)
    output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        work = Path(tmp)
        archive = build(work)
        source.main(work, commit=commit)
        outputs = source.metadata(work, commit, (source.NAME, archive.name))
        for name, content in outputs.items():
            (work / name).write_bytes(content)
        # Refresh the unversioned download alongside the versioned pair from the exact same ZIP.
        alias = output.parent
        stable = work / "stable"
        stable.mkdir()
        (stable / source.NAME).write_bytes((work / source.NAME).read_bytes())
        for name, content in source.metadata(stable, commit, (source.NAME,)).items():
            (stable / name).write_bytes(content)
        if source.revision() != commit:
            raise ValueError("Source revision changed during build")
        for item in (work / source.NAME, archive, work / source.INFO, work / source.CHECKS):
            os.replace(item, output / item.name)
        for name in (source.NAME, source.INFO, source.CHECKS):
            os.replace(stable / name, alias / name)
        print(f"SHA-256 {source.digest(output / ARCHIVE)}  {archive.name}")


if __name__ == "__main__":
    main()
