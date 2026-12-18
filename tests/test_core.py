"""Automated unit and integration tests for AutoInstaller."""

from __future__ import annotations

import os
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from autoinstaller.detector import (
    InspectionError,
    cleanup_inspection,
    describe_icon,
    detect_package_type,
    find_icons_in_dir,
    get_image_dimensions,
    inspect_package,
    prettify_name,
    sanitize_slug,
)
from autoinstaller.installer import build_desktop_entry, install_package, repair_app_desktop, uninstall_app, update_app_icon
from autoinstaller.models import InstallOptions, InstallScope, PackageType
from autoinstaller.privileged_helper import _assert_safe_target
from autoinstaller.registry import AppRegistry


SAMPLE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="28" fill="#3584e4"/></svg>"""


def make_fake_png_header(width: int, height: int) -> bytes:
    """Create a minimal valid PNG signature + IHDR chunk for dimension detection tests."""
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0) + b"\x00\x00\x00\x00"


class TestAutoInstallerCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoinstaller-test-"))
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.registry = AppRegistry(self.fake_home / ".local" / "share" / "autoinstaller" / "registry.json")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_name_and_slug_helpers(self) -> None:
        self.assertEqual(prettify_name("firefox-132.0.1-linux-x86_64.tar.xz"), "Firefox")
        self.assertEqual(prettify_name("MyCoolApp_v2.3.4_amd64.AppImage"), "MyCoolApp")
        self.assertEqual(sanitize_slug("Visual Studio Code!"), "visual-studio-code")

    def test_targz_inspect_install_and_uninstall(self) -> None:
        # Create realistic .tar.gz with single top-level directory, main launcher, helper binary, and SVG icon
        src = self.tmp / "build_src" / "superapp-2.1.0-linux-x64"
        (src / "bin").mkdir(parents=True)
        (src / "icons").mkdir(parents=True)

        main_bin = src / "bin" / "superapp"
        main_bin.write_text("#!/usr/bin/env bash\necho 'SUPERAPP_OK'\n", encoding="utf-8")
        main_bin.chmod(0o755)

        helper_bin = src / "bin" / "chrome-sandbox"
        helper_bin.write_text("#!/usr/bin/env bash\necho 'SANDBOX'\n", encoding="utf-8")
        helper_bin.chmod(0o755)

        (src / "icons" / "superapp.svg").write_text(SAMPLE_SVG, encoding="utf-8")

        archive = self.tmp / "superapp-2.1.0-linux-x64.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(src, arcname=src.name)

        self.assertEqual(detect_package_type(archive), PackageType.ARCHIVE)

        insp = inspect_package(archive)
        try:
            self.assertEqual(insp.package_type, PackageType.ARCHIVE)
            self.assertEqual(insp.suggested_name, "Superapp")
            self.assertEqual(insp.suggested_slug, "superapp")
            # Should unwrap single top-level folder and pick bin/superapp over chrome-sandbox
            self.assertEqual(insp.selected_executable, "bin/superapp")
            self.assertEqual(insp.selected_icon, "icons/superapp.svg")

            opts = InstallOptions(
                app_name="Super App",
                slug="superapp",
                scope=InstallScope.USER,
                executable_relpath=insp.selected_executable,
                icon_relpath=insp.selected_icon,
                create_desktop_entry=True,
                create_symlink=True,
            )

            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                installed = install_package(insp, opts, registry=self.registry)

            # Verify layout in ~/.local/opt/superapp
            self.assertEqual(installed.install_dir, str(self.fake_home / ".local" / "opt" / "superapp"))
            self.assertTrue(Path(installed.executable_path).is_file())
            self.assertTrue(Path(installed.symlink_path).is_symlink())
            self.assertTrue(Path(installed.desktop_file).is_file())
            self.assertTrue(Path(installed.icon_path).is_file())

            # Run the installed symlink and verify output
            out = subprocess.check_output([installed.symlink_path], text=True).strip()
            self.assertEqual(out, "SUPERAPP_OK")

            # Validate generated .desktop file with desktop-file-validate if available
            if shutil.which("desktop-file-validate"):
                val = subprocess.run(
                    ["desktop-file-validate", installed.desktop_file],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(val.returncode, 0, msg=val.stdout + val.stderr)

            # Verify registry tracks it
            self.assertIsNotNone(self.registry.get("superapp"))

            # Clean uninstall
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                uninstall_app("superapp", registry=self.registry)

            self.assertFalse(Path(installed.install_dir).exists())
            self.assertFalse(Path(installed.symlink_path).exists())
            self.assertFalse(Path(installed.desktop_file).exists())
            self.assertFalse(Path(installed.icon_path).exists())
            self.assertIsNone(self.registry.get("superapp"))
        finally:
            cleanup_inspection(insp)

    def test_zip_and_tar_slip_protection(self) -> None:
        bad_zip = self.tmp / "evil.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../../etc/evil.txt", "nope")
        with self.assertRaises(InspectionError):
            inspect_package(bad_zip)

        bad_tar = self.tmp / "evil.tar.gz"
        with tarfile.open(bad_tar, "w:gz") as tf:
            ti = tarfile.TarInfo(name="../escape.sh")
            data = b"#!/bin/sh\necho bad\n"
            ti.size = len(data)
            import io
            tf.addfile(ti, io.BytesIO(data))
        with self.assertRaises(InspectionError):
            inspect_package(bad_tar)

    def test_zip_with_desktop_file(self) -> None:
        zpath = self.tmp / "cooltool-1.0.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            info = zipfile.ZipInfo("cooltool/run-cool")
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            zf.writestr(info, "#!/usr/bin/env bash\necho COOL\n")
            zf.writestr(
                "cooltool/cooltool.desktop",
                "[Desktop Entry]\nName=Cool Tool\nExec=run-cool\nIcon=cool\nCategories=Development;\n",
            )
            zf.writestr("cooltool/cool.svg", SAMPLE_SVG)

        insp = inspect_package(zpath)
        try:
            self.assertEqual(insp.suggested_name, "Cool Tool")
            self.assertEqual(insp.selected_executable, "run-cool")
            self.assertEqual(insp.selected_icon, "cool.svg")
            self.assertEqual(insp.desktop_meta.categories, "Development;")
        finally:
            cleanup_inspection(insp)

    def test_appimage_install_and_uninstall(self) -> None:
        # Simulate an AppImage shell stub (extract fails gracefully, falls back cleanly)
        ai = self.tmp / "MyNotes-3.2.0-x86_64.AppImage"
        ai.write_text("#!/usr/bin/env bash\necho 'APPIMAGE_RAN'\n", encoding="utf-8")
        self.assertEqual(detect_package_type(ai), PackageType.APPIMAGE)

        insp = inspect_package(ai)
        try:
            self.assertEqual(insp.package_type, PackageType.APPIMAGE)
            self.assertEqual(insp.suggested_name, "MyNotes")
            opts = InstallOptions(
                app_name=insp.suggested_name,
                slug=insp.suggested_slug,
                scope=InstallScope.USER,
            )
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                installed = install_package(insp, opts, registry=self.registry)

            self.assertTrue(Path(installed.executable_path).name.endswith(".AppImage"))
            out = subprocess.check_output([installed.symlink_path], text=True).strip()
            self.assertEqual(out, "APPIMAGE_RAN")

            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                uninstall_app(installed.slug, registry=self.registry)
            self.assertFalse(Path(installed.install_dir).exists())
        finally:
            cleanup_inspection(insp)

    def test_privileged_helper_path_allowlist(self) -> None:
        # Allowed paths
        self.assertEqual(_assert_safe_target("/opt/myapp", (Path("/opt"),)), Path("/opt/myapp"))
        self.assertEqual(
            _assert_safe_target("/usr/local/bin/myapp", (Path("/usr/local/bin"),)),
            Path("/usr/local/bin/myapp"),
        )
        # Forbidden paths
        for bad in ("/opt", "/etc/passwd", "/opt/../etc/shadow", "relative/path", "/usr/bin/python3"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                _assert_safe_target(bad, (Path("/opt"),))

    def test_desktop_entry_quoting(self) -> None:
        content = build_desktop_entry(
            name="My App",
            exec_path="/opt/my app/bin/run",
            icon_value="autoinstaller-myapp",
        )
        self.assertIn('Exec="/opt/my app/bin/run" %U', content)

    def test_high_res_icon_scoring_and_update_icon(self) -> None:
        # Reproduce Zen Browser directory structure: small default16, updater 48, and high-res default128
        app_src = self.tmp / "zen_src" / "zen"
        (app_src / "browser" / "chrome" / "icons" / "default").mkdir(parents=True)
        (app_src / "icons").mkdir(parents=True)

        zen_bin = app_src / "zen"
        zen_bin.write_text("#!/usr/bin/env bash\necho ZEN\n", encoding="utf-8")
        zen_bin.chmod(0o755)

        for sz in (16, 32, 48, 64, 128):
            (app_src / "browser" / "chrome" / "icons" / "default" / f"default{sz}.png").write_bytes(
                make_fake_png_header(sz, sz)
            )
        (app_src / "icons" / "updater.png").write_bytes(make_fake_png_header(48, 48))

        p128 = app_src / "browser" / "chrome" / "icons" / "default" / "default128.png"
        self.assertEqual(get_image_dimensions(p128), (128, 128))
        self.assertIn("128×128", describe_icon(p128))

        ranked = find_icons_in_dir(app_src, slug_hint="zen")
        self.assertEqual(ranked[0], "browser/chrome/icons/default/default128.png")
        self.assertEqual(ranked[1], "browser/chrome/icons/default/default64.png")
        # updater.png should be ranked last due to penalty
        self.assertEqual(ranked[-1], "icons/updater.png")

        # Test installing with a low-res icon, then upgrading via update_app_icon to SVG
        tar_path = self.tmp / "zen.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(app_src, arcname="zen")

        insp = inspect_package(tar_path)
        try:
            self.assertEqual(insp.selected_icon, "browser/chrome/icons/default/default128.png")
            opts = InstallOptions(
                app_name="Zen",
                slug="zen",
                scope=InstallScope.USER,
                executable_relpath=insp.selected_executable,
                icon_relpath="browser/chrome/icons/default/default16.png",
            )
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                installed = install_package(insp, opts, registry=self.registry)
                self.assertIn("16x16", installed.icon_path)
                old_icon = Path(installed.icon_path)
                self.assertTrue(old_icon.is_file())

                custom_svg = self.tmp / "zen-hq.svg"
                custom_svg.write_text(SAMPLE_SVG, encoding="utf-8")
                updated = update_app_icon("zen", custom_svg, registry=self.registry)

            self.assertFalse(old_icon.exists())
            self.assertIn("scalable", updated.icon_path)
            self.assertTrue(Path(updated.icon_path).is_file())
            desktop_txt = Path(updated.desktop_file).read_text(encoding="utf-8")
            self.assertIn("Icon=autoinstaller-zen", desktop_txt)
        finally:
            cleanup_inspection(insp)

    def test_asar_icon_extraction_and_startup_wm_class(self) -> None:
        import json

        # Build a minimal valid Electron app.asar containing package.json and a 256x256 icon.png
        pkg_bytes = json.dumps({"name": "antigravity", "productName": "Antigravity", "description": "Agentic IDE"}).encode("utf-8")
        png_bytes = make_fake_png_header(256, 256)
        header_dict = {
            "files": {
                "package.json": {"size": len(pkg_bytes), "offset": "0"},
                "icon.png": {"size": len(png_bytes), "offset": str(len(pkg_bytes))},
            }
        }
        header_json = json.dumps(header_dict).encode("utf-8")
        # Chromium Pickle layout:
        # [4B pickle_size=4][4B header_size][4B header_pickle_size][4B json_len][json_bytes][padding][payload...]
        json_len = len(header_json)
        pad = (4 - (json_len % 4)) % 4
        header_pickle_size = 4 + json_len + pad
        header_size = 4 + header_pickle_size
        asar_blob = (
            struct.pack("<IIII", 4, header_size, header_pickle_size, json_len)
            + header_json
            + (b"\x00" * pad)
            + pkg_bytes
            + png_bytes
        )

        app_src = self.tmp / "ag_src" / "Antigravity"
        (app_src / "resources").mkdir(parents=True)
        (app_src / "resources" / "app.asar").write_bytes(asar_blob)
        ag_bin = app_src / "antigravity"
        ag_bin.write_text("#!/usr/bin/env bash\necho AG\n", encoding="utf-8")
        ag_bin.chmod(0o755)

        tar_path = self.tmp / "Antigravity.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(app_src, arcname="Antigravity")

        insp = inspect_package(tar_path)
        try:
            self.assertEqual(insp.suggested_name, "Antigravity")
            self.assertEqual(insp.desktop_meta.startup_wm_class, "antigravity")
            self.assertIsNotNone(insp.selected_icon)

            opts = InstallOptions(
                app_name=insp.suggested_name,
                slug=insp.suggested_slug,
                scope=InstallScope.USER,
                executable_relpath=insp.selected_executable,
                icon_relpath=insp.selected_icon,
            )
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                installed = install_package(insp, opts, registry=self.registry)

            self.assertIsNotNone(installed.icon_path)
            self.assertIn("256x256", installed.icon_path)
            self.assertTrue(Path(installed.icon_path).is_file())
            desktop_txt = Path(installed.desktop_file).read_text(encoding="utf-8")
            self.assertIn("StartupWMClass=antigravity", desktop_txt)
            self.assertIn("Icon=autoinstaller-antigravity", desktop_txt)

            # Verify repair_app_desktop restores missing icon & StartupWMClass
            Path(installed.icon_path).unlink()
            installed.icon_path = None
            self.registry.upsert(installed)
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                repaired = repair_app_desktop("antigravity", registry=self.registry)
            self.assertIsNotNone(repaired.icon_path)
            self.assertTrue(Path(repaired.icon_path).is_file())
        finally:
            cleanup_inspection(insp)

    def test_deb_inspect_install_and_uninstall(self) -> None:
        import io

        def _ar_entry(name: str, payload: bytes) -> bytes:
            header = f"{name:<16}{'0':<12}{'0':<6}{'0':<6}{'100644':<8}{len(payload):<10}`\n".encode("ascii")
            pad = b"\n" if len(payload) % 2 == 1 else b""
            return header + payload + pad

        # Build control.tar.gz
        control_buf = io.BytesIO()
        control_txt = (
            "Package: demodeb\n"
            "Version: 1.4.2\n"
            "Architecture: amd64\n"
            "Description: Demo Debian App\n"
        ).encode("utf-8")
        with tarfile.open(fileobj=control_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("./control")
            ti.size = len(control_txt)
            tf.addfile(ti, io.BytesIO(control_txt))

        # Build data.tar.xz with /opt/DemoDeb layout + absolute symlink + .desktop + icon
        data_buf = io.BytesIO()
        with tarfile.open(fileobj=data_buf, mode="w:xz") as tf:
            exe_bytes = b"#!/usr/bin/env bash\necho 'DEMODEB_OK'\n"
            ti_exe = tarfile.TarInfo("./opt/DemoDeb/demodeb")
            ti_exe.size = len(exe_bytes)
            ti_exe.mode = 0o755
            tf.addfile(ti_exe, io.BytesIO(exe_bytes))

            # Absolute internal symlink (common in real .deb packages)
            ti_sym = tarfile.TarInfo("./usr/bin/demodeb")
            ti_sym.type = tarfile.SYMTYPE
            ti_sym.linkname = "/opt/DemoDeb/demodeb"
            tf.addfile(ti_sym)

            desktop_bytes = (
                "[Desktop Entry]\n"
                "Name=Demo Deb App\n"
                "Exec=/opt/DemoDeb/demodeb %U\n"
                "Icon=demodeb\n"
                "StartupWMClass=DemoDeb\n"
                "Categories=Utility;\n"
            ).encode("utf-8")
            ti_desk = tarfile.TarInfo("./usr/share/applications/demodeb.desktop")
            ti_desk.size = len(desktop_bytes)
            tf.addfile(ti_desk, io.BytesIO(desktop_bytes))

            png_bytes = make_fake_png_header(256, 256)
            ti_ico = tarfile.TarInfo("./usr/share/icons/hicolor/256x256/apps/demodeb.png")
            ti_ico.size = len(png_bytes)
            tf.addfile(ti_ico, io.BytesIO(png_bytes))

        deb_path = self.tmp / "demodeb_1.4.2_amd64.deb"
        deb_bytes = (
            b"!<arch>\n"
            + _ar_entry("debian-binary", b"2.0\n")
            + _ar_entry("control.tar.gz", control_buf.getvalue())
            + _ar_entry("data.tar.xz", data_buf.getvalue())
        )
        deb_path.write_bytes(deb_bytes)

        self.assertEqual(detect_package_type(deb_path), PackageType.DEB)
        insp = inspect_package(deb_path)
        try:
            self.assertEqual(insp.package_type, PackageType.DEB)
            self.assertEqual(insp.suggested_name, "Demo Deb App")
            self.assertEqual(insp.suggested_slug, "demodeb")
            self.assertEqual(insp.selected_executable, "demodeb")
            self.assertEqual(insp.desktop_meta.startup_wm_class, "DemoDeb")
            self.assertIsNotNone(insp.selected_icon)

            opts = InstallOptions(
                app_name=insp.suggested_name,
                slug=insp.suggested_slug,
                scope=InstallScope.USER,
                executable_relpath=insp.selected_executable,
                icon_relpath=insp.selected_icon,
            )
            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                installed = install_package(insp, opts, registry=self.registry)

            self.assertEqual(installed.package_type, "deb")
            self.assertTrue(Path(installed.icon_path).is_file())
            self.assertIn("256x256", installed.icon_path)
            out = subprocess.check_output([installed.symlink_path], text=True).strip()
            self.assertEqual(out, "DEMODEB_OK")

            desktop_txt = Path(installed.desktop_file).read_text(encoding="utf-8")
            self.assertIn("StartupWMClass=DemoDeb", desktop_txt)

            with mock.patch("pathlib.Path.home", return_value=self.fake_home):
                uninstall_app("demodeb", registry=self.registry)
            self.assertFalse(Path(installed.install_dir).exists())
        finally:
            cleanup_inspection(insp)

    def test_deb_with_opt_symlink_and_usr_bin_elf(self) -> None:
        """Reproduce OpenCode .deb layout: opt/OpenCode only has a symlink while real ELF is in usr/bin/."""
        import io

        def _ar_entry(name: str, payload: bytes) -> bytes:
            header = f"{name:<16}{'0':<12}{'0':<6}{'0':<6}{'100644':<8}{len(payload):<10}`\n".encode("ascii")
            pad = b"\n" if len(payload) % 2 == 1 else b""
            return header + payload + pad

        control_buf = io.BytesIO()
        control_txt = b"Package: opencode\nVersion: 1.0.0\nDescription: OpenCode Desktop\n"
        with tarfile.open(fileobj=control_buf, mode="w:gz") as tf:
            ti = tarfile.TarInfo("./control")
            ti.size = len(control_txt)
            tf.addfile(ti, io.BytesIO(control_txt))

        data_buf = io.BytesIO()
        with tarfile.open(fileobj=data_buf, mode="w:xz") as tf:
            # Fake ELF binary in usr/bin/opencode
            elf_bytes = b"\x7fELF" + b"\x00" * 64
            ti_bin = tarfile.TarInfo("./usr/bin/opencode")
            ti_bin.size = len(elf_bytes)
            ti_bin.mode = 0o755
            tf.addfile(ti_bin, io.BytesIO(elf_bytes))

            # opt/OpenCode only has a symlink to /usr/bin/opencode
            ti_sym = tarfile.TarInfo("./opt/OpenCode/ai.opencode")
            ti_sym.type = tarfile.SYMTYPE
            ti_sym.linkname = "/usr/bin/opencode"
            tf.addfile(ti_sym)

            # Sidecar binary in usr/share/opencode/
            ti_side = tarfile.TarInfo("./usr/share/opencode/opencode-cli")
            ti_side.size = len(elf_bytes)
            ti_side.mode = 0o755
            tf.addfile(ti_side, io.BytesIO(elf_bytes))

            # Hidden NoDisplay=true desktop file + real visible desktop file with StartupWMClass
            hidden_desk = b"[Desktop Entry]\nName=OpenCode\nExec=/usr/bin/opencode %u\nNoDisplay=true\n"
            ti_d1 = tarfile.TarInfo("./usr/share/applications/opencode-desktop.desktop")
            ti_d1.size = len(hidden_desk)
            tf.addfile(ti_d1, io.BytesIO(hidden_desk))

            real_desk = (
                b"[Desktop Entry]\nName=OpenCode\nExec=/usr/bin/opencode %u\n"
                b"Icon=opencode\nStartupWMClass=ai.opencode.desktop\nCategories=Development;\n"
            )
            ti_d2 = tarfile.TarInfo("./usr/share/applications/ai.opencode.desktop.desktop")
            ti_d2.size = len(real_desk)
            tf.addfile(ti_d2, io.BytesIO(real_desk))

            png_bytes = make_fake_png_header(512, 512)
            ti_ico = tarfile.TarInfo("./usr/share/icons/hicolor/512x512/apps/opencode.png")
            ti_ico.size = len(png_bytes)
            tf.addfile(ti_ico, io.BytesIO(png_bytes))

        deb_path = self.tmp / "opencode-desktop-linux-amd64.deb"
        deb_path.write_bytes(
            b"!<arch>\n"
            + _ar_entry("debian-binary", b"2.0\n")
            + _ar_entry("control.tar.gz", control_buf.getvalue())
            + _ar_entry("data.tar.xz", data_buf.getvalue())
        )

        insp = inspect_package(deb_path)
        try:
            self.assertEqual(insp.selected_executable, "usr/bin/opencode")
            self.assertEqual(insp.desktop_meta.startup_wm_class, "ai.opencode.desktop")
            self.assertEqual(insp.suggested_name, "OpenCode")
            self.assertEqual(insp.suggested_slug, "opencode")
            self.assertIsNotNone(insp.selected_icon)
        finally:
            cleanup_inspection(insp)


if __name__ == "__main__":
    unittest.main()
