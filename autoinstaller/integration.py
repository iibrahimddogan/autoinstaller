"""GNOME desktop integration: .desktop entry, MIME types, AppImage double-click, Nautilus script."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from autoinstaller import APP_ID, APP_NAME

SUPPORTED_MIME_TYPES = [
    "application/x-appimage",
    "application/vnd.appimage",
    "application/x-iso9660-appimage",
    "application/x-compressed-tar",
    "application/gzip",
    "application/x-xz-compressed-tar",
    "application/x-bzip-compressed-tar",
    "application/x-zstd-compressed-tar",
    "application/x-tar",
    "application/zip",
    "application/x-7z-compressed",
    "application/x-rpm",
    "application/vnd.debian.binary-package",
    "application/x-deb",
]

APPIMAGE_MIME_TYPES = [
    "application/x-appimage",
    "application/vnd.appimage",
    "application/x-iso9660-appimage",
]

DEB_MIME_TYPES = [
    "application/vnd.debian.binary-package",
    "application/x-deb",
]

APPIMAGE_MIME_XML = """<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="application/x-appimage">
    <comment>AppImage application bundle</comment>
    <glob pattern="*.AppImage"/>
    <glob pattern="*.appimage"/>
  </mime-type>
</mime-info>
"""


@dataclass
class IntegrationStatus:
    cli_installed: bool
    desktop_installed: bool
    nautilus_script_installed: bool
    appimage_default: bool
    deb_default: bool = False


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _cli_path() -> Path:
    return Path.home() / ".local" / "bin" / "autoinstaller"


def _desktop_path() -> Path:
    return Path.home() / ".local" / "share" / "applications" / f"{APP_ID}.desktop"


def _icon_path() -> Path:
    return Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"


def _mime_xml_path() -> Path:
    return Path.home() / ".local" / "share" / "mime" / "packages" / "autoinstaller-appimage.xml"


def _nautilus_script_path() -> Path:
    return Path.home() / ".local" / "share" / "nautilus" / "scripts" / "AutoInstaller ile Kur"


def install_cli_launcher() -> Path:
    cli_bin = _cli_path()
    cli_bin.parent.mkdir(parents=True, exist_ok=True)
    root = project_root()
    script = f"""#!/usr/bin/env bash
export PYTHONPATH="{root}${{PYTHONPATH:+:$PYTHONPATH}}"
exec "{sys.executable}" -m autoinstaller "$@"
"""
    cli_bin.write_text(script, encoding="utf-8")
    cli_bin.chmod(0o755)
    return cli_bin


def install_desktop_integration(
    *,
    set_appimage_default: bool = True,
    set_deb_default: bool = True,
    install_nautilus_script: bool = True,
) -> dict[str, str]:
    """Install CLI wrapper, desktop file, icon, MIME rules, Nautilus right-click script, and optional AppImage/DEB defaults."""
    cli_bin = install_cli_launcher()

    # Copy icon
    src_icon = project_root() / "assets" / "autoinstaller.svg"
    dst_icon = _icon_path()
    dst_icon.parent.mkdir(parents=True, exist_ok=True)
    if src_icon.exists():
        shutil.copy2(src_icon, dst_icon)

    # Write MIME XML for .AppImage
    mime_xml = _mime_xml_path()
    mime_xml.parent.mkdir(parents=True, exist_ok=True)
    mime_xml.write_text(APPIMAGE_MIME_XML, encoding="utf-8")
    if shutil.which("update-mime-database"):
        subprocess.run(
            ["update-mime-database", str(Path.home() / ".local" / "share" / "mime")],
            check=False,
        )

    # Write .desktop entry (adds to GNOME menu + right-click "Birlikte Aç")
    desktop_file = _desktop_path()
    desktop_file.parent.mkdir(parents=True, exist_ok=True)
    mime_str = ";".join(SUPPORTED_MIME_TYPES) + ";"
    desktop_content = f"""[Desktop Entry]
