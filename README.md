# AutoInstaller

A simple Linux desktop app (GTK4 / Libadwaita) and CLI tool to install `.tar.gz`, `.tar.xz`, `.zip`, `.7z`, `.AppImage`, `.deb`, `.rpm`, and standalone binaries cleanly into the right directories — with automatic desktop entries, icons, CLI symlinks, and one-click uninstall.

Works on **any modern Linux distribution** (Fedora, Ubuntu, Debian, Linux Mint, Pop!_OS, Arch, openSUSE, etc.).

## Features

- **Archives (`.tar.gz`, `.tgz`, `.tar.xz`, `.tar.bz2`, `.tar.zst`, `.zip`, `.7z`)**: Safely extracts (with Zip/Tar Slip protection), unwraps unnecessary top-level folders, detects the main executable, and installs to `/opt/<app>` (or `~/.local/opt/<app>` without root).
- **AppImages (`.AppImage`)**: Marks executable, moves into its own clean folder, extracts embedded icons and metadata, and registers double-click support.
- **Debian Packages (`.deb`)**: Safely unpacks `.deb` archives in isolation under `/opt/<app>` on any distro (even non-Debian distros like Fedora or Arch) without touching system libraries, and warns about missing shared libraries via `ldd`.
- **RPM Packages (`.rpm`)**: Inspects metadata and installs/removes natively via `dnf`, `zypper`, or `rpm`.
- **Smart Icon & Dock Matching**:
  - Reads real image pixel dimensions to pick the highest-resolution SVG/PNG icon automatically.
  - Extracts bundled icons and metadata directly from Electron `resources/app.asar` archives.
  - Lets you pick any icon from the package or from your computer (both during install and afterwards).
  - Auto-detects `StartupWMClass` (including Firefox/Zen `application.ini` and Electron `package.json`) so running apps show their proper icon in Wayland/GNOME docks.
- **Desktop Integration**: Double-click `.AppImage` and `.deb` files, or right-click any supported archive (**Open With → AutoInstaller** or GNOME Files **Scripts → AutoInstaller ile Kur**).
- **Clean One-Click Uninstall**: Tracks every installed app and removes the `/opt` folder, symlink, icon, and `.desktop` entry cleanly.

## Requirements

- **Python 3.10+** (CLI works out of the box with zero external Python packages)
- **GTK4 + Libadwaita + PyGObject** (for the graphical interface)

Install the GUI libraries for your distro if not already present:

**Fedora:**
```bash
sudo dnf install python3-gobject gtk4 libadwaita
```

**Ubuntu / Debian / Linux Mint / Pop!_OS:**
```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
```

**Arch Linux / Manjaro / EndeavourOS:**
```bash
sudo pacman -S python-gobject gtk4 libadwaita
```

**openSUSE:**
```bash
sudo zypper install python3-gobject-Gdk typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1
```

*(Optional archive tools for extra formats: `zstd` for `.tar.zst` and `p7zip`/`7zip` for `.7z`.)*

## Installation

```bash
git clone https://github.com/iibrahimddogan/autoinstaller.git
cd autoinstaller
./install.sh
```

Make sure `~/.local/bin` is in your `PATH` (most Linux distros include it by default).

This sets up:
- `autoinstaller` CLI command (`~/.local/bin/autoinstaller`)
- Application menu entry & right-click **Open With → AutoInstaller**
- GNOME Files (Nautilus) right-click script
- Double-click default handler for `.AppImage` and `.deb` files (can be toggled anytime inside the app)

## Usage

### Graphical Interface
- Open **AutoInstaller** from your application menu and drag & drop a file (or paste a download URL).
- Or **double-click** any `.AppImage` / `.deb` file.
- Or **right-click** any `.tar.gz` / `.tar.xz` / `.zip` / `.rpm` file → **Open With → AutoInstaller**.

### Command Line (CLI)

```bash
# Open the GUI
autoinstaller

# Install a local archive, AppImage, .deb, or .rpm to /opt (system-wide)
autoinstaller ~/Downloads/app.tar.gz

# Install to ~/.local/opt (user-only, no password required)
autoinstaller --scope user ~/Downloads/app.AppImage

# Download and install directly from a URL
autoinstaller https://example.com/app-linux-x86_64.tar.gz

# List apps managed by AutoInstaller
autoinstaller --list

# Change an installed app's icon
autoinstaller --set-icon myapp ~/Pictures/icon.svg

# Repair dock matching (StartupWMClass) and missing icon
autoinstaller --repair myapp

# Cleanly uninstall an app
autoinstaller --uninstall myapp
```

## Where Files Are Installed

| Scope | App Files | CLI Symlink | Desktop Entry | Icons |
| --- | --- | --- | --- | --- |
| **System** (default, via `pkexec`) | `/opt/<slug>` | `/usr/local/bin/<slug>` | `/usr/share/applications/` | `/usr/share/icons/hicolor/` |
| **User** (no root) | `~/.local/opt/<slug>` | `~/.local/bin/<slug>` | `~/.local/share/applications/` | `~/.local/share/icons/hicolor/` |

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
