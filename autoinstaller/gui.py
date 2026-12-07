"""Modern GNOME GTK4 + Libadwaita graphical interface for AutoInstaller."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from autoinstaller import APP_ID, APP_NAME
from autoinstaller.detector import (
    InspectionError,
    cleanup_inspection,
    describe_icon,
    extract_asar_icons_and_meta,
    find_icons_in_dir,
    inspect_package,
    sanitize_slug,
)
from autoinstaller.downloader import DownloadError, download_url, is_url
from autoinstaller.installer import (
    InstallError,
    install_package,
    uninstall_app,
    update_app_icon,
)
from autoinstaller.integration import (
    get_integration_status,
    install_desktop_integration,
    set_appimage_default_handler,
    set_deb_default_handler,
    set_nautilus_script,
)
from autoinstaller.models import (
    InspectionResult,
    InstallOptions,
    InstallScope,
    InstalledApp,
    PackageType,
)
from autoinstaller.registry import AppRegistry

APP_CSS = """
.drop-zone {
    border: 2px dashed alpha(@accent_bg_color, 0.55);
    border-radius: 18px;
    background-color: alpha(@accent_bg_color, 0.05);
    padding: 36px 24px;
    transition: background-color 180ms ease, border-color 180ms ease;
}
.drop-zone.drag-hover {
    border-color: @accent_bg_color;
    background-color: alpha(@accent_bg_color, 0.14);
}
.pkg-badge {
    background-color: alpha(@accent_bg_color, 0.16);
    color: @accent_color;
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 0.82em;
    font-weight: 700;
}
.warning-card {
    background-color: alpha(@warning_bg_color, 0.16);
    border-radius: 12px;
    padding: 12px 14px;
}
"""

PKG_TYPE_LABELS = {
    PackageType.ARCHIVE: "Arşiv",
    PackageType.APPIMAGE: "AppImage",
    PackageType.RPM: "RPM Paketi",
    PackageType.DEB: "DEB Paketi",
    PackageType.BINARY: "Çalıştırılabilir",
    PackageType.UNKNOWN: "Bilinmeyen",
}


class IntegrationDialog(Adw.Window):
    """Dialog to manage GNOME right-click & double-click file associations."""

    def __init__(self, parent: Gtk.Window, on_toast) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Masaüstü Entegrasyonu",
            default_width=480,
            default_height=360,
        )
        self._on_toast = on_toast
        self._updating = False

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        clamp = Adw.Clamp(maximum_size=460, margin_top=18, margin_bottom=24, margin_start=18, margin_end=18)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        group = Adw.PreferencesGroup(
            title="Dosya Yöneticisi Entegrasyonu",
            description="İndirdiğiniz dosyalara çift tıklayarak veya sağ tıklayarak AutoInstaller ile doğrudan kurun.",
        )

        # Desktop entry + Open With row
        self._desktop_row = Adw.ActionRow(
            title="Uygulama Menüsü ve 'Birlikte Aç'",
            subtitle=".tar.gz, .tar.xz, .zip, .AppImage ve .rpm için sağ tık menüsü",
        )
        reinstall_btn = Gtk.Button(label="Kur / Yenile", valign=Gtk.Align.CENTER)
        reinstall_btn.add_css_class("suggested-action")
        reinstall_btn.connect("clicked", self._on_reinstall_desktop)
        self._desktop_row.add_suffix(reinstall_btn)
        group.add(self._desktop_row)

        # AppImage double-click switch
        self._appimage_row = Adw.SwitchRow(
            title=".AppImage Çift Tıklama",
            subtitle=".AppImage dosyalarına çift tıklayınca otomatik AutoInstaller açılsın",
        )
        self._appimage_row.connect("notify::active", self._on_toggle_appimage)
        group.add(self._appimage_row)

        # DEB double-click switch
        self._deb_row = Adw.SwitchRow(
            title=".deb Çift Tıklama",
            subtitle="Debian/Ubuntu .deb dosyalarına çift tıklayınca AutoInstaller açılsın",
        )
        self._deb_row.connect("notify::active", self._on_toggle_deb)
        group.add(self._deb_row)

        # Nautilus script switch
        self._nautilus_row = Adw.SwitchRow(
            title="Dosyalar (Nautilus) Sağ Tık Betiği",
            subtitle="Sağ tık -> Betikler -> 'AutoInstaller ile Kur' menüsünü ekler",
        )
        self._nautilus_row.connect("notify::active", self._on_toggle_nautilus)
        group.add(self._nautilus_row)

        box.append(group)

        tip = Gtk.Label(
            label="Not: Arşiv dosyalarını (.tar.gz / .zip) normal şekilde incelemeye devam edebilmeniz için "
            "arşivler varsayılan olarak değiştirilmez; sağ tıklayıp 'Birlikte Aç -> AutoInstaller' veya "
            "'Betikler -> AutoInstaller ile Kur' ile kurabilirsiniz.",
            wrap=True,
            xalign=0.0,
        )
        tip.add_css_class("dim-label")
        tip.add_css_class("caption")
        box.append(tip)

        clamp.set_child(box)
        toolbar.set_content(clamp)
        self.set_content(toolbar)
        self._refresh_status()

    def _refresh_status(self) -> None:
        self._updating = True
        status = get_integration_status()
        self._desktop_row.set_subtitle(
            "Aktif — Sağ tık -> Birlikte Aç menüsünde görünür"
            if status.desktop_installed
            else "Henüz kurulmadı — Kurmak için sağdaki düğmeye tıklayın"
        )
        self._appimage_row.set_active(status.appimage_default)
        self._deb_row.set_active(status.deb_default)
        self._nautilus_row.set_active(status.nautilus_script_installed)
        self._updating = False

    def _on_reinstall_desktop(self, _btn) -> None:
        install_desktop_integration(
            set_appimage_default=self._appimage_row.get_active(),
            set_deb_default=self._deb_row.get_active(),
            install_nautilus_script=self._nautilus_row.get_active(),
        )
        self._refresh_status()
        self._on_toast("Masaüstü entegrasyonu güncellendi.")

    def _on_toggle_appimage(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._updating:
            return
        if row.get_active() and not get_integration_status().desktop_installed:
            install_desktop_integration(
                set_appimage_default=True,
                set_deb_default=self._deb_row.get_active(),
                install_nautilus_script=True,
            )
        else:
            set_appimage_default_handler(row.get_active())
        self._refresh_status()
        self._on_toast(
            ".AppImage dosyaları artık çift tıklamayla AutoInstaller'da açılacak."
            if row.get_active()
            else ".AppImage varsayılan eşleşmesi kaldırıldı."
        )

    def _on_toggle_deb(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._updating:
            return
        if row.get_active() and not get_integration_status().desktop_installed:
            install_desktop_integration(
                set_appimage_default=self._appimage_row.get_active(),
                set_deb_default=True,
                install_nautilus_script=True,
            )
        else:
            set_deb_default_handler(row.get_active())
        self._refresh_status()
        self._on_toast(
            ".deb dosyaları artık çift tıklamayla AutoInstaller'da açılacak."
            if row.get_active()
            else ".deb varsayılan eşleşmesi kaldırıldı."
        )

    def _on_toggle_nautilus(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._updating:
            return
        set_nautilus_script(row.get_active())
        self._refresh_status()
        self._on_toast(
            "Nautilus sağ tık betiği eklendi."
            if row.get_active()
            else "Nautilus sağ tık betiği kaldırıldı."
        )


def _create_image_file_filter() -> Gio.ListStore:
    ff = Gtk.FileFilter()
    ff.set_name("Simge Dosyaları (.png, .svg, .ico, .xpm)")
    for pat in ("*.png", "*.PNG", "*.svg", "*.SVG", "*.ico", "*.ICO", "*.xpm"):
        ff.add_pattern(pat)
    all_f = Gtk.FileFilter()
    all_f.set_name("Tüm Dosyalar")
    all_f.add_pattern("*")
    store = Gio.ListStore.new(Gtk.FileFilter)
    store.append(ff)
    store.append(all_f)
    return store


class IconPickerDialog(Adw.Window):
    """Modal dialog to pick an icon (from app's folder or any file on disk) for an installed app."""

    def __init__(self, parent: Gtk.Window, app: InstalledApp, on_apply) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title=f"{app.name} — Simge Seç",
            default_width=520,
            default_height=520,
        )
        self._app = app
        self._on_apply = on_apply
        self._selected_path: Optional[Path] = Path(app.icon_path) if app.icon_path and Path(app.icon_path).is_file() else None
        self._asar_tmp: Optional[Path] = None

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            margin_top=16,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )

        # Live preview header
        preview_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14, valign=Gtk.Align.CENTER)
        self._preview_img = Gtk.Image()
        self._preview_img.set_pixel_size(64)
        preview_box.append(self._preview_img)

        preview_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        lbl = Gtk.Label(label="Seçili Simge", xalign=0.0)
        lbl.add_css_class("title-4")
        preview_text.append(lbl)

        self._selected_label = Gtk.Label(label="Henüz seçilmedi", xalign=0.0, wrap=True)
        self._selected_label.add_css_class("dim-label")
        self._selected_label.add_css_class("caption")
        preview_text.append(self._selected_label)
        preview_box.append(preview_text)

        browse_btn = Gtk.Button(label="Dosyadan Seç…", valign=Gtk.Align.CENTER)
        browse_btn.connect("clicked", self._on_browse_file)
        preview_box.append(browse_btn)
        outer.append(preview_box)

        # Discovered icons inside the app's install folder
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        group = Adw.PreferencesGroup(
            title="Uygulama Klasöründeki Simgeler",
            description="En yüksek çözünürlüklüden düşüğe sıralanmıştır.",
        )

        found_any = False
        if app.install_dir and Path(app.install_dir).is_dir():
            import tempfile

            root = Path(app.install_dir)
            candidates: list[tuple[Path, str]] = []
            for rel in find_icons_in_dir(root, slug_hint=app.slug)[:25]:
                full = root / rel
                if full.is_file():
                    candidates.append((full, rel))

            # Also inspect Electron resources/app.asar if present
            if (root / "resources" / "app.asar").is_file():
                self._asar_tmp = Path(tempfile.mkdtemp(prefix="autoinstaller-picker-"))
                _, asar_files = extract_asar_icons_and_meta(root, self._asar_tmp)
                if asar_files:
                    for rel in find_icons_in_dir(self._asar_tmp, slug_hint=app.slug)[:15]:
                        full = self._asar_tmp / rel
                        if full.is_file():
                            candidates.append((full, f"app.asar/{rel}"))

            for full, label_rel in candidates:
                found_any = True
                row = Adw.ActionRow(
                    title=GLib.markup_escape_text(describe_icon(full, rel_label=full.name)),
                    subtitle=GLib.markup_escape_text(label_rel),
                    activatable=True,
                )
                thumb = Gtk.Image.new_from_file(str(full))
                thumb.set_pixel_size(32)
                row.add_prefix(thumb)

                pick_btn = Gtk.Button(label="Seç", valign=Gtk.Align.CENTER)
                pick_btn.add_css_class("flat")
                pick_btn.connect("clicked", lambda _b, p=full: self._set_selected(p))
                row.add_suffix(pick_btn)
                row.connect("activated", lambda _r, p=full: self._set_selected(p))
                group.add(row)

        if not found_any:
            empty_row = Adw.ActionRow(
                title="Klasörde simge bulunamadı",
                subtitle="Yukarıdaki 'Dosyadan Seç…' düğmesiyle bilgisayarınızdan özel bir PNG/SVG seçebilirsiniz.",
            )
            group.add(empty_row)

        scrolled.set_child(group)
        outer.append(scrolled)

        # Bottom action buttons
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="İptal")
        cancel_btn.connect("clicked", lambda _b: self.close())
        btn_row.append(cancel_btn)

        self._apply_btn = Gtk.Button(label="Simgeyi Uygula")
        self._apply_btn.add_css_class("suggested-action")
        self._apply_btn.add_css_class("pill")
        self._apply_btn.connect("clicked", self._on_apply_clicked)
        btn_row.append(self._apply_btn)
        outer.append(btn_row)

        toolbar.set_content(outer)
        self.set_content(toolbar)
        self.connect("close-request", self._on_close_cleanup)
        self._refresh_preview()

    def _on_close_cleanup(self, _win) -> bool:
        if self._asar_tmp and self._asar_tmp.exists():
            shutil.rmtree(self._asar_tmp, ignore_errors=True)
            self._asar_tmp = None
        return False

    def _set_selected(self, path: Path) -> None:
        self._selected_path = path
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        if self._selected_path and self._selected_path.is_file():
            self._preview_img.set_from_file(str(self._selected_path))
            self._selected_label.set_label(describe_icon(self._selected_path, rel_label=str(self._selected_path)))
            self._apply_btn.set_sensitive(True)
        else:
            self._preview_img.set_from_icon_name("application-x-executable")
            self._selected_label.set_label("Simge seçilmedi")
            self._apply_btn.set_sensitive(False)

    def _on_browse_file(self, _btn) -> None:
        dlg = Gtk.FileDialog(title="Özel Simge Seçin")
        dlg.set_filters(_create_image_file_filter())
        dlg.open(self, None, self._on_browse_done)

    def _on_browse_done(self, dlg: Gtk.FileDialog, result) -> None:
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:
            return
        if gfile and gfile.get_path():
            self._set_selected(Path(gfile.get_path()))

    def _on_apply_clicked(self, _btn) -> None:
        if self._selected_path and self._selected_path.is_file():
            chosen = self._selected_path
            # If the chosen icon lives inside our temporary ASAR dir, copy it to a persistent temp file before closing
            if self._asar_tmp and str(chosen).startswith(str(self._asar_tmp)):
                import tempfile

                tmp_copy = Path(tempfile.mkdtemp(prefix="autoinstaller-icon-")) / chosen.name
                shutil.copy2(chosen, tmp_copy)
                chosen = tmp_copy
            self.close()
            self._on_apply(self._app, chosen)


class AutoInstallerWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(
            application=app,
            title=APP_NAME,
            default_width=700,
            default_height=650,
        )
        self.set_size_request(520, 500)

        self._registry = AppRegistry()
        self._current_inspection: Optional[InspectionResult] = None
        self._downloaded_temp_dir: Optional[Path] = None
        self._last_installed: Optional[InstalledApp] = None
        self._custom_icon_path: Optional[Path] = None
        self._slug_manually_edited = False
        self._syncing_form = False

        # Load CSS
        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(APP_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # Root layout
        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self._view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self._view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        integ_btn = Gtk.Button(
            icon_name="emblem-system-symbolic",
            tooltip_text="Sağ tık ve çift tıklama ayarları",
        )
        integ_btn.connect("clicked", self._on_open_integration)
        header.pack_end(integ_btn)
        toolbar_view.add_top_bar(header)

        # Build two main tabs
        self._install_page = self._build_install_tab()
        self._installed_page = self._build_installed_tab()

        page1 = self._view_stack.add_titled(self._install_page, "install", "Kur")
        page1.set_icon_name("document-save-symbolic")

        page2 = self._view_stack.add_titled(self._installed_page, "installed", "Kurulu Uygulamalar")
        page2.set_icon_name("view-grid-symbolic")

        self._view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        toolbar_view.set_content(self._view_stack)
        self._toast_overlay.set_child(toolbar_view)
        self.set_content(self._toast_overlay)

        self.connect("close-request", self._on_close_request)
        self._refresh_installed_list()

    # ------------------------------------------------------------------
    # Tab 1: Install workflow
    # ------------------------------------------------------------------
    def _build_install_tab(self) -> Gtk.Widget:
        self._install_stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=160,
        )
        self._install_stack.add_named(self._build_drop_view(), "drop")
        self._install_stack.add_named(self._build_loading_view(), "loading")
        self._install_stack.add_named(self._build_review_view(), "review")
        self._install_stack.add_named(self._build_done_view(), "done")
        self._install_stack.set_visible_child_name("drop")
        return self._install_stack

    def _build_drop_view(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=580, margin_top=24, margin_bottom=24, margin_start=20, margin_end=20)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)

        # Drag & drop box
        drop_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.CENTER,
        )
        drop_box.add_css_class("drop-zone")

        icon = Gtk.Image.new_from_icon_name("package-x-generic-symbolic")
        icon.set_pixel_size(56)
        icon.add_css_class("accent")
        drop_box.append(icon)

        title = Gtk.Label(label="Kurulacak Dosyayı Buraya Sürükleyin")
        title.add_css_class("title-2")
        drop_box.append(title)

        sub = Gtk.Label(
            label=".tar.gz  •  .tar.xz  •  .tar.bz2  •  .tar.zst  •  .zip  •  .7z  •  .AppImage  •  .rpm  •  .deb",
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        sub.add_css_class("dim-label")
        drop_box.append(sub)

        pick_btn = Gtk.Button(label="Dosya Seç…", halign=Gtk.Align.CENTER, margin_top=8)
        pick_btn.add_css_class("suggested-action")
        pick_btn.add_css_class("pill")
        pick_btn.connect("clicked", self._on_pick_file)
        drop_box.append(pick_btn)

        # Drag & Drop target (supports both Gdk.FileList and single Gio.File)
        drop_target = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY)
        drop_target.set_gtypes([Gdk.FileList, Gio.File])
        drop_target.connect("enter", lambda *_a: (drop_box.add_css_class("drag-hover"), Gdk.DragAction.COPY)[1])
        drop_target.connect("leave", lambda *_a: drop_box.remove_css_class("drag-hover"))
        drop_target.connect("drop", self._on_file_dropped, drop_box)
        drop_box.add_controller(drop_target)

        outer.append(drop_box)

        # URL download group
        url_group = Adw.PreferencesGroup(
            title="veya Bağlantıdan İndir ve Kur",
            description="GitHub Releases veya doğrudan indirme bağlantısı (.tar.gz / .AppImage / .rpm)",
        )
        self._url_entry = Adw.EntryRow(title="İndirme URL'si (https://...)")
        self._url_entry.connect("entry-activated", lambda _r: self._on_download_url())
        dl_btn = Gtk.Button(label="İndir", valign=Gtk.Align.CENTER)
        dl_btn.add_css_class("suggested-action")
        dl_btn.connect("clicked", lambda _b: self._on_download_url())
        self._url_entry.add_suffix(dl_btn)
        url_group.add(self._url_entry)
        outer.append(url_group)

        # Quick tip
        tip = Gtk.Label(
            label="İpucu: Dosyalar uygulamasında .AppImage dosyalarına çift tıklayarak veya .tar.gz / .zip "
            "dosyalarına sağ tıklayıp 'Birlikte Aç → AutoInstaller' seçerek doğrudan kurulum ekranını açabilirsiniz.",
            wrap=True,
            xalign=0.0,
        )
        tip.add_css_class("dim-label")
        tip.add_css_class("caption")
        outer.append(tip)

        clamp.set_child(outer)
        scrolled.set_child(clamp)
        return scrolled

    def _build_loading_view(self) -> Gtk.Widget:
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            margin_start=32,
            margin_end=32,
        )
        self._spinner = Gtk.Spinner(width_request=42, height_request=42)
        box.append(self._spinner)

        self._loading_label = Gtk.Label(label="Hazırlanıyor…", wrap=True, justify=Gtk.Justification.CENTER)
        self._loading_label.add_css_class("title-3")
        box.append(self._loading_label)

        self._loading_progress = Gtk.ProgressBar(width_request=300, show_text=True, visible=False)
        box.append(self._loading_progress)
        return box

    def _build_review_view(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=600, margin_top=18, margin_bottom=24, margin_start=20, margin_end=20)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        # Header card with icon, detected name, badge, source filename
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16, valign=Gtk.Align.CENTER)
        self._review_icon = Gtk.Image.new_from_icon_name("application-x-executable")
        self._review_icon.set_pixel_size(56)
        header_box.append(self._review_icon)

        meta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        title_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._review_title = Gtk.Label(label="Uygulama", xalign=0.0)
        self._review_title.add_css_class("title-2")
        title_line.append(self._review_title)

        self._review_badge = Gtk.Label(label="Arşiv", valign=Gtk.Align.CENTER)
        self._review_badge.add_css_class("pkg-badge")
        title_line.append(self._review_badge)
        meta_box.append(title_line)

        self._review_source_label = Gtk.Label(label="", xalign=0.0, ellipsize=3)
        self._review_source_label.add_css_class("dim-label")
        self._review_source_label.add_css_class("caption")
        meta_box.append(self._review_source_label)
        header_box.append(meta_box)
        outer.append(header_box)

        # Warnings box
        self._warning_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, visible=False)
        self._warning_box.add_css_class("warning-card")
        self._warning_label = Gtk.Label(label="", wrap=True, xalign=0.0)
        self._warning_box.append(self._warning_label)
        outer.append(self._warning_box)

        # Settings form
        self._form_group = Adw.PreferencesGroup(title="Kurulum Ayarları")

        self._name_row = Adw.EntryRow(title="Uygulama Adı")
        self._name_row.connect("changed", self._on_name_changed)
        self._form_group.add(self._name_row)

        self._slug_row = Adw.EntryRow(title="Klasör ve Komut Adı (slug)")
        self._slug_row.connect("changed", self._on_slug_changed)
        self._form_group.add(self._slug_row)

        self._scope_row = Adw.ComboRow(
            title="Kurulum Konumu",
            subtitle="/opt içine sistem geneli kurulur (yönetici şifresi ister)",
        )
        self._scope_model = Gtk.StringList.new([
            "Sistem Geneli (/opt)",
            "Kullanıcı (~/.local/opt — şifresiz)",
        ])
        self._scope_row.set_model(self._scope_model)
        self._scope_row.set_selected(0)
        self._scope_row.connect("notify::selected", self._on_scope_changed)
        self._form_group.add(self._scope_row)

        self._exec_row = Adw.ComboRow(
            title="Çalıştırılabilir Dosya",
            subtitle="Uygulamayı başlatacak ana dosya",
        )
        self._form_group.add(self._exec_row)

        self._icon_row = Adw.ComboRow(
            title="Uygulama Simgesi",
            subtitle="Paket içinden algılanan simgeler (yüksek çözünürlük önce)",
        )
        self._icon_row.connect("notify::selected", self._on_icon_combo_changed)
        self._form_group.add(self._icon_row)

        self._custom_icon_row = Adw.ActionRow(
            title="Özel Simge",
            subtitle="İsterseniz bilgisayarınızdan kendi PNG/SVG simgenizi seçin",
        )
        custom_icon_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        self._clear_custom_icon_btn = Gtk.Button(label="Sıfırla", visible=False)
        self._clear_custom_icon_btn.add_css_class("flat")
        self._clear_custom_icon_btn.connect("clicked", self._on_clear_custom_icon)
        custom_icon_btns.append(self._clear_custom_icon_btn)

        pick_icon_btn = Gtk.Button(label="Dosyadan Seç…")
        pick_icon_btn.connect("clicked", self._on_pick_custom_icon)
        custom_icon_btns.append(pick_icon_btn)
        self._custom_icon_row.add_suffix(custom_icon_btns)
        self._form_group.add(self._custom_icon_row)

        self._desktop_switch = Adw.SwitchRow(
            title="Uygulama Menüsüne Ekle (.desktop)",
            subtitle="GNOME uygulamalar menüsünde ve aramada görünür",
            active=True,
        )
        self._form_group.add(self._desktop_switch)

        self._symlink_switch = Adw.SwitchRow(
            title="Terminal Komutu Oluştur",
            subtitle="/usr/local/bin veya ~/.local/bin içine kısayol ekler",
            active=True,
        )
        self._form_group.add(self._symlink_switch)

        self._terminal_switch = Adw.SwitchRow(
            title="Terminal Penceresinde Aç",
            subtitle="Sadece komut satırı (CLI/TUI) araçları için açın",
            active=False,
        )
        self._form_group.add(self._terminal_switch)

        outer.append(self._form_group)

        # Destination path preview
        self._dest_preview = Gtk.Label(label="", xalign=0.0, wrap=True)
        self._dest_preview.add_css_class("dim-label")
        self._dest_preview.add_css_class("caption")
        outer.append(self._dest_preview)

        # Action buttons
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, halign=Gtk.Align.END, margin_top=4)
        back_btn = Gtk.Button(label="İptal")
        back_btn.connect("clicked", lambda _b: self._reset_to_drop())
        actions.append(back_btn)

        self._install_btn = Gtk.Button(label="Kur")
        self._install_btn.add_css_class("suggested-action")
        self._install_btn.add_css_class("pill")
        self._install_btn.connect("clicked", self._on_confirm_install)
        actions.append(self._install_btn)
        outer.append(actions)

        clamp.set_child(outer)
        scrolled.set_child(clamp)
        return scrolled

    def _build_done_view(self) -> Gtk.Widget:
        clamp = Adw.Clamp(maximum_size=560, margin_top=24, margin_bottom=24, margin_start=20, margin_end=20)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, valign=Gtk.Align.CENTER)

        self._done_status = Adw.StatusPage(
            icon_name="emblem-ok-symbolic",
            title="Kurulum Tamamlandı",
            description="",
        )
        box.append(self._done_status)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, halign=Gtk.Align.CENTER)
        self._launch_done_btn = Gtk.Button(label="Uygulamayı Aç")
        self._launch_done_btn.add_css_class("suggested-action")
        self._launch_done_btn.add_css_class("pill")
        self._launch_done_btn.connect("clicked", self._on_launch_last_installed)
        btn_row.append(self._launch_done_btn)

        self._open_dir_done_btn = Gtk.Button(label="Klasörü Aç")
        self._open_dir_done_btn.add_css_class("pill")
        self._open_dir_done_btn.connect("clicked", self._on_open_last_dir)
        btn_row.append(self._open_dir_done_btn)

        another_btn = Gtk.Button(label="Başka Dosya Kur")
        another_btn.add_css_class("pill")
        another_btn.connect("clicked", lambda _b: self._reset_to_drop())
        btn_row.append(another_btn)

        box.append(btn_row)
        clamp.set_child(box)
        return clamp

    # ------------------------------------------------------------------
    # Tab 2: Installed apps list
    # ------------------------------------------------------------------
    def _build_installed_tab(self) -> Gtk.Widget:
        self._installed_stack = Gtk.Stack()

        empty = Adw.StatusPage(
            icon_name="folder-templates-symbolic",
            title="Henüz Kurulu Uygulama Yok",
            description="AutoInstaller ile kurduğunuz tüm uygulamalar burada listelenir ve tek tıkla kaldırılabilir.",
        )
        self._installed_stack.add_named(empty, "empty")

        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=620, margin_top=18, margin_bottom=24, margin_start=20, margin_end=20)
        self._installed_list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        clamp.set_child(self._installed_list_container)
        scrolled.set_child(clamp)
        self._installed_stack.add_named(scrolled, "list")
        return self._installed_stack

    def _refresh_installed_list(self) -> None:
        apps = self._registry.list_apps()
        child = self._installed_list_container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._installed_list_container.remove(child)
            child = nxt

        if not apps:
            self._installed_stack.set_visible_child_name("empty")
            return

        group = Adw.PreferencesGroup(
            title=f"Yönetilen Uygulamalar ({len(apps)})",
            description="Kaldır dediğinizde /opt klasörü, kısayol ve menü girişi eksiksiz silinir.",
        )
        for app in apps:
            loc = app.install_dir or (f"RPM: {app.rpm_package_name}" if app.rpm_package_name else "Sistem")
            scope_txt = "Sistem" if app.scope == InstallScope.SYSTEM.value else "Kullanıcı"
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(app.name),
                subtitle=GLib.markup_escape_text(f"{loc}  •  {app.package_type}  •  {scope_txt}"),
            )

            # Icon prefix
            img = Gtk.Image()
            img.set_pixel_size(32)
            if app.icon_path and Path(app.icon_path).is_file():
                img.set_from_file(app.icon_path)
            else:
                img.set_from_icon_name("application-x-executable")
            row.add_prefix(img)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            if app.executable_path and Path(app.executable_path).exists():
                launch_btn = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Uygulamayı Aç")
                launch_btn.add_css_class("flat")
                launch_btn.connect("clicked", lambda _b, a=app: self._launch_app(a))
                btn_box.append(launch_btn)

            if app.install_dir and Path(app.install_dir).exists():
                dir_btn = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Kurulum Klasörünü Aç")
                dir_btn.add_css_class("flat")
                dir_btn.connect("clicked", lambda _b, d=app.install_dir: self._open_folder(d))
                btn_box.append(dir_btn)

            if app.package_type != PackageType.RPM.value:
                icon_btn = Gtk.Button(icon_name="image-x-generic-symbolic", tooltip_text="Simgeyi Değiştir")
                icon_btn.add_css_class("flat")
                icon_btn.connect("clicked", lambda _b, a=app: self._on_change_installed_icon(a))
                btn_box.append(icon_btn)

            del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Kaldır")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("destructive-action")
            del_btn.connect("clicked", lambda _b, a=app: self._confirm_uninstall(a))
            btn_box.append(del_btn)

            row.add_suffix(btn_box)
            group.add(row)

        self._installed_list_container.append(group)
        self._installed_stack.set_visible_child_name("list")

    # ------------------------------------------------------------------
    # Public entrypoint to open a file or URL directly (CLI / double-click)
    # ------------------------------------------------------------------
    def open_target(self, target: str) -> None:
        self._view_stack.set_visible_child_name("install")
        if target.startswith("file://"):
            import urllib.parse

            parsed = urllib.parse.urlparse(target)
            target = urllib.parse.unquote(parsed.path)
        if is_url(target):
            self._url_entry.set_text(target)
            self._on_download_url()
        else:
            self._start_inspect(Path(target))

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------
    def _show_toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast.new(message))

    def _show_error(self, title: str, body: str) -> None:
        dialog = Adw.MessageDialog(transient_for=self, heading=title, body=body)
        dialog.add_response("ok", "Tamam")
        dialog.set_default_response("ok")
        dialog.present()

    def _on_open_integration(self, _btn) -> None:
        dlg = IntegrationDialog(self, self._show_toast)
        dlg.present()

    def _on_tab_changed(self, stack: Adw.ViewStack, _pspec) -> None:
        if stack.get_visible_child_name() == "installed":
            self._refresh_installed_list()

    def _on_pick_file(self, _btn) -> None:
        dialog = Gtk.FileDialog(title="Kurulacak Paketi Seçin")
        ff = Gtk.FileFilter()
        ff.set_name("Desteklenen Paketler (.tar.*, .zip, .7z, .AppImage, .rpm, .deb)")
        for pat in ("*.tar.gz", "*.tgz", "*.tar.xz", "*.txz", "*.tar.bz2", "*.tar.zst", "*.tar", "*.zip", "*.7z", "*.AppImage", "*.appimage", "*.rpm", "*.deb", "*.sh", "*.bin", "*.run"):
            ff.add_pattern(pat)
        all_f = Gtk.FileFilter()
        all_f.set_name("Tüm Dosyalar")
        all_f.add_pattern("*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(ff)
        filters.append(all_f)
        dialog.set_filters(filters)
        dialog.open(self, None, self._on_file_dialog_done)

    def _on_file_dialog_done(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        if gfile and gfile.get_path():
            self._start_inspect(Path(gfile.get_path()))

    def _on_file_dropped(self, _target, value, _x, _y, drop_box: Gtk.Box) -> bool:
        drop_box.remove_css_class("drag-hover")
        path: Optional[str] = None
        if isinstance(value, Gdk.FileList):
            files = value.get_files()
            if files and files[0].get_path():
                path = files[0].get_path()
        elif isinstance(value, Gio.File):
            path = value.get_path()

        if path:
            self._start_inspect(Path(path))
            return True
        return False

    def _on_download_url(self) -> None:
        url = self._url_entry.get_text().strip()
        if not url:
            self._show_toast("Lütfen geçerli bir indirme adresi girin.")
            return
        if not is_url(url):
            self._show_error("Geçersiz Adres", "URL http:// veya https:// ile başlamalıdır.")
            return

        self._cleanup_current()
        self._set_loading("Dosya indiriliyor…", show_progress=True)

        def worker() -> None:
            try:
                def progress(done: int, total: Optional[int]) -> None:
                    if total and total > 0:
                        frac = min(1.0, done / total)
                        txt = f"{done / (1024*1024):.1f} / {total / (1024*1024):.1f} MB"
                        GLib.idle_add(self._update_progress, frac, txt)
                    else:
                        txt = f"{done / (1024*1024):.1f} MB indirildi"
                        GLib.idle_add(self._update_progress, None, txt)

                path = download_url(url, progress_cb=progress)
                self._downloaded_temp_dir = path.parent
                GLib.idle_add(self._start_inspect, path, True)
            except DownloadError as exc:
                GLib.idle_add(self._on_inspect_failed, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _start_inspect(self, path: Path, keep_download_temp: bool = False) -> None:
        if not keep_download_temp:
            self._cleanup_current()
        else:
            cleanup_inspection(self._current_inspection)
            self._current_inspection = None

        self._set_loading(f"İnceleniyor: {path.name}…", show_progress=False)

        def worker() -> None:
            try:
                result = inspect_package(
                    path,
                    progress_cb=lambda msg: GLib.idle_add(self._loading_label.set_label, msg),
                )
                GLib.idle_add(self._populate_review, result)
            except InspectionError as exc:
                GLib.idle_add(self._on_inspect_failed, str(exc))
            except Exception as exc:
                GLib.idle_add(self._on_inspect_failed, f"Beklenmeyen hata: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _set_loading(self, text: str, show_progress: bool = False) -> None:
        self._loading_label.set_label(text)
        self._loading_progress.set_visible(show_progress)
        self._loading_progress.set_fraction(0.0)
        self._loading_progress.set_text("")
        self._spinner.start()
        self._install_stack.set_visible_child_name("loading")

    def _update_progress(self, fraction: Optional[float], text: str) -> None:
        if fraction is not None:
            self._loading_progress.set_fraction(fraction)
        else:
            self._loading_progress.pulse()
        self._loading_progress.set_text(text)

    def _on_inspect_failed(self, err: str) -> None:
        self._spinner.stop()
        self._reset_to_drop()
        self._show_error("Dosya İncelenemedi", err)

    def _populate_review(self, inspection: InspectionResult) -> None:
        self._spinner.stop()
        self._current_inspection = inspection
        self._custom_icon_path = None
        self._syncing_form = True
        self._slug_manually_edited = False

        self._review_title.set_label(inspection.suggested_name)
        self._review_badge.set_label(PKG_TYPE_LABELS.get(inspection.package_type, "Paket"))
        self._review_source_label.set_label(str(inspection.source_path))

        # Warnings
        if inspection.warnings:
            self._warning_label.set_label("\n".join(f"• {w}" for w in inspection.warnings))
            self._warning_box.set_visible(True)
        else:
            self._warning_box.set_visible(False)

        # Form values
        self._name_row.set_text(inspection.suggested_name)
        self._slug_row.set_text(inspection.suggested_slug)

        is_rpm = inspection.package_type == PackageType.RPM
        self._slug_row.set_visible(not is_rpm)
        self._scope_row.set_selected(0)  # Default: Sistem Geneli (/opt)
        self._scope_row.set_sensitive(not is_rpm)
        self._desktop_switch.set_visible(not is_rpm)
        self._symlink_switch.set_visible(not is_rpm)
        self._terminal_switch.set_visible(not is_rpm)
        self._terminal_switch.set_active(inspection.desktop_meta.terminal)

        # Executables dropdown
        show_execs = not is_rpm and inspection.package_type != PackageType.APPIMAGE and bool(inspection.executables)
        self._exec_row.set_visible(show_execs)
        if show_execs:
            exec_labels = [c.relative_path for c in inspection.executables]
            self._exec_row.set_model(Gtk.StringList.new(exec_labels))
            self._exec_row.set_selected(0)

        # Icon selector dropdown + custom icon picker
        show_icons = not is_rpm and bool(inspection.icon_candidates) and inspection.content_root is not None
        self._icon_row.set_visible(show_icons)
        if show_icons and inspection.content_root:
            icon_labels = []
            for rel in inspection.icon_candidates:
                icon_p = (inspection.content_root / rel).resolve()
                if "_asar_icons" in rel:
                    clean_rel = f"app.asar/{icon_p.name}"
                elif "_deb_icons" in rel:
                    clean_rel = f"deb/{icon_p.name}"
                else:
                    clean_rel = rel
                icon_labels.append(describe_icon(icon_p, rel_label=clean_rel))
            self._icon_row.set_model(Gtk.StringList.new(icon_labels))
            self._icon_row.set_selected(0)

        self._custom_icon_row.set_visible(not is_rpm)
        self._custom_icon_row.set_subtitle("İsterseniz bilgisayarınızdan kendi PNG/SVG simgenizi seçin")
        self._clear_custom_icon_btn.set_visible(False)

        has_exec = bool(inspection.selected_executable)
        self._desktop_switch.set_active(has_exec)
        self._desktop_switch.set_sensitive(has_exec)
        self._symlink_switch.set_active(has_exec)
        self._symlink_switch.set_sensitive(has_exec)

        self._syncing_form = False
        self._refresh_review_icon_preview()
        self._update_dest_preview()
        self._install_stack.set_visible_child_name("review")

    def _selected_review_icon_rel(self) -> Optional[str]:
        insp = self._current_inspection
        if not insp or not insp.icon_candidates:
            return None
        if self._icon_row.get_visible():
            idx = self._icon_row.get_selected()
            if 0 <= idx < len(insp.icon_candidates):
                return insp.icon_candidates[idx]
        return insp.selected_icon

    def _refresh_review_icon_preview(self) -> None:
        insp = self._current_inspection
        if self._custom_icon_path and self._custom_icon_path.is_file():
            self._review_icon.set_from_file(str(self._custom_icon_path))
            return
        if insp and insp.content_root:
            rel = self._selected_review_icon_rel()
            if rel:
                icon_file = (insp.content_root / rel).resolve()
                if icon_file.is_file():
                    self._review_icon.set_from_file(str(icon_file))
                    return
        self._review_icon.set_from_icon_name(
            "package-x-generic-symbolic"
            if (insp and insp.package_type == PackageType.RPM)
            else "application-x-executable"
        )

    def _on_icon_combo_changed(self, _row: Adw.ComboRow, _pspec) -> None:
        if self._syncing_form:
            return
        # Switching combo clears custom override so user sees their dropdown choice immediately
        if self._custom_icon_path is not None:
            self._custom_icon_path = None
            self._custom_icon_row.set_subtitle("İsterseniz bilgisayarınızdan kendi PNG/SVG simgenizi seçin")
            self._clear_custom_icon_btn.set_visible(False)
        self._refresh_review_icon_preview()

    def _on_pick_custom_icon(self, _btn) -> None:
        dlg = Gtk.FileDialog(title="Özel Uygulama Simgesi Seçin")
        dlg.set_filters(_create_image_file_filter())
        dlg.open(self, None, self._on_pick_custom_icon_done)

    def _on_pick_custom_icon_done(self, dlg: Gtk.FileDialog, result) -> None:
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:
            return
        if gfile and gfile.get_path():
            p = Path(gfile.get_path())
            self._custom_icon_path = p
            self._custom_icon_row.set_subtitle(f"Seçilen: {describe_icon(p)}")
            self._clear_custom_icon_btn.set_visible(True)
            self._refresh_review_icon_preview()

    def _on_clear_custom_icon(self, _btn) -> None:
        self._custom_icon_path = None
        self._custom_icon_row.set_subtitle("İsterseniz bilgisayarınızdan kendi PNG/SVG simgenizi seçin")
        self._clear_custom_icon_btn.set_visible(False)
        self._refresh_review_icon_preview()

    def _on_name_changed(self, row: Adw.EntryRow) -> None:
        if self._syncing_form:
            return
        name = row.get_text().strip()
        self._review_title.set_label(name or "Uygulama")
        if not self._slug_manually_edited:
            self._syncing_form = True
            self._slug_row.set_text(sanitize_slug(name))
            self._syncing_form = False
        self._update_dest_preview()

    def _on_slug_changed(self, _row: Adw.EntryRow) -> None:
        if self._syncing_form:
            return
        self._slug_manually_edited = True
        self._update_dest_preview()

    def _on_scope_changed(self, _row: Adw.ComboRow, _pspec) -> None:
        if self._scope_row.get_selected() == 0:
            self._scope_row.set_subtitle("/opt içine sistem geneli kurulur (yönetici şifresi ister)")
        else:
            self._scope_row.set_subtitle("~/.local/opt içine şifre istemeden kurulur")
        self._update_dest_preview()

    def _update_dest_preview(self) -> None:
        if not self._current_inspection:
            return
        if self._current_inspection.package_type == PackageType.RPM:
            ver = f" ({self._current_inspection.rpm_version})" if self._current_inspection.rpm_version else ""
            self._dest_preview.set_label(
                f"Fedora paket yöneticisi (dnf) ile sistem geneli kurulacak{ver}."
            )
            return

        slug = sanitize_slug(self._slug_row.get_text() or self._name_row.get_text())
        if self._scope_row.get_selected() == 0:
            self._dest_preview.set_label(
                f"Kurulum hedefi: /opt/{slug}  •  Komut: /usr/local/bin/{slug}  •  Menü: /usr/share/applications/autoinstaller-{slug}.desktop"
            )
        else:
            self._dest_preview.set_label(
                f"Kurulum hedefi: ~/.local/opt/{slug}  •  Komut: ~/.local/bin/{slug}  •  Menü: ~/.local/share/applications/autoinstaller-{slug}.desktop"
            )

    def _on_confirm_install(self, _btn) -> None:
        inspection = self._current_inspection
        if not inspection:
            return

        exec_rel = inspection.selected_executable
        if self._exec_row.get_visible() and inspection.executables:
            idx = self._exec_row.get_selected()
            if 0 <= idx < len(inspection.executables):
                exec_rel = inspection.executables[idx].relative_path

        scope = InstallScope.SYSTEM if self._scope_row.get_selected() == 0 else InstallScope.USER
        opts = InstallOptions(
            app_name=self._name_row.get_text().strip() or inspection.suggested_name,
            slug=sanitize_slug(self._slug_row.get_text().strip() or self._name_row.get_text()),
            scope=scope,
            executable_relpath=exec_rel,
            icon_relpath=self._selected_review_icon_rel(),
            custom_icon_path=self._custom_icon_path,
            create_desktop_entry=self._desktop_switch.get_active(),
            create_symlink=self._symlink_switch.get_active(),
            categories=inspection.desktop_meta.categories,
            comment=inspection.desktop_meta.comment,
            terminal=self._terminal_switch.get_active(),
        )

        self._set_loading(f"{opts.app_name} kuruluyor…", show_progress=False)

        def worker() -> None:
            try:
                installed = install_package(
                    inspection,
                    opts,
                    registry=self._registry,
                    progress_cb=lambda msg: GLib.idle_add(self._loading_label.set_label, msg),
                )
                GLib.idle_add(self._on_install_success, installed)
            except InstallError as exc:
                GLib.idle_add(self._on_install_failed, str(exc))
            except Exception as exc:
                GLib.idle_add(self._on_install_failed, f"Beklenmeyen kurulum hatası: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_install_success(self, installed: InstalledApp) -> None:
        self._spinner.stop()
        self._last_installed = installed
        self._cleanup_current()
        self._refresh_installed_list()

        lines = []
        if installed.install_dir:
            lines.append(f"Klasör: {installed.install_dir}")
        if installed.symlink_path:
            lines.append(f"Komut: {installed.symlink_path}")
        if installed.desktop_file:
            lines.append("GNOME uygulama menüsüne eklendi.")
        if installed.rpm_package_name:
            lines.append(f"RPM paketi kuruldu: {installed.rpm_package_name}")

        self._done_status.set_title(f"{installed.name} Kuruldu!")
        self._done_status.set_description("\n".join(lines))
        self._launch_done_btn.set_visible(bool(installed.executable_path and Path(installed.executable_path).exists()))
        self._open_dir_done_btn.set_visible(bool(installed.install_dir and Path(installed.install_dir).exists()))
        self._install_stack.set_visible_child_name("done")

    def _on_install_failed(self, err: str) -> None:
        self._spinner.stop()
        if self._current_inspection:
            self._install_stack.set_visible_child_name("review")
        else:
            self._reset_to_drop()
        self._show_error("Kurulum Başarısız", err)

    def _confirm_uninstall(self, app: InstalledApp) -> None:
        loc = app.install_dir or app.rpm_package_name or app.slug
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=f"{app.name} kaldırılsın mı?",
            body=f"Konum: {loc}\nKurulum klasörü, kısayol ve uygulama menüsü girişi silinecektir.",
        )
        dialog.add_response("cancel", "Vazgeç")
        dialog.add_response("uninstall", "Kaldır")
        dialog.set_response_appearance("uninstall", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.connect("response", self._on_uninstall_response, app)
        dialog.present()

    def _on_uninstall_response(self, _dialog, response: str, app: InstalledApp) -> None:
        if response != "uninstall":
            return
        self._show_toast(f"{app.name} kaldırılıyor…")

        def worker() -> None:
            try:
                uninstall_app(app.slug, registry=self._registry)
                GLib.idle_add(self._on_uninstall_done, app.name)
            except InstallError as exc:
                GLib.idle_add(self._show_error, "Kaldırma Başarısız", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_uninstall_done(self, name: str) -> None:
        self._refresh_installed_list()
        self._show_toast(f"{name} başarıyla kaldırıldı.")

    def _on_change_installed_icon(self, app: InstalledApp) -> None:
        dlg = IconPickerDialog(self, app, self._apply_installed_icon)
        dlg.present()

    def _apply_installed_icon(self, app: InstalledApp, icon_path: Path) -> None:
        self._show_toast(f"{app.name} simgesi güncelleniyor…")

        def worker() -> None:
            try:
                update_app_icon(app.slug, icon_path, registry=self._registry)
                GLib.idle_add(self._on_icon_updated, app.name)
            except InstallError as exc:
                GLib.idle_add(self._show_error, "Simge Güncellenemedi", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_icon_updated(self, name: str) -> None:
        self._refresh_installed_list()
        self._show_toast(f"{name} simgesi güncellendi.")

    def _launch_app(self, app: InstalledApp) -> None:
        if not app.executable_path or not Path(app.executable_path).exists():
            self._show_toast("Çalıştırılabilir dosya bulunamadı.")
            return
        try:
            subprocess.Popen(
                [app.executable_path],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._show_toast(f"{app.name} başlatılıyor…")
        except OSError as exc:
            self._show_error("Başlatılamadı", str(exc))

    def _open_folder(self, folder: str) -> None:
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", folder], start_new_session=True)

    def _on_launch_last_installed(self, _btn) -> None:
        if self._last_installed:
            self._launch_app(self._last_installed)

    def _on_open_last_dir(self, _btn) -> None:
        if self._last_installed and self._last_installed.install_dir:
            self._open_folder(self._last_installed.install_dir)

    def _reset_to_drop(self) -> None:
        self._cleanup_current()
        self._url_entry.set_text("")
        self._install_stack.set_visible_child_name("drop")

    def _cleanup_current(self) -> None:
        cleanup_inspection(self._current_inspection)
        self._current_inspection = None
        if self._downloaded_temp_dir and self._downloaded_temp_dir.exists():
            shutil.rmtree(self._downloaded_temp_dir, ignore_errors=True)
        self._downloaded_temp_dir = None

    def _on_close_request(self, _win) -> bool:
        self._cleanup_current()
        return False


class AutoInstallerApp(Adw.Application):
    def __init__(self, initial_target: Optional[str] = None) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self._initial_target = initial_target
        self._win: Optional[AutoInstallerWindow] = None

    def _ensure_window(self) -> AutoInstallerWindow:
        if self._win is None:
            self._win = AutoInstallerWindow(self)
        self._win.present()
        return self._win

    def do_activate(self) -> None:
        win = self._ensure_window()
        if self._initial_target:
            target = self._initial_target
            self._initial_target = None
            win.open_target(target)

    def do_open(self, files, _n_files, _hint) -> None:
        win = self._ensure_window()
        if files:
            gfile = files[0]
            target = gfile.get_path() or gfile.get_uri()
            if target:
                win.open_target(target)


def run_gui(initial_target: Optional[str] = None) -> int:
    app = AutoInstallerApp()
    argv = [APP_ID, initial_target] if initial_target else [APP_ID]
    return app.run(argv)
