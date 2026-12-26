#!/bin/sh
# Builds the Windows version on Linux, in Docker:
# dist/bbcptui-<version>-windows-x64-setup.exe, for Windows 10 and later.
#
# It brings its own Python, the embeddable one from python.org, with the
# packages of requirements.txt, bbcp for Windows, and the static Linux builds
# of bbcp for servers from "make remote-bbcp". Downloads are checked against
# the hashes here and in requirements.txt. After a change of requirements.in,
# UPDATE=1 pins the packages anew.
#
# Like the other packages, this refuses uncommitted changes, since they have
# no version. RELEASE=<version> overrides that for testing, and OUTPUT=<folder>
# puts the installer somewhere else than dist.
set -eu

PYTHON_VERSION=3.13.17
PYTHON_SHA256=9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38
IMAGE=bbcptui-build

if [ "${1:-}" != --inside ]; then
    cd "$(dirname "$0")/../.."
    release=${RELEASE:-$(packaging/version.sh --release)}
    case "$release" in
        *[!0-9.+]*|"") echo "build.sh: not a version: $release" >&2; exit 1;;
    esac
    [ -x remote-bbcp/linux-x86_64 ] || { echo 'build.sh: run "make remote-bbcp" first' >&2; exit 1; }
    built=$(cat remote-bbcp/VERSION 2>/dev/null || true)
    if [ "$built" != "$release" ]; then
        [ -n "${RELEASE:-}" ] || {
            echo "build.sh: remote-bbcp is from version ${built:-unknown}, not $release. Run \"make remote-bbcp\" again." >&2
            exit 1
        }
        echo "build.sh: warning: remote-bbcp is from version ${built:-unknown}, not $release" >&2
    fi
    output=${OUTPUT:-dist}
    mkdir -p "$output" build/windows
    output=$(cd "$output" && pwd)
    docker build -q -t "$IMAGE" packaging/build >/dev/null
    docker run --rm --user "$(id -u):$(id -g)" -e HOME=/cache/home -e RELEASE="$release" -e UPDATE="${UPDATE:-}" \
        -v "$PWD:/src:ro" -v "$PWD/build/windows:/cache" -v "$output:/out" -w /src \
        "$IMAGE" sh packaging/windows/build.sh --inside
    if [ -n "${UPDATE:-}" ]; then
        cp build/windows/requirements.txt packaging/windows/requirements.txt
        echo "Pinned the packages in packaging/windows/requirements.txt. Check the changes, then build again."
    fi
    exit 0
fi

# From here on, this runs in the container, with the checkout in /src, which it
# does not change, and what it keeps between builds in /cache.
export CARGO_HOME=/cache/cargo CARGO_TARGET_DIR=/cache/target
target=x86_64-pc-windows-gnu
downloads=/cache/downloads
work=/cache/work
mkdir -p "$downloads/wheels" "$HOME"

# The packages, in hash-checking mode, so that a changed file is refused.
pip() {
    python3 -m pip download --quiet --disable-pip-version-check --only-binary=:all: --platform win_amd64 \
        --python-version 3.13 --implementation cp --dest "$downloads/wheels" "$@"
}
if [ -n "$UPDATE" ]; then
    fresh=$(mktemp -d)
    python3 -m pip download --quiet --disable-pip-version-check --only-binary=:all: --platform win_amd64 \
        --python-version 3.13 --implementation cp --dest "$fresh" -r packaging/windows/requirements.in
    python3 - "$fresh" /cache/requirements.txt <<'PYTHON'
import hashlib, pathlib, sys
lines = ["# Made by UPDATE=1 packaging/windows/build.sh from requirements.in. Do not edit.\n"]
for wheel in sorted(pathlib.Path(sys.argv[1]).glob("*.whl"), key=lambda path: path.name.lower()):
    name, version = wheel.name.split("-")[:2]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    lines.append(f"{name}=={version} --hash=sha256:{digest}\n")
