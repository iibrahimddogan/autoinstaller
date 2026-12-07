"""Data models for AutoInstaller."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Optional


class PackageType(str, Enum):
    ARCHIVE = "archive"
    APPIMAGE = "appimage"
    RPM = "rpm"
    DEB = "deb"
    BINARY = "binary"
    UNKNOWN = "unknown"


class InstallScope(str, Enum):
    SYSTEM = "system"  # /opt, /usr/local/bin, /usr/share/applications
    USER = "user"      # ~/.local/opt, ~/.local/bin, ~/.local/share/applications


@dataclass
class ExecutableCandidate:
    relative_path: str
    score: int
    kind: str  # "elf", "script", "desktop-ref"


@dataclass
class DesktopMetadata:
    name: Optional[str] = None
    comment: Optional[str] = None
    categories: str = "Utility;"
    startup_wm_class: Optional[str] = None
    mime_type: Optional[str] = None
    terminal: bool = False
    exec_hint: Optional[str] = None
    icon_hint: Optional[str] = None


@dataclass
class InspectionResult:
    source_path: Path
    package_type: PackageType
    staging_dir: Optional[Path]
    content_root: Optional[Path]
    suggested_name: str
    suggested_slug: str
    executables: list[ExecutableCandidate] = field(default_factory=list)
    selected_executable: Optional[str] = None
    icon_candidates: list[str] = field(default_factory=list)
    selected_icon: Optional[str] = None
    desktop_meta: DesktopMetadata = field(default_factory=DesktopMetadata)
    rpm_package_name: Optional[str] = None
    rpm_version: Optional[str] = None
    rpm_summary: Optional[str] = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class InstallOptions:
    app_name: str
    slug: str
    scope: InstallScope = InstallScope.SYSTEM
    executable_relpath: Optional[str] = None
    icon_relpath: Optional[str] = None
    custom_icon_path: Optional[Path] = None
    create_desktop_entry: bool = True
    create_symlink: bool = True
    categories: str = "Utility;"
    comment: Optional[str] = None
    terminal: bool = False


@dataclass
class InstalledApp:
    slug: str
    name: str
    package_type: str
    scope: str
    install_dir: Optional[str]
    executable_path: Optional[str]
    symlink_path: Optional[str]
    desktop_file: Optional[str]
    icon_path: Optional[str]
    source_file: str
    installed_at: str
    rpm_package_name: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "InstalledApp":
        return cls(
            slug=data["slug"],
            name=data["name"],
            package_type=data["package_type"],
            scope=data["scope"],
            install_dir=data.get("install_dir"),
            executable_path=data.get("executable_path"),
            symlink_path=data.get("symlink_path"),
            desktop_file=data.get("desktop_file"),
            icon_path=data.get("icon_path"),
            source_file=data.get("source_file", ""),
            installed_at=data.get("installed_at", ""),
            rpm_package_name=data.get("rpm_package_name"),
        )
