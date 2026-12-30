"""Verify local release contents, aliases and source revision without opening a live profile."""
import argparse
import os
import tempfile
import zipfile
from pathlib import Path

if __package__:
    from . import build_release as source
else:
    import build_release as source


def check_metadata(folder, commit, names):
    for name, expected in source.metadata(folder, commit, names).items():
        if (folder / name).read_bytes() != expected:
            raise ValueError(f"Wrong checksum or revision in {folder / name}")


def verify_portable(path, installed=None):
    required = {"_internal/_tkinter.pyd", "_internal/_sqlite3.pyd", "_internal/_tcl_data/init.tcl",
                "_internal/_tk_data/tk.tcl", "Python-LICENSE.txt", "PyInstaller-COPYING.txt",
                "CodexAutoCompact.exe", "auto_compact.ico", "Portable.txt", "uia_compact.ps1", "LICENSE"}
    with zipfile.ZipFile(path) as bundle:
        names = bundle.namelist()
        if len(names) != len(set(names)) or not required.issubset(names) or bundle.testzip() is not None:
            raise ValueError("Portable manifest or CRC mismatch")
        for name in names:
            if (name not in required and not name.startswith("_internal/")) or ".." in name.split("/") or "\\" in name:
                raise ValueError(f"Unexpected portable path: {name}")
            if name.lower().endswith((".log", ".lock", ".jsonl", ".sqlite", ".toml", "state.json", "panel_settings.json")):
                raise ValueError(f"Runtime file in archive: {name}")
            if (name in ("auto_compact.ico", "Portable.txt", "uia_compact.ps1", "LICENSE")
                    and bundle.read(name) != source.payload(name)):
                raise ValueError(f"Wrong portable file: {name}")
            if installed and (installed / name).read_bytes() != bundle.read(name):
                raise ValueError(f"Installed file does not match release: {name}")
        version = source.VERSION.encode("utf-16-le")
        if version not in bundle.read("CodexAutoCompact.exe"):
            raise ValueError("Wrong executable version resource")
    return len(names)


def verify(folder, commit, *, installed=None):
    check_metadata(folder, commit, (source.NAME, source.PORTABLE))
    source.verify_source(folder / source.NAME)
    if installed and (installed / "auto_compact.py").exists():
        verify_installed_sources(installed)
    return verify_portable(folder / source.PORTABLE, installed)


def verify_installed_sources(installed):
    """Mixed source/portable upgrades must leave every unpacked runtime file at the same revision."""
    for name in source.FILES:
        path = installed / name
        if not path.is_file() or path.is_symlink() or path.read_bytes() != source.payload(name):
            raise ValueError(f"Installed source does not match release: {name}")


def atomic_copy(path, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        staged = Path(tmp) / dest.name
        staged.write_bytes(path.read_bytes())
        if source.digest(staged) != source.digest(path):
            raise ValueError(f"Copy failed: {dest.name}")
        os.replace(staged, dest)


def mirror(folder, dest, commit):
    """Publish only archives and their manifests. Never replace a running installation here."""
    target = dest / "dist" / folder.name
    for name in (source.NAME, source.PORTABLE, source.INFO, source.CHECKS):
        atomic_copy(folder / name, target / name)
    verify(target, commit)
    atomic_copy(target / source.NAME, dest / "Codex自动压缩_Windows.zip")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--source-only", action="store_true")
    mode.add_argument("--mirror", type=Path, help="Copy verified archives and the Chinese source alias into this folder")
    mode.add_argument("--installed", type=Path, help="Compare an installed portable copy and mirrored downloads")
    args = ap.parse_args()
    source.validate_versions()
    commit = source.revision()
    dist = source.ROOT / "dist"
    check_metadata(dist, commit, (source.NAME,))
    source.verify_source(dist / source.NAME)
    print(f"v{source.VERSION} · {commit} · {len(source.FILES)} source files match")
    if args.source_only:
        return
    folder = dist / ("v" + source.VERSION)
    count = verify(folder, commit)
    if source.digest(folder / source.NAME) != source.digest(dist / source.NAME):
        raise ValueError("Stale dist source alias")
    if args.mirror:
        mirror(folder, args.mirror, commit)
    root = args.mirror or args.installed
    if root:
        verify(root / "dist" / folder.name, commit, installed=args.installed)
        if source.digest(root / "Codex自动压缩_Windows.zip") != source.digest(folder / source.NAME):
            raise ValueError("Stale Chinese source alias")
        for name in (source.NAME, source.PORTABLE, source.INFO, source.CHECKS):
            if source.digest(root / "dist" / folder.name / name) != source.digest(folder / name):
                raise ValueError(f"Stale mirrored file: {name}")
    print(f"{count} portable files verified · release aliases match")


if __name__ == "__main__":
    main()