Type=Application
Version=1.0
Name={APP_NAME}
GenericName=Uygulama Kurucu
Comment=.tar.gz, .AppImage, .zip ve .rpm dosyalarını kolayca kurun
Exec="{cli_bin}" --gui %U
Icon={APP_ID}
Terminal=false
Categories=System;Utility;PackageManager;
MimeType={mime_str}
StartupNotify=true
StartupWMClass={APP_ID}
"""
    desktop_file.write_text(desktop_content, encoding="utf-8")
    desktop_file.chmod(0o644)

    if shutil.which("update-desktop-database"):
        subprocess.run(
            ["update-desktop-database", str(desktop_file.parent)],
            check=False,
        )
    if shutil.which("gtk-update-icon-cache"):
        subprocess.run(
            ["gtk-update-icon-cache", "-f", "-t", str(Path.home() / ".local" / "share" / "icons" / "hicolor")],
            check=False,
        )

    result = {
        "cli": str(cli_bin),
        "desktop": str(desktop_file),
        "icon": str(dst_icon),
    }

    if install_nautilus_script:
        nautilus_path = set_nautilus_script(True)
        if nautilus_path:
            result["nautilus_script"] = str(nautilus_path)

    if set_appimage_default:
        set_appimage_default_handler(True)

    if set_deb_default:
        set_deb_default_handler(True)

    return result


def set_nautilus_script(enabled: bool) -> Path | None:
    script_path = _nautilus_script_path()
    if not enabled:
        if script_path.exists():
            script_path.unlink()
        return None

    cli_bin = _cli_path()
    if not cli_bin.exists():
        install_cli_launcher()

    script_path.parent.mkdir(parents=True, exist_ok=True)
    content = f"""#!/usr/bin/env bash
# GNOME Files (Nautilus) sağ tık menüsü betiği
TARGET=""
if [ -n "$NAUTILUS_SCRIPT_SELECTED_FILE_PATHS" ]; then
    TARGET=$(printf '%s\\n' "$NAUTILUS_SCRIPT_SELECTED_FILE_PATHS" | head -n 1)
elif [ -n "$1" ]; then
    TARGET="$1"
fi

if [ -n "$TARGET" ]; then
    nohup "{cli_bin}" --gui "$TARGET" >/dev/null 2>&1 &
else
    nohup "{cli_bin}" --gui >/dev/null 2>&1 &
fi
"""
    script_path.write_text(content, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def is_appimage_default_handler() -> bool:
    if not shutil.which("xdg-mime"):
        return False
    res = subprocess.run(
        ["xdg-mime", "query", "default", "application/x-appimage"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0 and res.stdout.strip() == f"{APP_ID}.desktop"


def set_appimage_default_handler(enabled: bool) -> bool:
    if not shutil.which("xdg-mime"):
        return False
    if enabled:
        res = subprocess.run(
            ["xdg-mime", "default", f"{APP_ID}.desktop", *APPIMAGE_MIME_TYPES],
            check=False,
        )
        return res.returncode == 0
    # Remove our handler from mimeapps.list for AppImage types
    mimeapps = Path.home() / ".config" / "mimeapps.list"
    if mimeapps.exists():
        lines = mimeapps.read_text(encoding="utf-8").splitlines()
        new_lines = [
            ln for ln in lines
            if not (any(ln.startswith(f"{m}=") for m in APPIMAGE_MIME_TYPES) and f"{APP_ID}.desktop" in ln)
        ]
        mimeapps.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return True


def is_deb_default_handler() -> bool:
    if not shutil.which("xdg-mime"):
        return False
    res = subprocess.run(
        ["xdg-mime", "query", "default", "application/vnd.debian.binary-package"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0 and res.stdout.strip() == f"{APP_ID}.desktop"


def set_deb_default_handler(enabled: bool) -> bool:
    if not shutil.which("xdg-mime"):
        return False
    if enabled:
        res = subprocess.run(
            ["xdg-mime", "default", f"{APP_ID}.desktop", *DEB_MIME_TYPES],
            check=False,
        )
        return res.returncode == 0
    mimeapps = Path.home() / ".config" / "mimeapps.list"
    if mimeapps.exists():
        lines = mimeapps.read_text(encoding="utf-8").splitlines()
        new_lines = [
            ln for ln in lines
            if not (any(ln.startswith(f"{m}=") for m in DEB_MIME_TYPES) and f"{APP_ID}.desktop" in ln)
        ]
        mimeapps.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return True


def get_integration_status() -> IntegrationStatus:
    return IntegrationStatus(
        cli_installed=_cli_path().exists(),
        desktop_installed=_desktop_path().exists(),
        nautilus_script_installed=_nautilus_script_path().exists(),
        appimage_default=is_appimage_default_handler(),
        deb_default=is_deb_default_handler(),
    )
