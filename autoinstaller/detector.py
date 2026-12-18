"""Package type detection, safe extraction, and smart executable/icon discovery."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Optional

from autoinstaller.models import (
    DesktopMetadata,
    ExecutableCandidate,
    InspectionResult,
    PackageType,
)

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.bz2",
    ".tbz2",
    ".tar.zst",
    ".tzst",
    ".tar",
    ".zip",
    ".7z",
)

IGNORED_EXEC_NAMES = {
    "chrome-sandbox",
    "chrome_crashpad_handler",
    "crashpad_handler",
    "crashreporter",
    "minidump-analyzer",
    "pingsender",
    "plugin-container",
    "updater",
    "update",
    "uninstall",
    "uninstaller",
    "xdg-open",
    "xdg-mime",
    "xdg-email",
    "xdg-settings",
    "nacl_helper",
    "nacl_helper_bootstrap",
    "swiftshader",
    "v8_context_snapshot",
    "glxtest",
    "vaapitest",
    "precomplete",
}

IGNORED_DIRS = {
    "node_modules",
    "__pycache__",
    ".git",
    "locales",
    "locale",
    "doc",
    "docs",
    "man",
    "include",
    "pkgconfig",
}

VERSION_ARCH_PATTERN = re.compile(
    r"([\-_.]v?\d+(?:\.\d+)*.*|"
    r"[\-_](?:linux|x86_64|x64|amd64|aarch64|arm64|i386|i686|gnu|musl|portable|bin|release|stable|appimage).*)$",
    re.IGNORECASE,
)


class InspectionError(Exception):
    """Raised when a package cannot be inspected or safely extracted."""


def sanitize_slug(raw: str) -> str:
    """Convert any app name to a clean filesystem/CLI slug (e.g., 'visual-studio-code')."""
    slug = raw.strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", slug)
    slug = slug.strip("-._")
    return slug or "app"


def strip_known_extensions(filename: str) -> str:
    lower = filename.lower()
    for suffix in ARCHIVE_SUFFIXES + (".appimage", ".rpm", ".deb", ".sh", ".run", ".bin"):
        if lower.endswith(suffix):
            return filename[: -len(suffix)]
    return filename


def prettify_name(raw: str) -> str:
    """Turn a raw archive/folder name like 'firefox-132.0.1-linux-x86_64' into 'Firefox'."""
    base = strip_known_extensions(raw)
    cleaned = VERSION_ARCH_PATTERN.sub("", base).strip("-_. ")
    if not cleaned:
        cleaned = base
    parts = re.split(r"[\-_.\s]+", cleaned)
    titled = " ".join(p.capitalize() if p.islower() else p for p in parts if p)
    return titled or "Uygulama"


def _read_magic(path: Path, size: int = 16) -> bytes:
    try:
        with path.open("rb") as f:
            return f.read(size)
    except OSError:
        return b""


def is_elf_file(path: Path) -> bool:
    return _read_magic(path, 4) == b"\x7fELF"


def is_script_file(path: Path) -> bool:
    return _read_magic(path, 2) == b"#!"


def is_appimage_file(path: Path) -> bool:
    if path.name.lower().endswith(".appimage"):
        return True
    magic = _read_magic(path, 16)
    if magic[:4] == b"\x7fELF" and len(magic) >= 11 and magic[8:10] == b"AI" and magic[10] in (1, 2):
        return True
    return False


def detect_package_type(path: Path) -> PackageType:
    if not path.is_file():
        return PackageType.UNKNOWN
    lower = path.name.lower()
    if is_appimage_file(path):
        return PackageType.APPIMAGE
    if lower.endswith(".rpm"):
        return PackageType.RPM
    if lower.endswith(".deb") or _read_magic(path, 8) == b"!<arch>\n":
        if lower.endswith(".deb"):
            return PackageType.DEB
    for suffix in ARCHIVE_SUFFIXES:
        if lower.endswith(suffix):
            return PackageType.ARCHIVE
    if is_elf_file(path) or is_script_file(path) or lower.endswith((".sh", ".run", ".bin")):
        return PackageType.BINARY
    return PackageType.UNKNOWN


def _validate_member_path(member: str) -> None:
    """Prevent Zip Slip / Tar Slip path traversal attacks."""
    if not member:
        return
    normalized = member.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise InspectionError(f"Güvenli olmayan arşiv yolu tespit edildi: {member}")
    parts = Path(normalized).parts
    if ".." in parts:
        raise InspectionError(f"Güvenli olmayan arşiv yolu tespit edildi: {member}")


def _extract_archive(archive_path: Path, dest_dir: Path) -> None:
    lower = archive_path.name.lower()

    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                _validate_member_path(info.filename)
            zf.extractall(dest_dir)
            # Restore Unix permission bits preserved inside zip
            for info in zf.infolist():
                unix_mode = info.external_attr >> 16
                if unix_mode:
                    target = dest_dir / info.filename
                    if target.exists() and not target.is_symlink():
                        try:
                            os.chmod(target, stat.S_IMODE(unix_mode))
                        except OSError:
                            pass
        return

    if lower.endswith(".7z"):
        if not shutil.which("7z"):
            raise InspectionError("7z kurulu değil, .7z arşivi açılamadı.")
        listing = subprocess.run(
            ["7z", "l", "-slt", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if listing.returncode != 0:
            raise InspectionError(f"7z arşivi okunamadı: {listing.stderr.strip()}")
        for line in listing.stdout.splitlines():
            if line.startswith("Path = "):
                _validate_member_path(line[7:].strip())
        res = subprocess.run(
            ["7z", "x", "-y", f"-o{dest_dir}", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise InspectionError(f"7z açma hatası: {res.stderr.strip()}")
        return

    if lower.endswith((".tar.zst", ".tzst")):
        if not shutil.which("tar") or not shutil.which("zstd"):
            raise InspectionError("tar veya zstd kurulu değil.")
        lst = subprocess.run(
            ["tar", "--zstd", "-tf", str(archive_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if lst.returncode != 0:
            raise InspectionError(f"Arşiv okunamadı: {lst.stderr.strip()}")
        for member in lst.stdout.splitlines():
            _validate_member_path(member)
        res = subprocess.run(
            ["tar", "--zstd", "-xf", str(archive_path), "-C", str(dest_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise InspectionError(f"Arşiv açılamadı: {res.stderr.strip()}")
        return

    # Standard tar formats (.tar.gz, .tgz, .tar.xz, .txz, .tar.bz2, .tbz2, .tar)
    try:
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            for m in members:
                _validate_member_path(m.name)
                if m.issym() or m.islnk():
                    # Disallow symlinks escaping the extraction root
                    if m.linkname.startswith("/"):
                        raise InspectionError(
                            f"Arşiv içinde mutlak sembolik bağlantı engellendi: {m.name} -> {m.linkname}"
                        )
            try:
                tf.extractall(dest_dir, filter="data")
            except TypeError:
                tf.extractall(dest_dir)
    except tarfile.TarError as exc:
        raise InspectionError(f"Tar arşivi açılamadı: {exc}") from exc


def _unwrap_single_dir(root: Path) -> Path:
    """If an archive extracted into a single directory, return that directory."""
    entries = [p for p in root.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        return entries[0]
    return root


def _parse_desktop_file(path: Path) -> DesktopMetadata:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # preserve case
    try:
        parser.read(path, encoding="utf-8")
    except Exception:
        return DesktopMetadata()

    if "Desktop Entry" not in parser:
        return DesktopMetadata()
    sec = parser["Desktop Entry"]
    exec_val = sec.get("Exec", "").strip()
    exec_hint = None
    if exec_val:
        # Take first token (removing quotes)
        parts = re.findall(r'"([^"]+)"|\'([^\']+)\'|(\S+)', exec_val)
        if parts:
            first = next((g for g in parts[0] if g), None)
            if first:
                exec_hint = Path(first).name

    return DesktopMetadata(
        name=sec.get("Name") or None,
        comment=sec.get("Comment") or sec.get("GenericName") or None,
        categories=sec.get("Categories") or "Utility;",
        startup_wm_class=sec.get("StartupWMClass") or None,
        mime_type=sec.get("MimeType") or None,
        terminal=sec.get("Terminal", "false").lower() == "true",
        exec_hint=exec_hint,
        icon_hint=sec.get("Icon") or None,
    )


def _read_mozilla_application_ini(content_root: Path) -> DesktopMetadata:
    """Detect Mozilla/Firefox/Zen Browser metadata from application.ini."""
    for rel in ("application.ini", "browser/application.ini"):
        ini_path = content_root / rel
        if not ini_path.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(ini_path, encoding="utf-8")
        except Exception:
            continue
        if "App" in parser:
            app_sec = parser["App"]
            remoting = app_sec.get("RemotingName") or None
            name = app_sec.get("Name") or None
            return DesktopMetadata(
                name=name,
                categories="Network;WebBrowser;" if "browser" in str(content_root).lower() or (content_root / "browser").is_dir() else "Utility;",
                startup_wm_class=remoting or (name.lower() if name else None),
            )
    return DesktopMetadata()


def extract_asar_icons_and_meta(
    content_root: Path,
    out_dir: Path,
) -> tuple[DesktopMetadata, list[Path]]:
    """Read Electron resources/app.asar without external tools to extract package.json metadata and icons."""
    asar_path = content_root / "resources" / "app.asar"
    if not asar_path.is_file():
        return DesktopMetadata(), []

    meta = DesktopMetadata()
    extracted_icons: list[Path] = []
    try:
        with asar_path.open("rb") as f:
            head = f.read(16)
            if len(head) < 16:
                return meta, extracted_icons
            header_size = struct.unpack("<I", head[4:8])[0]
            json_size = struct.unpack("<I", head[12:16])[0]
            if json_size <= 0 or json_size > 32 * 1024 * 1024:
                return meta, extracted_icons
            header = json.loads(f.read(json_size).decode("utf-8"))
            data_offset = 8 + header_size

            # Read top-level package.json if present
            pkg_entry = header.get("files", {}).get("package.json")
            if isinstance(pkg_entry, dict) and "offset" in pkg_entry and "size" in pkg_entry:
                sz = int(pkg_entry["size"])
                if 0 < sz < 512 * 1024:
                    f.seek(data_offset + int(pkg_entry["offset"]))
                    pkg_json = json.loads(f.read(sz).decode("utf-8", errors="replace"))
                    meta.name = pkg_json.get("productName") or pkg_json.get("name") or None
                    meta.comment = pkg_json.get("description") or None
                    wm = pkg_json.get("name") or pkg_json.get("productName")
                    if wm:
                        meta.startup_wm_class = str(wm)

            # Find non-node_modules image files inside app.asar
            icon_entries: list[tuple[str, int, int]] = []

            def walk(node: dict, prefix: str = "", depth: int = 0) -> None:
                if depth > 5:
                    return
                for name, val in node.get("files", {}).items():
                    if not isinstance(val, dict):
                        continue
                    rel = f"{prefix}/{name}" if prefix else name
                    if "files" in val:
                        if name in ("node_modules", ".git", "locales", "locale"):
                            continue
                        walk(val, rel, depth + 1)
                    else:
                        low = name.lower()
                        if low.endswith((".png", ".svg", ".ico")) and "offset" in val and "size" in val:
                            sz = int(val["size"])
                            if 0 < sz <= 5 * 1024 * 1024:
                                icon_entries.append((rel, int(val["offset"]), sz))

            walk(header)

            if icon_entries:
                out_dir.mkdir(parents=True, exist_ok=True)
                for idx, (rel, off, sz) in enumerate(icon_entries[:20]):
                    safe_name = rel.replace("/", "_")
                    dst = out_dir / f"{idx:02d}_{safe_name}"
                    f.seek(data_offset + off)
                    dst.write_bytes(f.read(sz))
                    extracted_icons.append(dst)
    except Exception:
        pass
    return meta, extracted_icons


def _detect_startup_wm_class(
    content_root: Path,
    desktop_meta: DesktopMetadata,
    selected_exec: Optional[str],
    slug: str,
) -> str:
    """Determine the best StartupWMClass so GNOME Wayland/X11 matches running windows to their dock icon."""
    if desktop_meta.startup_wm_class:
        return desktop_meta.startup_wm_class
    moz = _read_mozilla_application_ini(content_root)
    if moz.startup_wm_class:
        return moz.startup_wm_class
    # Check unpacked Electron package.json
    for rel in ("resources/app/package.json", "package.json"):
        p = content_root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                wm = data.get("name") or data.get("productName")
                if wm:
                    return str(wm)
            except Exception:
                pass
    if selected_exec:
        stem = Path(selected_exec).stem
        if stem:
            return stem
    return slug


def _find_desktop_file(content_root: Path) -> Optional[Path]:
    best: Optional[tuple[int, Path]] = None
    for dirpath, dirnames, filenames in os.walk(content_root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        rel_depth = len(Path(dirpath).relative_to(content_root).parts)
        if rel_depth > 4:
            continue
        for fname in filenames:
            if fname.endswith(".desktop"):
                p = Path(dirpath) / fname
                score = 100 - rel_depth * 15
                if "uninstall" in fname.lower():
                    score -= 80
                try:
                    txt = p.read_text(encoding="utf-8", errors="replace").lower()
                    if "nodisplay=true" in txt:
                        score -= 80
                    if "startupwmclass=" in txt:
                        score += 15
                except OSError:
                    pass
                if best is None or score > best[0]:
                    best = (score, p)
    return best[1] if best else None


def _is_elf_shared_lib_only(path: Path) -> bool:
    name = path.name.lower()
    if ".so." in name or name.endswith(".so"):
        return True
    return False


def _find_executables(
    content_root: Path,
    slug_hint: str,
    exec_hint: Optional[str] = None,
    max_depth: int = 3,
) -> list[ExecutableCandidate]:
    candidates: list[ExecutableCandidate] = []
    slug_lower = slug_hint.lower()
    exec_hint_lower = exec_hint.lower() if exec_hint else None

    for dirpath, dirnames, filenames in os.walk(content_root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        rel_dir = Path(dirpath).relative_to(content_root)
        depth = len(rel_dir.parts)
        if depth > max_depth:
            continue

        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue

            fname_lower = fname.lower()
            stem_lower = fpath.stem.lower()
            if fname_lower in IGNORED_EXEC_NAMES or _is_elf_shared_lib_only(fpath):
                continue
            if fname_lower.endswith(
                (".txt", ".md", ".json", ".xml", ".png", ".svg", ".jpg", ".ico", ".pak", ".dat", ".asar", ".jar", ".dll", ".a", ".o", ".h", ".c", ".py", ".css", ".html", ".desktop", ".mo", ".po")
            ):
                continue

            is_elf = is_elf_file(fpath)
            is_script = is_script_file(fpath)
            if not is_elf and not is_script:
                continue

            mode = fpath.stat().st_mode
            is_exec_bit = bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
            if not is_exec_bit and not (is_elf or fname_lower.endswith(".sh")):
                continue

            score = 0
            kind = "elf" if is_elf else "script"

            if is_exec_bit:
                score += 20
            if is_elf:
                score += 15
            else:
                score += 10

            # Location preference: root or bin/
            if depth == 0:
                score += 35
            elif len(rel_dir.parts) == 1 and rel_dir.parts[0].lower() in ("bin", "usr"):
                score += 40
            elif rel_dir.parts[:2] == ("usr", "bin"):
                score += 38
            elif "lib" in [p.lower() for p in rel_dir.parts]:
                score -= 25
            else:
                score -= depth * 10

            # Name matching
            if exec_hint_lower and (fname_lower == exec_hint_lower or stem_lower == exec_hint_lower):
                score += 90
                kind = "desktop-ref"
            if fname_lower == slug_lower or stem_lower == slug_lower:
                score += 65
            elif slug_lower in fname_lower or fname_lower in slug_lower:
                score += 30
            if fname_lower.endswith("-bin") and slug_lower in fname_lower:
                score += 25

            # Penalize helper/test/cli secondary tools slightly when main launcher exists
            if any(bad in fname_lower for bad in ("helper", "daemon", "service", "crash", "sandbox", "test", "uninstall")):
                score -= 40

            rel_str = str(fpath.relative_to(content_root))
            candidates.append(ExecutableCandidate(relative_path=rel_str, score=score, kind=kind))

    candidates.sort(key=lambda c: (-c.score, len(c.relative_path), c.relative_path))
    return candidates


def get_image_dimensions(path: Path) -> Optional[tuple[int, int]]:
    """Read pixel (width, height) from PNG or ICO header without external dependencies."""
    try:
        with path.open("rb") as f:
            head = f.read(32)
    except OSError:
        return None

    # PNG: 8-byte signature + 4-byte IHDR length + 'IHDR' + 4-byte width + 4-byte height
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        if w > 0 and h > 0:
            return (w, h)

    # ICO: 0, 0, 1, 0, count, then directory entries (width, height bytes; 0 means 256)
    if len(head) >= 22 and head[:4] == b"\x00\x00\x01\x00":
        count = struct.unpack("<H", head[4:6])[0]
        if count >= 1:
            try:
                data = path.read_bytes()
                best = (0, 0)
                for i in range(min(count, 16)):
                    off = 6 + i * 16
                    if off + 2 <= len(data):
                        w = data[off] or 256
                        h = data[off + 1] or 256
                        if w * h > best[0] * best[1]:
                            best = (w, h)
                if best[0] > 0:
                    return best
            except OSError:
                pass
    return None


def describe_icon(path: Path, rel_label: Optional[str] = None) -> str:
    """Build a human-friendly icon label including resolution/format (e.g. 'default128.png (128×128)')."""
    label = rel_label or path.name
    lower = path.name.lower()
    if lower.endswith(".svg"):
        return f"{label} (SVG — Vektör)"
    dims = get_image_dimensions(path)
    if dims:
        return f"{label} ({dims[0]}×{dims[1]})"
    return label


def find_icons_in_dir(
    content_root: Path,
    slug_hint: str = "",
    icon_hint: Optional[str] = None,
) -> list[str]:
    """Find and rank icon candidates inside a directory, prioritizing SVG and highest-res square PNGs."""
    scored: list[tuple[int, int, str]] = []
    slug_lower = slug_hint.lower()
    icon_hint_lower = Path(icon_hint).stem.lower() if icon_hint else None

    for dirpath, dirnames, filenames in os.walk(content_root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        rel_dir = Path(dirpath).relative_to(content_root)
        depth = len(rel_dir.parts)
        if depth > 8:
            continue

        for fname in filenames:
            fpath = Path(dirpath) / fname
            if not fpath.is_file() and not (fpath.is_symlink() and fpath.exists()):
                continue
            lower = fname.lower()
            if not (lower.endswith((".svg", ".png", ".xpm", ".ico")) or fname == ".DirIcon"):
                continue

            score = 0
            pixel_max = 0
            rel_str = str(fpath.relative_to(content_root))
            rel_lower = rel_str.lower()
            stem_lower = fpath.stem.lower()

            if fname == ".DirIcon":
                score += 90

            if lower.endswith(".svg"):
                score += 120
                pixel_max = 1024
            elif lower.endswith(".png") or fname == ".DirIcon":
                score += 45
                dims = get_image_dimensions(fpath)
                if dims:
                    w, h = dims
                    pixel_max = max(w, h)
                    min_dim = min(w, h)
                    # Strong preference for high-resolution icons
                    if min_dim >= 512:
                        score += 110
                    elif min_dim >= 256:
                        score += 100
                    elif min_dim >= 128:
                        score += 85
                    elif min_dim >= 64:
                        score += 50
                    elif min_dim >= 48:
                        score += 20
                    elif min_dim >= 32:
                        score -= 20
                    else:
                        score -= 60
                    # Prefer square icons (app icons vs wide banners/screenshots)
                    ratio = max(w, h) / max(1, min_dim)
                    if ratio <= 1.15:
                        score += 20
                    elif ratio >= 1.8:
                        score -= 45
                else:
                    # Fallback to filename resolution hints
                    if any(sz in rel_lower for sz in ("512", "256", "scalable")):
                        score += 40
                    elif any(sz in rel_lower for sz in ("128", "192")):
                        score += 30
                    elif any(sz in rel_lower for sz in ("16x16", "22x22", "24x24", "16.png")):
                        score -= 40
            elif lower.endswith(".ico"):
                score += 20
                dims = get_image_dimensions(fpath)
                if dims:
                    pixel_max = max(dims)
                    if min(dims) >= 128:
                        score += 40
            else:
                score += 10

            if icon_hint_lower and stem_lower == icon_hint_lower:
                score += 75
            if slug_lower and slug_lower in stem_lower:
                score += 35
            if any(word in rel_lower for word in ("icon", "logo", "app", "default")):
                score += 12
            if any(
                bad in rel_lower
                for bad in (
                    "updater",
                    "uninstall",
                    "crash",
                    "tray",
                    "symbolic",
                    "badge",
                    "spinner",
                    "cursor",
                    "splash",
                    "banner",
                    "screenshot",
                    "preview",
                    "throbber",
                )
            ):
                score -= 120

            score -= depth * 2
            scored.append((score, pixel_max, rel_str))

    scored.sort(key=lambda item: (-item[0], -item[1], len(item[2]), item[2]))
    seen: set[str] = set()
    result: list[str] = []
    for _, _, rel in scored:
        if rel not in seen:
            seen.add(rel)
            result.append(rel)
    return result


def _find_icons(
    content_root: Path,
    slug_hint: str,
    icon_hint: Optional[str] = None,
) -> list[str]:
    return find_icons_in_dir(content_root, slug_hint=slug_hint, icon_hint=icon_hint)


def _inspect_appimage(
    source_path: Path,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InspectionResult:
    staging_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-appimage-"))
    warnings: list[str] = []

    fallback_name = prettify_name(source_path.name)
    fallback_slug = sanitize_slug(fallback_name)

    # Copy to staging and make executable so we can safely run --appimage-extract
    staged_appimage = staging_dir / source_path.name
    shutil.copy2(source_path, staged_appimage)
    staged_appimage.chmod(staged_appimage.stat().st_mode | 0o755)

    extract_work = staging_dir / "_extract"
    extract_work.mkdir()

    desktop_meta = DesktopMetadata()
    icons: list[str] = []
    selected_icon: Optional[str] = None

    if progress_cb:
        progress_cb("AppImage metadata ve simge çıkarılıyor...")

    try:
        res = subprocess.run(
            [str(staged_appimage), "--appimage-extract"],
            cwd=str(extract_work),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "APPIMAGE_SILENT_INSTALL": "1"},
        )
        squash_root = extract_work / "squashfs-root"
        if res.returncode == 0 and squash_root.is_dir():
            desktop_file = _find_desktop_file(squash_root)
            if desktop_file:
                desktop_meta = _parse_desktop_file(desktop_file)

            icon_rels = _find_icons(
                squash_root,
                sanitize_slug(desktop_meta.name or fallback_name),
                desktop_meta.icon_hint,
            )
            # Copy top icon(s) into staging_dir/icons/ so squashfs-root can be deleted
            icons_out = staging_dir / "_icons"
            icons_out.mkdir(exist_ok=True)
            for idx, rel in enumerate(icon_rels[:5]):
                src_icon = (squash_root / rel).resolve()
                if not src_icon.is_file():
                    continue
                ext = src_icon.suffix.lower()
                if not ext or ext not in (".svg", ".png", ".xpm", ".ico"):
                    # Sniff PNG/SVG for .DirIcon
                    head = _read_magic(src_icon, 16)
                    if head.startswith(b"\x89PNG"):
                        ext = ".png"
                    elif b"<svg" in head.lower() or b"<?xml" in head.lower():
                        ext = ".svg"
                    else:
                        ext = ".png"
                dst_name = f"icon_{idx}{ext}"
                dst_icon = icons_out / dst_name
                shutil.copy2(src_icon, dst_icon)
                icons.append(f"_icons/{dst_name}")
            if icons:
                selected_icon = icons[0]
        else:
            warnings.append("AppImage içinden simge/masaüstü bilgisi çıkarılamadı; varsayılan bilgiler kullanılacak.")
    except (subprocess.TimeoutExpired, OSError):
        warnings.append("AppImage metadata çıkarımı zaman aşımına uğradı; dosya adı temel alınacak.")
    finally:
        shutil.rmtree(extract_work, ignore_errors=True)

    suggested_name = desktop_meta.name or fallback_name
    suggested_slug = sanitize_slug(suggested_name)
    if not desktop_meta.startup_wm_class:
        desktop_meta.startup_wm_class = suggested_slug

    return InspectionResult(
        source_path=source_path,
        package_type=PackageType.APPIMAGE,
        staging_dir=staging_dir,
        content_root=staging_dir,
        suggested_name=suggested_name,
        suggested_slug=suggested_slug,
        executables=[ExecutableCandidate(relative_path=source_path.name, score=100, kind="elf")],
        selected_executable=source_path.name,
        icon_candidates=icons,
        selected_icon=selected_icon,
        desktop_meta=desktop_meta,
        warnings=warnings,
    )


def _inspect_rpm(source_path: Path) -> InspectionResult:
    name = prettify_name(source_path.name)
    slug = sanitize_slug(name)
    rpm_name = None
    rpm_ver = None
    rpm_summary = None
    warnings: list[str] = []

    if shutil.which("rpm"):
        res = subprocess.run(
            ["rpm", "-qp", "--queryformat", "%{NAME}\n%{VERSION}-%{RELEASE}\n%{SUMMARY}", str(source_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            lines = res.stdout.splitlines()
            if len(lines) >= 1 and lines[0].strip():
                rpm_name = lines[0].strip()
                name = rpm_name
                slug = sanitize_slug(rpm_name)
            if len(lines) >= 2:
                rpm_ver = lines[1].strip()
            if len(lines) >= 3:
                rpm_summary = lines[2].strip()
        else:
            warnings.append("RPM paket bilgileri okunamadı.")
    else:
        warnings.append("Bu sistemde `rpm` komutu bulunamadı.")

    return InspectionResult(
        source_path=source_path,
        package_type=PackageType.RPM,
        staging_dir=None,
        content_root=None,
        suggested_name=name,
        suggested_slug=slug,
        rpm_package_name=rpm_name,
        rpm_version=rpm_ver,
        rpm_summary=rpm_summary,
        desktop_meta=DesktopMetadata(name=name, comment=rpm_summary),
        warnings=warnings,
    )


def _unpack_ar_archive(deb_path: Path, out_dir: Path) -> dict[str, Path]:
    """Safely unpack a Debian .deb (standard `ar` archive) without external dependencies."""
    extracted: dict[str, Path] = {}
    with deb_path.open("rb") as f:
        magic = f.read(8)
        if magic != b"!<arch>\n":
            raise InspectionError(f"Geçerli bir .deb paketi değil: {deb_path.name}")

        while True:
            header = f.read(60)
            if not header:
                break
            if len(header) < 60 or header[58:60] != b"`\n":
                raise InspectionError("Bozuk .deb arşivi (ar başlığı geçersiz).")
            raw_name = header[0:16].decode("ascii", errors="replace").strip()
            if raw_name.endswith("/"):
                raw_name = raw_name[:-1]
            size_str = header[48:58].decode("ascii", errors="replace").strip()
            try:
                size = int(size_str)
            except ValueError as exc:
                raise InspectionError("Bozuk .deb arşivi (boyut okunamadı).") from exc

            data = f.read(size)
            if len(data) != size:
                raise InspectionError("Bozuk .deb arşivi (eksik veri).")
            if size % 2 == 1:
                f.read(1)  # ar entries are 2-byte aligned

            safe_name = Path(raw_name).name
            if not safe_name or safe_name in (".", ".."):
                continue
            dest = out_dir / safe_name
            dest.write_bytes(data)
            extracted[safe_name] = dest
    return extracted


def _extract_deb_tar(tar_path: Path, dest_dir: Path) -> None:
    """Safely extract control.tar.* or data.tar.* from a .deb, rewriting internal absolute symlinks."""
    lower = tar_path.name.lower()

    if lower.endswith((".zst", ".zstd")):
        if not shutil.which("tar") or not shutil.which("zstd"):
            raise InspectionError("Bu .deb paketi zstd sıkıştırması kullanıyor ancak `tar` veya `zstd` bulunamadı.")
        lst = subprocess.run(
            ["tar", "--zstd", "-tf", str(tar_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if lst.returncode != 0:
            raise InspectionError(f".deb veri arşivi okunamadı: {lst.stderr.strip()}")
        for member in lst.stdout.splitlines():
            clean_m = member[2:] if member.startswith("./") else member
            if clean_m:
                _validate_member_path(clean_m)
        res = subprocess.run(
            ["tar", "--zstd", "-xf", str(tar_path), "-C", str(dest_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise InspectionError(f".deb veri arşivi açılamadı: {res.stderr.strip()}")
        # Sanitize any absolute symlinks pointing inside the extracted root
        for dirpath, _dirnames, filenames in os.walk(dest_dir):
            for fname in filenames:
                p = Path(dirpath) / fname
                if p.is_symlink():
                    link = os.readlink(p)
                    if link.startswith("/"):
                        rel_target = (dest_dir / link.lstrip("/"))
                        if rel_target.exists() or rel_target.is_symlink():
                            p.unlink()
                            p.symlink_to(os.path.relpath(rel_target, p.parent))
                        else:
                            p.unlink()
        return

    # Standard tar formats (.tar.gz, .tar.xz, .tar.bz2, .tar)
    deferred_symlinks: list[tuple[Path, str]] = []
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            for m in tf.getmembers():
                clean_name = m.name[2:] if m.name.startswith("./") else m.name
                if not clean_name or clean_name == ".":
                    continue
                _validate_member_path(clean_name)
                target_path = dest_dir / clean_name

                if m.isdir():
                    target_path.mkdir(parents=True, exist_ok=True)
                elif m.issym():
                    if m.linkname.startswith("/"):
                        deferred_symlinks.append((target_path, m.linkname))
                    else:
                        # Ensure relative symlink stays inside dest_dir
                        resolved = (target_path.parent / m.linkname).resolve()
                        try:
                            resolved.relative_to(dest_dir.resolve())
                        except ValueError:
                            continue
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        if target_path.exists() or target_path.is_symlink():
                            target_path.unlink()
                        target_path.symlink_to(m.linkname)
                elif m.isfile():
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    src_f = tf.extractfile(m)
                    if src_f is not None:
                        with target_path.open("wb") as out_f:
                            shutil.copyfileobj(src_f, out_f)
                        try:
                            os.chmod(target_path, stat.S_IMODE(m.mode) or 0o644)
                        except OSError:
                            pass
    except tarfile.TarError as exc:
        raise InspectionError(f".deb iç arşivi açılamadı: {exc}") from exc

    # Resolve internal absolute symlinks (e.g. /usr/bin/app -> /opt/App/app) into relative symlinks
    for sym_path, abs_target in deferred_symlinks:
        candidate = dest_dir / abs_target.lstrip("/")
        if candidate.exists() or candidate.is_symlink():
            sym_path.parent.mkdir(parents=True, exist_ok=True)
            if sym_path.exists() or sym_path.is_symlink():
                sym_path.unlink()
            sym_path.symlink_to(os.path.relpath(candidate, sym_path.parent))


def _parse_deb_control(control_dir: Path) -> dict[str, str]:
    control_file = control_dir / "control"
    if not control_file.is_file():
        return {}
    fields: dict[str, str] = {}
    current_key: Optional[str] = None
    for line in control_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith((" ", "\t")) and current_key:
            fields[current_key] += "\n" + line.strip()
        elif ":" in line:
            k, v = line.split(":", 1)
            current_key = k.strip()
            fields[current_key] = v.strip()
    return fields


def _check_missing_shared_libs(exec_path: Path, bundle_root: Path) -> list[str]:
    """Use `ldd` to detect Debian shared libraries missing on this Fedora host."""
    if not exec_path.is_file() or not is_elf_file(exec_path) or not shutil.which("ldd"):
        return []
    bundled_libs: set[str] = set()
    for _dp, _dn, fns in os.walk(bundle_root):
        for fn in fns:
            if ".so" in fn:
                bundled_libs.add(fn)
    res = subprocess.run(["ldd", str(exec_path)], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return []
    missing: list[str] = []
    for line in res.stdout.splitlines():
        if "=> not found" in line:
            lib = line.strip().split()[0]
            if lib not in bundled_libs and lib not in missing:
                missing.append(lib)
    return missing


def _pick_deb_content_root(data_root: Path) -> Path:
    """Pick the cleanest payload directory inside an extracted .deb tree."""
    usr_lib = data_root / "usr" / "lib"
    has_usr_libs = usr_lib.is_dir() and any(usr_lib.rglob("*.so*"))

    usr_bin = data_root / "usr" / "bin"
    has_usr_bin_elf = usr_bin.is_dir() and any(
        p.is_file() and not p.is_symlink() and is_elf_file(p) for p in usr_bin.iterdir()
    )

    # Layout 1: /opt/<AppDir> (Discord, Chrome, Slack, Cursor, etc.)
    # Only unwrap if opt/<AppDir> actually contains a real executable and usr/bin doesn't hold the main binary.
    opt_dir = data_root / "opt"
    if opt_dir.is_dir() and not has_usr_libs and not has_usr_bin_elf:
        opt_entries = [p for p in opt_dir.iterdir() if p.is_dir()]
        if len(opt_entries) == 1:
            cand_execs = _find_executables(opt_entries[0], opt_entries[0].name, max_depth=3)
            if cand_execs:
                return opt_entries[0]

    # Layout 2: /usr/share/<app> self-contained bundle (VS Code, Electron apps)
    usr_share = data_root / "usr" / "share"
    if usr_share.is_dir() and not has_usr_libs and not has_usr_bin_elf and not opt_dir.is_dir():
        app_dirs = [
            p for p in usr_share.iterdir()
            if p.is_dir() and p.name not in ("applications", "icons", "pixmaps", "doc", "man", "mime", "appdata", "metainfo", "bash-completion", "zsh", "fish", "lintian", "menu")
        ]
        if len(app_dirs) == 1:
            cand_execs = _find_executables(app_dirs[0], app_dirs[0].name, max_depth=3)
            if cand_execs:
                return app_dirs[0]

    return data_root


def _inspect_deb(
    source_path: Path,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InspectionResult:
    staging_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-deb-"))
    ar_dir = staging_dir / "_ar"
    control_dir = staging_dir / "_control"
    data_dir = staging_dir / "_data"
    deb_icons_dir = staging_dir / "_deb_icons"
    asar_icons_dir = staging_dir / "_asar_icons"
    for d in (ar_dir, control_dir, data_dir):
        d.mkdir()

    try:
        if progress_cb:
            progress_cb(f".deb paketi açılıyor: {source_path.name}...")
        ar_members = _unpack_ar_archive(source_path, ar_dir)

        data_tar = next((p for name, p in ar_members.items() if name.startswith("data.tar")), None)
        if not data_tar:
            raise InspectionError(".deb paketi içinde data.tar.* bulunamadı.")
        control_tar = next((p for name, p in ar_members.items() if name.startswith("control.tar")), None)

        if control_tar:
            _extract_deb_tar(control_tar, control_dir)
        control_fields = _parse_deb_control(control_dir)

        if progress_cb:
            progress_cb(".deb dosyaları çıkarılıyor...")
        _extract_deb_tar(data_tar, data_dir)

        if progress_cb:
            progress_cb("Çalıştırılabilir dosya, .desktop ve simgeler analiz ediliyor...")

        # Prefer .desktop inside usr/share/applications first, then anywhere in data_dir
        apps_dir = data_dir / "usr" / "share" / "applications"
        desktop_file = _find_desktop_file(apps_dir) if apps_dir.is_dir() else None
        if not desktop_file:
            desktop_file = _find_desktop_file(data_dir)
        desktop_meta = _parse_desktop_file(desktop_file) if desktop_file else DesktopMetadata()

        content_root = _pick_deb_content_root(data_dir)
        moz_meta = _read_mozilla_application_ini(content_root)
        asar_meta, asar_extracted = extract_asar_icons_and_meta(content_root, asar_icons_dir)

        pkg_name = control_fields.get("Package")
        desc_first_line = control_fields.get("Description", "").splitlines()[0].strip() if control_fields.get("Description") else None

        if not desktop_meta.name:
            desktop_meta.name = moz_meta.name or asar_meta.name or (prettify_name(pkg_name) if pkg_name else None)
        if not desktop_meta.comment:
            desktop_meta.comment = asar_meta.comment or desc_first_line
        if desktop_meta.categories == "Utility;" and moz_meta.categories != "Utility;":
            desktop_meta.categories = moz_meta.categories
        if not desktop_meta.startup_wm_class:
            desktop_meta.startup_wm_class = moz_meta.startup_wm_class or asar_meta.startup_wm_class

        suggested_name = desktop_meta.name or prettify_name(source_path.name)
        suggested_slug = sanitize_slug(pkg_name or suggested_name)

        executables = _find_executables(content_root, suggested_slug, desktop_meta.exec_hint, max_depth=4)
        selected_exec = executables[0].relative_path if executables else None

        if not desktop_meta.startup_wm_class:
            desktop_meta.startup_wm_class = _detect_startup_wm_class(
                content_root, desktop_meta, selected_exec, suggested_slug
            )

        # Gather icons from content_root, full data_dir (usr/share/icons, pixmaps), and app.asar
        all_data_icons = find_icons_in_dir(data_dir, slug_hint=suggested_slug, icon_hint=desktop_meta.icon_hint)
        icons: list[str] = []
        deb_icons_dir.mkdir(exist_ok=True)
        for idx, rel in enumerate(all_data_icons[:25]):
            full = (data_dir / rel).resolve()
            if not full.is_file():
                continue
            try:
                rel_in_content = str(full.relative_to(content_root.resolve()))
                if rel_in_content not in icons:
                    icons.append(rel_in_content)
            except ValueError:
                # Icon lives outside narrowed content_root (e.g. usr/share/icons/...) -> stage it
                ext = full.suffix.lower() or ".png"
                dst = deb_icons_dir / f"{idx:02d}_{full.stem}{ext}"
                shutil.copy2(full, dst)
                rel_to_root = os.path.relpath(dst, content_root)
                if rel_to_root not in icons:
                    icons.append(rel_to_root)

        if asar_extracted:
            asar_ranked = find_icons_in_dir(asar_icons_dir, slug_hint=suggested_slug, icon_hint=desktop_meta.icon_hint)
            for rel in asar_ranked:
                full = asar_icons_dir / rel
                rel_to_root = os.path.relpath(full, content_root)
                if rel_to_root not in icons:
                    icons.append(rel_to_root)

        selected_icon = icons[0] if icons else None

        warnings: list[str] = [
            "Bu bir Debian/Ubuntu (.deb) paketidir. Fedora sistem paketlerini bozmamak için /opt içine izole edilerek kurulacaktır."
        ]
        if not executables:
            warnings.append("Paket içinde otomatik çalıştırılabilir dosya bulunamadı.")
        elif selected_exec:
            missing_libs = _check_missing_shared_libs(content_root / selected_exec, content_root)
            if missing_libs:
                preview = ", ".join(missing_libs[:5])
                extra = f" (+{len(missing_libs) - 5} daha)" if len(missing_libs) > 5 else ""
                warnings.append(
                    f"Eksik paylaşılan kütüphaneler tespit edildi: {preview}{extra}. "
                    "Uygulama açılmazsa karşılık gelen Fedora paketlerini `dnf` ile kurmanız gerekebilir."
                )

        return InspectionResult(
            source_path=source_path,
            package_type=PackageType.DEB,
            staging_dir=staging_dir,
            content_root=content_root,
            suggested_name=suggested_name,
            suggested_slug=suggested_slug,
            executables=executables,
            selected_executable=selected_exec,
            icon_candidates=icons,
            selected_icon=selected_icon,
            desktop_meta=desktop_meta,
            warnings=warnings,
        )
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def _inspect_binary(source_path: Path) -> InspectionResult:
    staging_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-bin-"))
    target = staging_dir / source_path.name
    shutil.copy2(source_path, target)
    target.chmod(target.stat().st_mode | 0o755)

    name = prettify_name(source_path.name)
    slug = sanitize_slug(name)
    kind = "elf" if is_elf_file(target) else "script"

    return InspectionResult(
        source_path=source_path,
        package_type=PackageType.BINARY,
        staging_dir=staging_dir,
        content_root=staging_dir,
        suggested_name=name,
        suggested_slug=slug,
        executables=[ExecutableCandidate(relative_path=source_path.name, score=100, kind=kind)],
        selected_executable=source_path.name,
        desktop_meta=DesktopMetadata(name=name, terminal=(kind == "script")),
    )


def inspect_package(
    source_path: Path,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InspectionResult:
    """Inspect a local package file (.tar.*, .zip, .7z, .AppImage, .rpm, or executable)."""
    source_path = Path(source_path).expanduser().resolve()
    if not source_path.exists():
        raise InspectionError(f"Dosya bulunamadı: {source_path}")
    if not source_path.is_file():
        raise InspectionError(f"Bir dosya seçilmelidir (klasör değil): {source_path}")

    pkg_type = detect_package_type(source_path)
    if pkg_type == PackageType.UNKNOWN:
        raise InspectionError(
            f"Desteklenmeyen dosya türü: {source_path.name}\n"
            "Desteklenenler: .tar.gz, .tar.xz, .tar.bz2, .tar.zst, .zip, .7z, .AppImage, .rpm, .deb veya çalıştırılabilir dosyalar."
        )

    if pkg_type == PackageType.APPIMAGE:
        return _inspect_appimage(source_path, progress_cb=progress_cb)
    if pkg_type == PackageType.RPM:
        return _inspect_rpm(source_path)
    if pkg_type == PackageType.DEB:
        return _inspect_deb(source_path, progress_cb=progress_cb)
    if pkg_type == PackageType.BINARY:
        return _inspect_binary(source_path)

    # Archive extraction & deep inspection
    staging_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-extract-"))
    extract_dir = staging_dir / "_pkg"
    extract_dir.mkdir()
    try:
        if progress_cb:
            progress_cb(f"Arşiv açılıyor: {source_path.name}...")
        _extract_archive(source_path, extract_dir)
        content_root = _unwrap_single_dir(extract_dir)

        if progress_cb:
            progress_cb("Çalıştırılabilir dosya ve simgeler analiz ediliyor...")

        desktop_file = _find_desktop_file(content_root)
        desktop_meta = _parse_desktop_file(desktop_file) if desktop_file else DesktopMetadata()

        # Enrich metadata from Mozilla application.ini or Electron resources/app.asar
        moz_meta = _read_mozilla_application_ini(content_root)
        asar_icons_dir = staging_dir / "_asar_icons"
        asar_meta, asar_extracted = extract_asar_icons_and_meta(content_root, asar_icons_dir)

        if not desktop_meta.name:
            desktop_meta.name = moz_meta.name or asar_meta.name
        if not desktop_meta.comment:
            desktop_meta.comment = asar_meta.comment
        if desktop_meta.categories == "Utility;" and moz_meta.categories != "Utility;":
            desktop_meta.categories = moz_meta.categories
        if not desktop_meta.startup_wm_class:
            desktop_meta.startup_wm_class = moz_meta.startup_wm_class or asar_meta.startup_wm_class

        raw_name_source = content_root.name if content_root != extract_dir else source_path.name
        suggested_name = desktop_meta.name or prettify_name(raw_name_source)
        suggested_slug = sanitize_slug(suggested_name)

        executables = _find_executables(content_root, suggested_slug, desktop_meta.exec_hint)
        selected_exec = executables[0].relative_path if executables else None

        if not desktop_meta.startup_wm_class:
            desktop_meta.startup_wm_class = _detect_startup_wm_class(
                content_root, desktop_meta, selected_exec, suggested_slug
            )

        icons = _find_icons(content_root, suggested_slug, desktop_meta.icon_hint)
        if asar_extracted:
            asar_ranked = find_icons_in_dir(asar_icons_dir, slug_hint=suggested_slug, icon_hint=desktop_meta.icon_hint)
            asar_rels: list[str] = []
            for rel in asar_ranked:
                full = asar_icons_dir / rel
                try:
                    rel_to_root = os.path.relpath(full, content_root)
                except ValueError:
                    rel_to_root = str(full)
                if rel_to_root not in icons:
                    asar_rels.append(rel_to_root)
            # Prefer high-res PNG/SVG from app.asar over Windows .ico/.xpm files on disk
            has_good_disk_icon = any(p.lower().endswith((".svg", ".png")) for p in icons)
            if not has_good_disk_icon:
                icons = asar_rels + icons
            else:
                icons.extend(asar_rels)
        selected_icon = icons[0] if icons else None

        warnings: list[str] = []
        if not executables:
            warnings.append(
                "Arşiv içinde otomatik çalıştırılabilir dosya bulunamadı. "
                "Yine de dosyalar hedef klasöre (/opt veya ~/.local/opt) kopyalanabilir."
            )

        return InspectionResult(
            source_path=source_path,
            package_type=PackageType.ARCHIVE,
            staging_dir=staging_dir,
            content_root=content_root,
            suggested_name=suggested_name,
            suggested_slug=suggested_slug,
            executables=executables,
            selected_executable=selected_exec,
            icon_candidates=icons,
            selected_icon=selected_icon,
            desktop_meta=desktop_meta,
            warnings=warnings,
        )
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def cleanup_inspection(inspection: Optional[InspectionResult]) -> None:
    if inspection and inspection.staging_dir and inspection.staging_dir.exists():
        shutil.rmtree(inspection.staging_dir, ignore_errors=True)
