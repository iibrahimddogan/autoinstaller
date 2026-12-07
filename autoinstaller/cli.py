"""Command-line interface and GUI launcher for AutoInstaller."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Optional

from autoinstaller import APP_NAME, __version__
from autoinstaller.detector import InspectionError, cleanup_inspection, inspect_package
from autoinstaller.downloader import DownloadError, download_url, is_url
from autoinstaller.installer import InstallError, install_package, repair_app_desktop, uninstall_app, update_app_icon
from autoinstaller.integration import get_integration_status, install_desktop_integration
from autoinstaller.models import InstallOptions, InstallScope
from autoinstaller.registry import AppRegistry


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autoinstaller",
        description="Linux uygulamalarını (.tar.gz, .AppImage, .zip, .rpm) doğru konumlara otomatik kurar.",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Kurulacak dosya yolu veya indirme URL'si (.tar.gz, .AppImage, .zip, .rpm vb.)",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Görsel arayüzü (GNOME GTK4) aç",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Terminal üzerinden kurulum yap",
    )
    parser.add_argument(
        "--scope",
        choices=["system", "user"],
        default="system",
        help="Kurulum konumu: system (/opt, varsayılan) veya user (~/.local/opt)",
    )
    parser.add_argument(
        "--name",
        help="Uygulama adı (belirtilmezse otomatik algılanır)",
    )
    parser.add_argument(
        "--slug",
        help="Klasör ve komut adı (örn: firefox, cursor)",
    )
    parser.add_argument(
        "--no-desktop",
        action="store_true",
        help="Uygulama menüsü kısayolu (.desktop) oluşturma",
    )
    parser.add_argument(
        "--no-symlink",
        action="store_true",
        help="Terminal komutu (PATH symlink) oluşturma",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="AutoInstaller ile kurulan uygulamaları listele",
    )
    parser.add_argument(
        "--uninstall",
        metavar="SLUG",
        help="Belirtilen uygulamayı sistemden temizce kaldır",
    )
    parser.add_argument(
        "--set-icon",
        nargs=2,
        metavar=("SLUG", "ICON_PATH"),
        help="Kurulu bir uygulamanın simgesini yeni bir görselle değiştir",
    )
    parser.add_argument(
        "--repair",
        metavar="SLUG",
        help="Kurulu uygulamanın dock eşleşmesini (StartupWMClass) ve eksik simgesini onar",
    )
    parser.add_argument(
        "--icon",
        metavar="ICON_PATH",
        help="Kurulum sırasında kullanılacak özel simge dosyası (.svg, .png, .ico)",
    )
    parser.add_argument(
        "--integrate",
        action="store_true",
        help="GNOME sağ tık menüsü, .AppImage çift tıklama ve CLI entegrasyonunu kur",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {__version__}",
    )
    return parser


def _cmd_list() -> int:
    reg = AppRegistry()
    apps = reg.list_apps()
    if not apps:
        print("Henüz AutoInstaller ile kurulmuş uygulama yok.")
        return 0
    print(f"{'SLUG':<22} {'AD':<24} {'TÜR':<10} {'KONUM'}")
    print("-" * 80)
    for app in apps:
        loc = app.install_dir or (f"RPM: {app.rpm_package_name}" if app.rpm_package_name else "-")
        print(f"{app.slug:<22} {app.name:<24} {app.package_type:<10} {loc}")
    return 0


def _cmd_uninstall(slug: str) -> int:
    try:
        removed = uninstall_app(slug, progress_cb=lambda msg: print(f"→ {msg}"))
        print(f"✓ {removed.name} ({removed.slug}) başarıyla kaldırıldı.")
        return 0
    except InstallError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1


def _cmd_set_icon(slug: str, icon_path: str) -> int:
    try:
        updated = update_app_icon(slug, Path(icon_path), progress_cb=lambda msg: print(f"→ {msg}"))
        print(f"✓ {updated.name} simgesi güncellendi: {updated.icon_path}")
        return 0
    except InstallError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1


def _cmd_repair(slug: str) -> int:
    try:
        updated = repair_app_desktop(slug, progress_cb=lambda msg: print(f"→ {msg}"))
        print(f"✓ {updated.name} masaüstü ve dock eşleşmesi onarıldı!")
        if updated.icon_path:
            print(f"  • Simge: {updated.icon_path}")
        return 0
    except InstallError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1


def _cmd_integrate() -> int:
    res = install_desktop_integration(set_appimage_default=True, set_deb_default=True, install_nautilus_script=True)
    status = get_integration_status()
    print("✓ Masaüstü entegrasyonu kuruldu:")
    print(f"  • CLI komutu      : {res['cli']}")
    print(f"  • Uygulama menüsü : {res['desktop']}")
    if "nautilus_script" in res:
        print(f"  • Sağ tık betiği  : {res['nautilus_script']}")
    print(f"  • .AppImage çift tık varsayılanı: {'Aktif' if status.appimage_default else 'Pasif'}")
    print(f"  • .deb çift tık varsayılanı     : {'Aktif' if status.deb_default else 'Pasif'}")
    return 0


def _normalize_target(target: str) -> str:
    if target.startswith("file://"):
        import urllib.parse

        return urllib.parse.unquote(urllib.parse.urlparse(target).path)
    return target


def _cmd_install_cli(args: argparse.Namespace) -> int:
    target = _normalize_target(args.target)
    downloaded_dir: Optional[Path] = None
    inspection = None
    try:
        if is_url(target):
            print(f"→ İndiriliyor: {target}")

            def _dl_cb(done: int, total: Optional[int]) -> None:
                if total:
                    pct = int(done * 100 / total)
                    print(f"\r  İndirildi: {done / (1024*1024):.1f} / {total / (1024*1024):.1f} MB ({pct}%)", end="", flush=True)
                else:
                    print(f"\r  İndirildi: {done / (1024*1024):.1f} MB", end="", flush=True)

            local_path = download_url(target, progress_cb=_dl_cb)
            print()
            downloaded_dir = local_path.parent
        else:
            local_path = Path(target).expanduser().resolve()

        inspection = inspect_package(local_path, progress_cb=lambda msg: print(f"→ {msg}"))
        for w in inspection.warnings:
            print(f"Uyarı: {w}")

        opts = InstallOptions(
            app_name=args.name or inspection.suggested_name,
            slug=args.slug or inspection.suggested_slug,
            scope=InstallScope(args.scope),
            executable_relpath=inspection.selected_executable,
            icon_relpath=inspection.selected_icon,
            custom_icon_path=Path(args.icon) if args.icon else None,
            create_desktop_entry=not args.no_desktop,
            create_symlink=not args.no_symlink,
            categories=inspection.desktop_meta.categories,
            comment=inspection.desktop_meta.comment,
            terminal=inspection.desktop_meta.terminal,
        )

        installed = install_package(inspection, opts, progress_cb=lambda msg: print(f"→ {msg}"))
        print(f"\n✓ {installed.name} başarıyla kuruldu!")
        if installed.install_dir:
            print(f"  • Klasör        : {installed.install_dir}")
        if installed.executable_path:
            print(f"  • Çalıştırıcı   : {installed.executable_path}")
        if installed.symlink_path:
            print(f"  • Komut         : {installed.symlink_path}")
        if installed.desktop_file:
            print(f"  • Menü kısayolu : {installed.desktop_file}")
        if installed.rpm_package_name:
            print(f"  • RPM paketi    : {installed.rpm_package_name}")
        return 0
    except (DownloadError, InspectionError, InstallError) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 1
    finally:
        cleanup_inspection(inspection)
        if downloaded_dir and downloaded_dir.exists():
            shutil.rmtree(downloaded_dir, ignore_errors=True)


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list:
        return _cmd_list()
    if args.uninstall:
        return _cmd_uninstall(args.uninstall)
    if args.set_icon:
        return _cmd_set_icon(args.set_icon[0], args.set_icon[1])
    if args.repair:
        return _cmd_repair(args.repair)
    if args.integrate:
        return _cmd_integrate()

    # Open GUI when explicitly requested, or when called with no arguments
    if args.gui or (args.target is None and not args.cli):
        from autoinstaller.gui import run_gui

        return run_gui(initial_target=args.target)

    # Target provided without --gui -> install via CLI
    return _cmd_install_cli(args)
