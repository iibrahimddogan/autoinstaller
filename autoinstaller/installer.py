"""Core install and uninstall engine for archives, AppImages, binaries, and RPMs."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from autoinstaller.detector import (
    _detect_startup_wm_class,
    extract_asar_icons_and_meta,
    find_icons_in_dir,
    get_image_dimensions,
    sanitize_slug,
)
from autoinstaller.models import (
    DesktopMetadata,
    InspectionResult,
    InstallOptions,
    InstallScope,
    InstalledApp,
    PackageType,
)
from autoinstaller.registry import AppRegistry


class InstallError(Exception):
    """Raised when installation or uninstallation fails."""


def _quote_desktop_exec(path: str) -> str:
    """Quote Exec path per Freedesktop Desktop Entry specification."""
    if any(ch in path for ch in (' ', '\t', '"', "'", '\\', '$', '`', ';', '&', '|', '(', ')')):
        escaped = path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
        return f'"{escaped}"'
    return path


def build_desktop_entry(
    *,
    name: str,
    exec_path: str,
    icon_value: Optional[str],
    categories: str = "Utility;",
    comment: Optional[str] = None,
    terminal: bool = False,
    startup_wm_class: Optional[str] = None,
    mime_type: Optional[str] = None,
) -> str:
    cats = categories.strip() if categories else "Utility;"
    if not cats.endswith(";"):
        cats += ";"
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        f"Name={name.strip()}",
    ]
    if comment:
        lines.append(f"Comment={comment.strip()}")
    quoted_exec = _quote_desktop_exec(exec_path)
    lines.append(f"TryExec={exec_path}")
    lines.append(f"Exec={quoted_exec} %U")
    if icon_value:
        lines.append(f"Icon={icon_value}")
    lines.append(f"Terminal={'true' if terminal else 'false'}")
    lines.append(f"Categories={cats}")
    if startup_wm_class:
        lines.append(f"StartupWMClass={startup_wm_class.strip()}")
    if mime_type:
        mt = mime_type.strip()
        if mt and not mt.endswith(";"):
            mt += ";"
        lines.append(f"MimeType={mt}")
    lines.append("X-Managed-By=AutoInstaller")
    return "\n".join(lines) + "\n"


def _choose_hicolor_bucket(icon_source: Optional[Path], icon_ext: Optional[str]) -> str:
    if icon_ext == ".svg":
        return "scalable"
    if icon_source and icon_source.is_file():
        dims = get_image_dimensions(icon_source)
        if dims:
            size = max(dims)
            for bucket in (512, 256, 128, 64, 48, 32, 16):
                if size >= bucket:
                    return f"{bucket}x{bucket}"
    return "256x256"


def _resolve_scope_paths(
    scope: InstallScope,
    slug: str,
    icon_ext: Optional[str],
    icon_source: Optional[Path] = None,
) -> dict[str, Path]:
    if scope == InstallScope.SYSTEM:
        opt_base = Path("/opt")
        bin_base = Path("/usr/local/bin")
        apps_base = Path("/usr/share/applications")
        icons_base = Path("/usr/share/icons/hicolor")
    else:
        home = Path.home()
        opt_base = home / ".local" / "opt"
        bin_base = home / ".local" / "bin"
        apps_base = home / ".local" / "share" / "applications"
        icons_base = home / ".local" / "share" / "icons" / "hicolor"

    paths: dict[str, Path] = {
        "install_dir": opt_base / slug,
        "symlink": bin_base / slug,
        "desktop": apps_base / f"autoinstaller-{slug}.desktop",
        "apps_base": apps_base,
        "icons_base": icons_base,
    }
    if icon_ext:
        icon_name = f"autoinstaller-{slug}{icon_ext}"
        bucket = _choose_hicolor_bucket(icon_source, icon_ext)
        paths["icon"] = icons_base / bucket / "apps" / icon_name
    return paths


def _run_privileged(action: str, spec: dict) -> None:
    helper = Path(__file__).resolve().parent / "privileged_helper.py"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
        json.dump(spec, tmp, ensure_ascii=False)
        spec_path = Path(tmp.name)

    try:
        # If already root (e.g. inside container/CI), run directly; otherwise pkexec
        if os.geteuid() == 0:
            cmd = [os.sys.executable, str(helper), action, str(spec_path)]
        else:
            if not shutil.which("pkexec"):
                raise InstallError("Sistem geneli kurulum için `pkexec` bulunamadı. Kullanıcı kurulumunu (~/.local/opt) seçebilirsiniz.")
            cmd = ["pkexec", os.sys.executable, str(helper), action, str(spec_path)]

        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip()
            if res.returncode in (126, 127) or "dismissed" in err.lower() or "not authorized" in err.lower():
                raise InstallError("Yetkilendirme iptal edildi.")
            raise InstallError(err or "Yönetici yetkili işlem başarısız oldu.")
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass


def _refresh_user_caches(apps_base: Path, icons_base: Path) -> None:
    if shutil.which("update-desktop-database") and apps_base.exists():
        subprocess.run(["update-desktop-database", str(apps_base)], check=False)
    if shutil.which("gtk-update-icon-cache") and icons_base.exists():
        subprocess.run(["gtk-update-icon-cache", "-f", "-t", str(icons_base)], check=False)


def _install_user_files(spec: dict) -> None:
    src_dir = Path(spec["source_dir"])
    install_dir = Path(spec["install_dir"])
    if install_dir.exists():
        shutil.rmtree(install_dir)
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, install_dir, symlinks=True)

    exec_path_str = spec.get("executable_path")
    if exec_path_str:
        ep = Path(exec_path_str)
        if ep.exists():
            ep.chmod(ep.stat().st_mode | 0o755)

    symlink_str = spec.get("symlink_path")
    if symlink_str and exec_path_str:
        sp = Path(symlink_str)
        sp.parent.mkdir(parents=True, exist_ok=True)
        if sp.exists() or sp.is_symlink():
            sp.unlink()
        sp.symlink_to(exec_path_str)

    icon_src = spec.get("icon_source")
    icon_dst = spec.get("icon_dest")
    if icon_src and icon_dst:
        idp = Path(icon_dst)
        idp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon_src, idp)

    desktop_dst = spec.get("desktop_dest")
    desktop_content = spec.get("desktop_content")
    if desktop_dst and desktop_content:
        dp = Path(desktop_dst)
        dp.parent.mkdir(parents=True, exist_ok=True)
        dp.write_text(desktop_content, encoding="utf-8")

    _refresh_user_caches(Path(spec["apps_base"]), Path(spec["icons_base"]))


def _prepare_clean_staging(inspection: InspectionResult, slug: str) -> tuple[Path, Optional[str], Optional[Path]]:
    """Return (dir_to_copy, exec_relpath_override, icon_source_path)."""
    assert inspection.content_root is not None
    if inspection.package_type == PackageType.APPIMAGE:
        # Place clean <slug>.AppImage inside its own folder (exclude temporary _icons folder from /opt)
        clean_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-stage-"))
        src_appimage = inspection.content_root / (inspection.selected_executable or inspection.source_path.name)
        target_name = f"{slug}.AppImage"
        shutil.copy2(src_appimage, clean_dir / target_name)
        (clean_dir / target_name).chmod(0o755)
        icon_src = None
        if inspection.selected_icon:
            candidate = inspection.content_root / inspection.selected_icon
            if candidate.is_file():
                icon_src = candidate
        return clean_dir, target_name, icon_src

    return inspection.content_root, None, None


def install_package(
    inspection: InspectionResult,
    options: InstallOptions,
    *,
    registry: Optional[AppRegistry] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InstalledApp:
    """Install the inspected package cleanly and register it for later management."""
    reg = registry or AppRegistry()
    slug = sanitize_slug(options.slug or options.app_name)
    app_name = options.app_name.strip() or inspection.suggested_name
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")

    # RPM packages go natively through dnf/rpm
    if inspection.package_type == PackageType.RPM:
        if progress_cb:
            progress_cb(f"RPM paketi kuruluyor: {inspection.source_path.name}...")
        _run_privileged("install_rpm", {"rpm_path": str(inspection.source_path)})
        installed = InstalledApp(
            slug=slug,
            name=app_name,
            package_type=PackageType.RPM.value,
            scope=InstallScope.SYSTEM.value,
            install_dir=None,
            executable_path=None,
            symlink_path=None,
            desktop_file=None,
            icon_path=None,
            source_file=str(inspection.source_path),
            installed_at=now_iso,
            rpm_package_name=inspection.rpm_package_name or slug,
        )
        reg.upsert(installed)
        return installed

    if not inspection.content_root or not inspection.content_root.exists():
        raise InstallError("Hazırlanan kurulum dosyaları bulunamadı.")

    temp_clean_dir: Optional[Path] = None
    try:
        src_dir, exec_override, appimage_icon_src = _prepare_clean_staging(inspection, slug)
        if src_dir != inspection.content_root:
            temp_clean_dir = src_dir

        exec_rel = exec_override or options.executable_relpath or inspection.selected_executable
        icon_rel = options.icon_relpath if options.icon_relpath is not None else inspection.selected_icon

        icon_source: Optional[Path] = None
        if options.custom_icon_path:
            custom_p = Path(options.custom_icon_path).expanduser().resolve()
            if custom_p.is_file():
                icon_source = custom_p
        elif inspection.package_type == PackageType.APPIMAGE:
            if options.icon_relpath:
                cand = inspection.content_root / options.icon_relpath
                icon_source = cand if cand.is_file() else appimage_icon_src
            else:
                icon_source = appimage_icon_src
        elif icon_rel:
            candidate = (inspection.content_root / icon_rel).resolve()
            if candidate.is_file():
                icon_source = candidate

        icon_ext = icon_source.suffix.lower() if icon_source else None
        if icon_ext not in (".svg", ".png", ".xpm", ".ico"):
            icon_ext = None
            icon_source = None

        paths = _resolve_scope_paths(options.scope, slug, icon_ext, icon_source=icon_source)
        install_dir = paths["install_dir"]
        exec_final = str(install_dir / exec_rel) if exec_rel else None
        symlink_final = str(paths["symlink"]) if (options.create_symlink and exec_final) else None

        icon_dest = str(paths["icon"]) if icon_source and "icon" in paths else None
        icon_desktop_value = f"autoinstaller-{slug}" if icon_dest else "application-x-executable"

        desktop_dest: Optional[str] = None
        desktop_content: Optional[str] = None
        if options.create_desktop_entry and exec_final:
            desktop_dest = str(paths["desktop"])
            wm_class = (
                inspection.desktop_meta.startup_wm_class
                or (Path(exec_rel).stem if exec_rel else None)
                or slug
            )
            desktop_content = build_desktop_entry(
                name=app_name,
                exec_path=exec_final,
                icon_value=icon_desktop_value,
                categories=options.categories or inspection.desktop_meta.categories,
                comment=options.comment or inspection.desktop_meta.comment,
                terminal=options.terminal,
                startup_wm_class=wm_class,
                mime_type=inspection.desktop_meta.mime_type,
            )

        spec = {
            "source_dir": str(src_dir),
            "install_dir": str(install_dir),
            "executable_path": exec_final,
            "symlink_path": symlink_final,
            "icon_source": str(icon_source) if icon_source else None,
            "icon_dest": icon_dest,
            "desktop_dest": desktop_dest,
            "desktop_content": desktop_content,
            "apps_base": str(paths["apps_base"]),
            "icons_base": str(paths["icons_base"]),
        }

        if options.scope == InstallScope.SYSTEM:
            if progress_cb:
                progress_cb(f"/opt/{slug} konumuna sistem kurulumu yapılıyor (yetki istenebilir)...")
            _run_privileged("install_files", spec)
        else:
            if progress_cb:
                progress_cb(f"~/.local/opt/{slug} konumuna kuruluyor...")
            _install_user_files(spec)

        installed = InstalledApp(
            slug=slug,
            name=app_name,
            package_type=inspection.package_type.value,
            scope=options.scope.value,
            install_dir=str(install_dir),
            executable_path=exec_final,
            symlink_path=symlink_final,
            desktop_file=desktop_dest,
            icon_path=icon_dest,
            source_file=str(inspection.source_path),
            installed_at=now_iso,
        )
        reg.upsert(installed)
        return installed
    finally:
        if temp_clean_dir and temp_clean_dir.exists():
            shutil.rmtree(temp_clean_dir, ignore_errors=True)


def uninstall_app(
    slug: str,
    *,
    registry: Optional[AppRegistry] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InstalledApp:
    """Cleanly remove an application previously installed with AutoInstaller."""
    reg = registry or AppRegistry()
    app = reg.get(slug)
    if not app:
        raise InstallError(f"Kayıtlı uygulama bulunamadı: {slug}")

    if app.package_type == PackageType.RPM.value:
        if progress_cb:
            progress_cb(f"RPM paketi kaldırılıyor: {app.rpm_package_name or app.slug}...")
        _run_privileged("uninstall_rpm", {"rpm_package_name": app.rpm_package_name or app.slug})
        reg.remove(slug)
        return app

    spec = {
        "install_dir": app.install_dir,
        "symlink_path": app.symlink_path,
        "desktop_file": app.desktop_file,
        "icon_path": app.icon_path,
    }

    if app.scope == InstallScope.SYSTEM.value:
        if progress_cb:
            progress_cb(f"{app.name} sistemden kaldırılıyor (yetki istenebilir)...")
        _run_privileged("uninstall_files", spec)
    else:
        if progress_cb:
            progress_cb(f"{app.name} kullanıcı klasöründen kaldırılıyor...")
        if app.install_dir and Path(app.install_dir).exists():
            shutil.rmtree(app.install_dir)
        for p_str in (app.symlink_path, app.desktop_file, app.icon_path):
            if p_str:
                p = Path(p_str)
                if p.exists() or p.is_symlink():
                    p.unlink()
        home = Path.home()
        _refresh_user_caches(
            home / ".local" / "share" / "applications",
            home / ".local" / "share" / "icons" / "hicolor",
        )

    reg.remove(slug)
    return app


def _patch_desktop_fields(desktop_path: Path, updates: dict[str, str]) -> None:
    if not desktop_path.is_file() or not updates:
        return
    lines = desktop_path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    new_lines = []
    for ln in lines:
        matched_key = next((k for k in updates if ln.startswith(f"{k}=")), None)
        if matched_key:
            new_lines.append(f"{matched_key}={updates[matched_key]}")
            seen.add(matched_key)
        else:
            new_lines.append(ln)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    desktop_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def update_app_icon(
    slug: str,
    icon_source: Optional[Path] = None,
    *,
    startup_wm_class: Optional[str] = None,
    registry: Optional[AppRegistry] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InstalledApp:
    """Replace the icon and/or StartupWMClass of an already-installed app and refresh desktop caches."""
    reg = registry or AppRegistry()
    app = reg.get(slug)
    if not app:
        raise InstallError(f"Kayıtlı uygulama bulunamadı: {slug}")

    scope = InstallScope(app.scope)
    src: Optional[Path] = None
    icon_dest: Optional[Path] = None
    icon_value: Optional[str] = None

    if icon_source is not None:
        src = Path(icon_source).expanduser().resolve()
        if not src.is_file():
            raise InstallError(f"Simge dosyası bulunamadı: {src}")
        icon_ext = src.suffix.lower()
        if icon_ext not in (".svg", ".png", ".xpm", ".ico"):
            raise InstallError(f"Desteklenmeyen simge formatı: {icon_ext} (.svg, .png, .ico veya .xpm seçin)")
        paths = _resolve_scope_paths(scope, app.slug, icon_ext, icon_source=src)
        icon_dest = paths["icon"]
        icon_value = f"autoinstaller-{app.slug}"
    else:
        paths = _resolve_scope_paths(scope, app.slug, None)

    if scope == InstallScope.SYSTEM:
        if progress_cb:
            progress_cb(f"{app.name} masaüstü bilgileri güncelleniyor (yetki istenebilir)...")
        _run_privileged(
            "update_icon",
            {
                "icon_source": str(src) if src else None,
                "icon_dest": str(icon_dest) if icon_dest else None,
                "old_icon_path": app.icon_path if src else None,
                "desktop_file": app.desktop_file,
                "icon_value": icon_value,
                "startup_wm_class": startup_wm_class,
            },
        )
    else:
        if progress_cb:
            progress_cb(f"{app.name} masaüstü bilgileri güncelleniyor...")
        if src and icon_dest:
            if app.icon_path:
                old_p = Path(app.icon_path)
                if old_p.exists() or old_p.is_symlink():
                    old_p.unlink()
            icon_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, icon_dest)

        if app.desktop_file:
            updates: dict[str, str] = {}
            if icon_value:
                updates["Icon"] = icon_value
            if startup_wm_class:
                updates["StartupWMClass"] = startup_wm_class
            _patch_desktop_fields(Path(app.desktop_file), updates)

        _refresh_user_caches(paths["apps_base"], paths["icons_base"])

    if icon_dest:
        app.icon_path = str(icon_dest)
    reg.upsert(app)
    return app


def repair_app_desktop(
    slug: str,
    *,
    force_icon_refresh: bool = False,
    registry: Optional[AppRegistry] = None,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> InstalledApp:
    """Re-detect StartupWMClass (and missing/ASAR icon) for an installed app so GNOME dock matches it."""
    reg = registry or AppRegistry()
    app = reg.get(slug)
    if not app:
        raise InstallError(f"Kayıtlı uygulama bulunamadı: {slug}")
    if not app.install_dir or not Path(app.install_dir).is_dir():
        raise InstallError(f"Kurulum klasörü bulunamadı: {app.install_dir}")

    root = Path(app.install_dir)
    asar_tmp: Optional[Path] = None
    try:
        asar_tmp = Path(tempfile.mkdtemp(prefix="autoinstaller-repair-"))
        asar_meta, asar_extracted = extract_asar_icons_and_meta(root, asar_tmp)
        exec_rel = None
        if app.executable_path:
            try:
                exec_rel = str(Path(app.executable_path).relative_to(root))
            except ValueError:
                exec_rel = Path(app.executable_path).name

        wm_class = _detect_startup_wm_class(root, asar_meta, exec_rel, app.slug)

        chosen_icon: Optional[Path] = None
        need_icon = force_icon_refresh or not app.icon_path or not Path(app.icon_path).is_file()
        if need_icon:
            disk_icons = find_icons_in_dir(root, slug_hint=app.slug)
            if disk_icons:
                chosen_icon = root / disk_icons[0]
            elif asar_extracted:
                asar_ranked = find_icons_in_dir(asar_tmp, slug_hint=app.slug)
                if asar_ranked:
                    chosen_icon = asar_tmp / asar_ranked[0]

        return update_app_icon(
            slug,
            icon_source=chosen_icon,
            startup_wm_class=wm_class,
            registry=reg,
            progress_cb=progress_cb,
        )
    finally:
        if asar_tmp and asar_tmp.exists():
            shutil.rmtree(asar_tmp, ignore_errors=True)
