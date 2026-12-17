#!/bin/sh
# Build bbcp.app and a disk image for this type of Mac in dist.
#
# Set VERSION for another version, and SIGN to the name of a signing identity.
set -eu
cd "$(dirname "$0")/../.."
version=${VERSION:-2.2}
machine=$(uname -m)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

[ -x .venv/bin/python ] || make gui-env
.venv/bin/pip install --quiet --disable-pip-version-check pyinstaller watchdog apprise certifi
cargo build --release --manifest-path bbcp-rs/Cargo.toml
[ -f remote-bbcp/linux-x86_64 ] && [ -f remote-bbcp/linux-aarch64 ] || make remote-bbcp

# macOS wants the icon in several sizes.
mkdir "$work/bbcp.iconset"
QT_QPA_PLATFORM=offscreen .venv/bin/python - "$work/bbcp.iconset" <<'PYTHON'
import sys

from PySide6 import QtWidgets

from bbcptui_app.gui.qt import QtCore, QtGui, QtSvg, svg

app = QtWidgets.QApplication([])
renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(svg("app").encode()))
for size in (16, 32, 128, 256, 512):
    for scale in (1, 2):
        picture = QtGui.QImage(size * scale, size * scale, QtGui.QImage.Format.Format_ARGB32)
        picture.fill(0)
        painter = QtGui.QPainter(picture)
        renderer.render(painter)
        painter.end()
        picture.save(f"{sys.argv[1]}/icon_{size}x{size}{'@2x' if scale == 2 else ''}.png")
PYTHON
iconutil -c icns -o "$work/bbcp.icns" "$work/bbcp.iconset"

root=$PWD
.venv/bin/pyinstaller --noconfirm --clean --log-level WARN --windowed --name bbcp \
    --osx-bundle-identifier io.github.krg3.bbcptui --icon "$work/bbcp.icns" \
    --paths "$root" --distpath "$work/out" --workpath "$work/build" --specpath "$work" \
    --exclude-module PyQt6 --exclude-module gi --exclude-module tkinter --exclude-module bbcptui_app.gui.gtk \
    --collect-submodules watchdog.observers --collect-all apprise --collect-data certifi \
    --add-binary "$root/bbcp-rs/target/release/bbcp:bin" --add-data "$root/remote-bbcp:remote-bbcp" \
    packaging/macos/start.py

app=$work/out/bbcp.app
set_info() {
    /usr/libexec/PlistBuddy -c "Set :$1 $3" "$app/Contents/Info.plist" 2>/dev/null ||
        /usr/libexec/PlistBuddy -c "Add :$1 $2 $3" "$app/Contents/Info.plist"
}
set_info CFBundleShortVersionString string "$version"
set_info CFBundleVersion string "$version"
set_info LSMinimumSystemVersion string \
    "$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET"))')"
set_info LSApplicationCategoryType string public.app-category.utilities
set_info NSLocalNetworkUsageDescription string "bbcp connects to the servers that you choose to copy files."
mkdir -p "$app/Contents/Resources/licenses"
cp bbcp-rs/COPYING bbcp-rs/COPYING.LESSER "$app/Contents/Resources/licenses/"
# The changes above made the signature invalid. Without an identity from Apple
# in SIGN, the new one only protects against damage.
codesign --force --deep --sign "${SIGN:--}" "$app"
codesign --verify --deep --strict "$app"

mkdir -p dist "$work/image"
cp -R "$app" "$work/image/"
if pgrep -f "^$root/dist/bbcp.app/Contents/" >/dev/null; then
    echo "dist/bbcp.app is running, so it stays as it is. The disk image has the new one." >&2
else
    rm -rf dist/bbcp.app
    cp -R "$app" dist/
fi
ln -s /Applications "$work/image/Applications"
image=dist/bbcp-$version-$machine.dmg
rm -f "$image"
# Give the disk the icon. That takes a file and a flag on the mounted disk, so
# the compressed image is made from a writable one.
cp "$work/bbcp.icns" "$work/image/.VolumeIcon.icns"
hdiutil create -quiet -volname "bbcp $version" -srcfolder "$work/image" -format UDRW "$work/bbcp.dmg"
mkdir "$work/mounted"
hdiutil attach -quiet -nobrowse -mountpoint "$work/mounted" "$work/bbcp.dmg"
xattr -wx com.apple.FinderInfo \
    "0000000000000000040000000000000000000000000000000000000000000000" "$work/mounted"
hdiutil detach -quiet "$work/mounted"
hdiutil convert -quiet -format UDZO -o "$image" "$work/bbcp.dmg"
# The file's own icon is kept beside its contents. Copies on a Mac have it, but
# downloads from the web do not.
osascript -l JavaScript - "$work/bbcp.icns" "$PWD/$image" <<'SCRIPT'
ObjC.import("AppKit")
function run([icon, file]) {
    const image = $.NSImage.alloc.initWithContentsOfFile(icon)
    if (!$.NSWorkspace.sharedWorkspace.setIconForFileOptions(image, file, 0)) throw new Error("could not set the icon")
}
SCRIPT
du -sh dist/bbcp.app "$image"
