#!/usr/bin/env python3
"""Privileged helper executed via pkexec for system-wide (/opt) installs and uninstalls.

Every path is strictly validated against a fixed allowlist of system directories so this
script can never modify or delete arbitrary files outside its intended targets.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ALLOWED_PREFIXES = (
    Path("/opt"),
    Path("/usr/local/bin"),
    Path("/usr/share/applications"),
    Path("/usr/share/icons/hicolor"),
)


def _assert_safe_target(path_str: str, allowed_roots: tuple[Path, ...]) -> Path:
    raw = Path(path_str)
    if not raw.is_absolute():
        raise ValueError(f"Path must be absolute: {path_str}")
    if ".." in raw.parts:
        raise ValueError(f"Path traversal forbidden: {path_str}")
    # Do not resolve final symlink (we may be removing a symlink), resolve parent instead
    resolved_parent = raw.parent.resolve()
    full = resolved_parent / raw.name
    for root in allowed_roots:
        root_res = root.resolve()
        try:
            full.relative_to(root_res)
        except ValueError:
            continue
        if full == root_res:
            raise ValueError(f"Refusing to operate directly on root directory: {full}")
        return full
    raise ValueError(f"Path outside allowed prefixes: {path_str}")


def _set_world_readable(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        p_dir = Path(dirpath)
        try:
            os.chmod(p_dir, 0o755)
        except OSError:
            pass
        for fname in filenames:
            p_file = p_dir / fname
            if p_file.is_symlink():
                continue
            try:
                mode = stat.S_IMODE(p_file.stat().st_mode)
                # Ensure world readable; preserve execute bits if owner can execute
                new_mode = mode | 0o444
                if mode & 0o100:
                    new_mode |= 0o111
                os.chmod(p_file, new_mode)
            except OSError:
                pass


def _refresh_desktop_caches() -> None:
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", "/usr/share/applications"], check=False)
    if shutil.which("gtk-update-icon-cache"):
        subprocess.run(
            ["gtk-update-icon-cache", "-f", "-t", "/usr/share/icons/hicolor"],
            check=False,
        )


def handle_install_files(spec: dict) -> None:
    src_dir = Path(spec["source_dir"]).resolve()
    if not src_dir.is_dir():
        raise ValueError(f"Source directory does not exist: {src_dir}")

    install_dir = _assert_safe_target(spec["install_dir"], (Path("/opt"),))
    if install_dir.exists():
        shutil.rmtree(install_dir)
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, install_dir, symlinks=True)

    # Ensure executable bit on main binary
    exec_path_str = spec.get("executable_path")
    if exec_path_str:
        exec_path = _assert_safe_target(exec_path_str, (Path("/opt"),))
        if exec_path.exists():
            exec_path.chmod(exec_path.stat().st_mode | 0o755)

    _set_world_readable(install_dir)

    # Optional symlink in /usr/local/bin
    symlink_str = spec.get("symlink_path")
    if symlink_str and exec_path_str:
        symlink_path = _assert_safe_target(symlink_str, (Path("/usr/local/bin"),))
        symlink_path.parent.mkdir(parents=True, exist_ok=True)
        if symlink_path.exists() or symlink_path.is_symlink():
            symlink_path.unlink()
        symlink_path.symlink_to(exec_path_str)

    # Optional icon installation into /usr/share/icons/hicolor
    icon_src = spec.get("icon_source")
    icon_dst = spec.get("icon_dest")
    if icon_src and icon_dst:
        icon_dest_path = _assert_safe_target(icon_dst, (Path("/usr/share/icons/hicolor"),))
        icon_dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon_src, icon_dest_path)
        os.chmod(icon_dest_path, 0o644)

    # Optional .desktop entry in /usr/share/applications
    desktop_dst = spec.get("desktop_dest")
    desktop_content = spec.get("desktop_content")
    if desktop_dst and desktop_content:
        desktop_path = _assert_safe_target(desktop_dst, (Path("/usr/share/applications"),))
        desktop_path.parent.mkdir(parents=True, exist_ok=True)
        desktop_path.write_text(desktop_content, encoding="utf-8")
        os.chmod(desktop_path, 0o644)

    _refresh_desktop_caches()


def handle_uninstall_files(spec: dict) -> None:
    install_dir = spec.get("install_dir")
    if install_dir:
        p = _assert_safe_target(install_dir, (Path("/opt"),))
        if p.exists():
            shutil.rmtree(p)

    symlink_path = spec.get("symlink_path")
    if symlink_path:
        p = _assert_safe_target(symlink_path, (Path("/usr/local/bin"),))
        if p.exists() or p.is_symlink():
            p.unlink()

    desktop_file = spec.get("desktop_file")
    if desktop_file:
        p = _assert_safe_target(desktop_file, (Path("/usr/share/applications"),))
        if p.exists() or p.is_symlink():
            p.unlink()

    icon_path = spec.get("icon_path")
    if icon_path and icon_path.startswith("/usr/share/icons/hicolor/"):
        p = _assert_safe_target(icon_path, (Path("/usr/share/icons/hicolor"),))
        if p.exists() or p.is_symlink():
            p.unlink()

    _refresh_desktop_caches()


def handle_update_icon(spec: dict) -> None:
    icon_src_str = spec.get("icon_source")
    icon_dest_str = spec.get("icon_dest")
    if icon_src_str and icon_dest_str:
        icon_src = Path(icon_src_str).resolve()
        if not icon_src.is_file():
            raise ValueError(f"Icon source file does not exist: {icon_src}")

        old_icon = spec.get("old_icon_path")
        if old_icon and old_icon.startswith("/usr/share/icons/hicolor/"):
            old_p = _assert_safe_target(old_icon, (Path("/usr/share/icons/hicolor"),))
            if old_p.exists() or old_p.is_symlink():
                old_p.unlink()

        icon_dest = _assert_safe_target(icon_dest_str, (Path("/usr/share/icons/hicolor"),))
        icon_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon_src, icon_dest)
        os.chmod(icon_dest, 0o644)

    desktop_file = spec.get("desktop_file")
    icon_value = spec.get("icon_value")
    wm_class = spec.get("startup_wm_class")
    if desktop_file and (icon_value or wm_class):
        dp = _assert_safe_target(desktop_file, (Path("/usr/share/applications"),))
        if dp.is_file():
            lines = dp.read_text(encoding="utf-8").splitlines()
            updates: dict[str, str] = {}
            if icon_value:
                updates["Icon"] = icon_value
            if wm_class:
                updates["StartupWMClass"] = wm_class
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
            dp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            os.chmod(dp, 0o644)

    _refresh_desktop_caches()


def handle_install_rpm(spec: dict) -> None:
    rpm_path = Path(spec["rpm_path"]).resolve()
    if not rpm_path.is_file() or not rpm_path.name.lower().endswith(".rpm"):
        raise ValueError(f"Invalid RPM file: {rpm_path}")
    if shutil.which("dnf"):
        cmd = ["dnf", "install", "-y", str(rpm_path)]
    elif shutil.which("zypper"):
        cmd = ["zypper", "--non-interactive", "install", "--allow-unsigned-rpm", str(rpm_path)]
    elif shutil.which("rpm"):
        cmd = ["rpm", "-Uvh", str(rpm_path)]
    else:
        raise RuntimeError("Bu sistemde RPM kurulumu için dnf, zypper veya rpm bulunamadı.")
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "RPM kurulumu başarısız oldu.")


def handle_uninstall_rpm(spec: dict) -> None:
    pkg_name = spec["rpm_package_name"].strip()
    if not pkg_name or any(c.isspace() or c in ";|&$`" for c in pkg_name):
        raise ValueError(f"Invalid RPM package name: {pkg_name}")
    if shutil.which("dnf"):
        cmd = ["dnf", "remove", "-y", pkg_name]
    elif shutil.which("zypper"):
        cmd = ["zypper", "--non-interactive", "remove", pkg_name]
    elif shutil.which("rpm"):
        cmd = ["rpm", "-e", pkg_name]
    else:
        raise RuntimeError("Bu sistemde RPM kaldırma için dnf, zypper veya rpm bulunamadı.")
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "RPM kaldırma başarısız oldu.")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("Usage: privileged_helper.py <action> <spec.json>", file=sys.stderr)
        return 2
    action = argv[1]
    spec_path = Path(argv[2])
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if action == "install_files":
            handle_install_files(spec)
        elif action == "uninstall_files":
            handle_uninstall_files(spec)
        elif action == "update_icon":
            handle_update_icon(spec)
        elif action == "install_rpm":
            handle_install_rpm(spec)
        elif action == "uninstall_rpm":
            handle_uninstall_rpm(spec)
        else:
            raise ValueError(f"Unknown action: {action}")
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
