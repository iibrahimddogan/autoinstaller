#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "AutoInstaller masaüstü entegrasyonu kuruluyor..."
PYTHONPATH="${PROJECT_DIR}${PYTHONPATH:+:$PYTHONPATH}" python3 -m autoinstaller --integrate

echo ""
echo "Kurulum tamamlandı!"
echo "Artık:"
echo "  1) Uygulama menüsünden 'AutoInstaller' uygulamasını açabilirsiniz."
echo "  2) İndirdiğiniz .AppImage dosyalarına ÇİFT TIKLAYARAK otomatik kurabilirsiniz."
echo "  3) .tar.gz / .tar.xz / .zip / .rpm dosyalarına SAĞ TIKLAYIP 'Birlikte Aç -> AutoInstaller'"
echo "     veya 'Betikler -> AutoInstaller ile Kur' diyebilirsiniz."
echo "  4) Terminalden 'autoinstaller dosya.tar.gz' şeklinde kullanabilirsiniz."