pathlib.Path(sys.argv[2]).write_text("".join(lines))
PYTHON
    cp "$fresh"/*.whl "$downloads/wheels/"
    exit 0
fi
pip --no-deps --require-hashes -r packaging/windows/requirements.txt

archive=$downloads/python-$PYTHON_VERSION-embed-amd64.zip
if [ ! -f "$archive" ]; then
    curl -fsSL -o "$archive.part" "https://www.python.org/ftp/python/$PYTHON_VERSION/python-$PYTHON_VERSION-embed-amd64.zip"
    mv "$archive.part" "$archive"
fi
echo "$PYTHON_SHA256  $archive" | sha256sum -c --quiet

# The programs.
export BBCP_VERSION="17.12.00.00.0.3-$RELEASE"
cargo build --quiet --locked --release --target "$target" --manifest-path bbcp-rs/Cargo.toml
rm -rf "$work"
mkdir -p "$work/icon"
python3 bbcptui_app/gui/icons.py app > "$work/icon/app.svg"
for size in 16 20 24 32 40 48 64 128 256; do
    rsvg-convert -w "$size" -h "$size" -o "$work/icon/$size.png" "$work/icon/app.svg"
done
icotool -c -o "$work/bbcptui.ico" "$work"/icon/*.png
BBCPTUI_ICON="$work/bbcptui.ico" BBCPTUI_VERSION="$RELEASE" \
    cargo build --quiet --locked --release --target "$target" --manifest-path packaging/windows/launcher/Cargo.toml

# What gets installed.
stage=$work/bbcptui
mkdir -p "$stage/python" "$stage/app/remote-bbcp" "$stage/licenses"
for program in bbcp-gui bbcp-cli bbcp-watch bbcptui-ssh; do
    cp "$CARGO_TARGET_DIR/$target/release/$program.exe" "$stage/"
done
cp "$work/bbcptui.ico" "$stage/"
unzip -q "$archive" -d "$stage/python"
# The search path of this Python. The app is in ..\app.
short=$(echo "$PYTHON_VERSION" | cut -d. -f1,2 | tr -d .)
printf '%s\r\n' "python$short.zip" . 'Lib\site-packages' '..\app' 'import site' > "$stage/python/python$short._pth"
python3 - "$stage/python/Lib/site-packages" "$downloads/wheels" packaging/windows/requirements.txt <<'PYTHON'
import pathlib, re, sys, zipfile
site, wheels, pins = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]).read_text()
normal = lambda name: re.sub(r"[-_.]+", "-", name).lower()
wanted = {normal(line.split("==")[0]): line.split("==")[1].split()[0] for line in pins.splitlines() if "==" in line}
for wheel in wheels.glob("*.whl"):
    name, version = wheel.name.split("-")[:2]
    if wanted.get(normal(name)) == version:
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(site)
        del wanted[normal(name)]
if wanted:
    sys.exit(f"build.sh: missing packages: {wanted}")
PYTHON
# Only the parts of Qt that the window uses: QtCore, QtGui, QtWidgets and
# QtSvg, with what they load. Everything else goes, also what a later PySide6
# adds. The window is in English, so Qt's translations go too: with them, its
# own buttons would be in the language of the system.
(
    cd "$stage/python/Lib/site-packages/PySide6"
    rm -rf qml include typesystems glue scripts metatypes resources doc examples translations
    keep=" Qt6Core.dll Qt6Gui.dll Qt6Widgets.dll Qt6Svg.dll QtCore.pyd QtGui.pyd QtWidgets.pyd QtSvg.pyd pyside6.abi3.dll \
        msvcp140.dll msvcp140_1.dll msvcp140_2.dll vcruntime140.dll vcruntime140_1.dll "
    for file in ./*.dll ./*.pyd ./*.exe ./*.lib ./*.pyi; do
        case "$keep" in *" ${file#./} "*) ;; *) rm -f "$file";; esac
    done
    # Plugins: the Windows platform and style, and SVG for the icons.
    find plugins -type f ! -path 'plugins/platforms/qwindows.dll' ! -path 'plugins/styles/*' \
        ! -path 'plugins/imageformats/qsvg.dll' ! -path 'plugins/imageformats/qico.dll' \
        ! -path 'plugins/iconengines/qsvgicon.dll' -delete
    find plugins -type d -empty -delete
    for module in QtCore QtGui QtWidgets QtSvg; do
        test -f "$module.pyd" || { echo "build.sh: PySide6 has no $module.pyd" >&2; exit 1; }
    done
)
# Messages of Apprise in other languages, and lists of the files in packages,
# which nothing needs to run.
rm -rf "$stage/python/Lib/site-packages/apprise/i18n"
find "$stage/python/Lib/site-packages" -path '*.dist-info/RECORD' -delete
find "$stage/python" -name __pycache__ -prune -exec rm -rf {} +
# The app, with the bbcp it runs here and the ones for servers.
(cd /src && find bbcptui_app -name '*.py') | while read -r file; do
    mkdir -p "$stage/app/$(dirname "$file")"
    cp "/src/$file" "$stage/app/$file"
done
cp "$CARGO_TARGET_DIR/$target/release/bbcp.exe" "$stage/app/"
cp remote-bbcp/linux-* "$stage/app/remote-bbcp/"
echo "$RELEASE" > "$stage/app/VERSION"
cp README.md "$stage/README.md"
cp LICENSE.md "$stage/licenses/bbcptui-LICENSE.txt"
cp bbcp-rs/COPYING "$stage/licenses/bbcp-LICENSE.txt"
cp bbcp-rs/COPYING.LESSER "$stage/licenses/bbcp-COPYING.LESSER.txt"
cp "$stage/python/LICENSE.txt" "$stage/licenses/Python-LICENSE.txt"

makensis -V2 -DVERSION="$RELEASE" -DNUMBERS="$(echo "$RELEASE" | awk -F'[.+]' '{ printf "%d.%d.%d.%d", $1, $2, $3, $4 }')" \
    -DSTAGE="$stage" -DOUTFILE="/out/bbcptui-$RELEASE-windows-x64-setup.exe" packaging/windows/installer.nsi
ls -l "/out/bbcptui-$RELEASE-windows-x64-setup.exe"
