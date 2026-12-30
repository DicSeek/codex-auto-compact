"""Build a Windows archive from an explicit list. Never include local monitor data."""
import hashlib
import os
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "LICENSE", "README_双击启动.txt", "README.en.md",
    "Install_Desktop_Shortcut.bat", "Start_Auto_Compact.bat", "Start_Codex_CDP.bat",
    "Stop_Auto_Compact.bat", "auto_compact.ico", "auto_compact.py", "cdp_compact.py",
    "app_server.py", "compact_policy.py", "monitor_health.py", "native_config.py",
    "codex_launcher.py", "codex_profile.py", "control_panel.py", "install_shortcut.ps1", "uia_compact.ps1",
)
NAME = "Codex-Auto-Compact-Windows.zip"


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


def main(output=ROOT / "dist"):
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
        with zipfile.ZipFile(archive) as bundle:
            if tuple(bundle.namelist()) != FILES or bundle.testzip() is not None:
                raise ValueError("Unexpected file list or CRC error")
            for name in FILES:
                if bundle.read(name) != payload(name):
                    raise ValueError(f"Unexpected contents: {name}")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksums = Path(work) / "SHA256SUMS.txt"
        checksums.write_bytes(f"{digest}  {NAME}\n".encode("ascii"))
        os.replace(archive, output / NAME)
        os.replace(checksums, output / checksums.name)
        print(f"{len(FILES)} files verified · SHA-256 {digest}  {NAME}")


if __name__ == "__main__":
    main()
