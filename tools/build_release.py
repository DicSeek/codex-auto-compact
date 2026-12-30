"""Build a Windows archive from an explicit list. Never include local monitor data."""
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "LICENSE", "README_双击启动.txt", "README.en.md",
    "Install_Desktop_Shortcut.bat", "Start_Auto_Compact.bat", "Start_Codex_CDP.bat",
    "Stop_Auto_Compact.bat", "auto_compact.ico", "auto_compact.py", "cdp_compact.py",
    "app_version.py", "app_server.py", "compact_policy.py", "rollout_events.py", "monitor_health.py", "native_config.py",
    "codex_launcher.py", "codex_profile.py", "control_panel.py", "install_shortcut.ps1", "uia_compact.ps1",
)
NAME = "Codex-Auto-Compact-Windows.zip"
INFO = "RELEASE.json"
CHECKS = "SHA256SUMS.txt"


def payload(name):
    path = ROOT / name
    if path.is_symlink() or path.resolve().parent != ROOT or not path.is_file():
        raise ValueError(f"Missing or redirected input: {name}")
    data = path.read_bytes()
    if not data:
        raise ValueError(f"Empty input: {name}")
    if path.suffix != ".ico":
        data = data.replace(b"\r\n", b"\n")
        if path.suffix in (".bat", ".ps1", ".txt"):
            data = data.replace(b"\n", b"\r\n")
    return data


def release_version():
    matches = re.findall(r'^VERSION = "(\d+\.\d+\.\d+)"$', payload("app_version.py").decode(), re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Expected one semantic version in app_version.py")
    return matches[0]


VERSION = release_version()
PORTABLE = f"Codex-Auto-Compact-v{VERSION}-Windows-x64-Portable.zip"


def validate_versions():
    if release_version() != VERSION:
        raise ValueError("Version changed while building")
    for name in ("README.md", "README.en.md", "README_双击启动.txt", "Portable.txt"):
        version = re.search(r"\bv(\d+\.\d+\.\d+)\b", payload(name).decode("utf-8-sig"))
        if not version or version[1] != VERSION:
            raise ValueError(f"{name} must identify v{VERSION} as the current version")


def revision():
    """Do not label a locally edited source tree as a release from HEAD."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, timeout=20, check=True).stdout.strip()

    if git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Commit source and test changes before packaging a release")
    git("ls-files", "--error-unmatch", "--", *FILES, "Portable.txt", "README.md", "tools/build_portable.py")
    return git("rev-parse", "--verify", "HEAD").decode("ascii")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def metadata(folder, commit, archives):
    hashes = {name: digest(folder / name) for name in archives}
    info = {"version": VERSION, "commit": commit, "sha256": hashes}
    sums = "".join(f"{hash_value}  {name}\n" for name, hash_value in hashes.items())
    return {INFO: (json.dumps(info, indent=2) + "\n").encode("ascii"), CHECKS: sums.encode("ascii")}


def verify_source(archive):
    with zipfile.ZipFile(archive) as bundle:
        if tuple(bundle.namelist()) != FILES or bundle.testzip() is not None:
            raise ValueError("Unexpected file list or CRC error")
        for name in FILES:
            if bundle.read(name) != payload(name):
                raise ValueError(f"Unexpected contents: {name}")


def main(output=ROOT / "dist", *, commit=None):
    validate_versions()
    if commit is None:
        commit = revision()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as work:
        archive = Path(work) / NAME
        with zipfile.ZipFile(archive, "w") as bundle:
            for name in FILES:
                # Fixed metadata keeps identical inputs independent of local mtimes and usernames.
                info = zipfile.ZipInfo(name)
                info.create_system = 0
                info.external_attr = 0x20
                bundle.writestr(info, payload(name), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        verify_source(archive)
        outputs = metadata(Path(work), commit, (NAME,))
        for name, content in outputs.items():
            (Path(work) / name).write_bytes(content)
        if revision() != commit:
            raise ValueError("Source revision changed during build")
        os.replace(archive, output / NAME)
        for name in outputs:
            os.replace(Path(work) / name, output / name)
        print(f"{len(FILES)} files verified · v{VERSION} · {commit} · SHA-256 {digest(output / NAME)}  {NAME}")


if __name__ == "__main__":
    main()
