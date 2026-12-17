# Build from a bbcptui source checkout with makepkg.
pkgname=bbcptui
pkgver=1.5
pkgrel=1
pkgdesc='Dual-pane terminal file browser and transfer queue for bbcp'
arch=('x86_64')
url='https://github.com/krg3/bbcptui'
license=('LicenseRef-bbcptui' 'LGPL-3.0-or-later' 'GPL-3.0-only' 'LicenseRef-NetLogger')
depends=('glibc' 'gcc-libs' 'openssl' 'zlib' 'python>=3.10' 'openssh' 'findutils' 'libnsl' 'python-watchdog')
optdepends=('python-gobject: graphical version with GTK' 'gtk4: graphical version with GTK'
            'pyside6: graphical version with Qt'
            'apprise: reports through services such as ntfy and Telegram')
options=('!debug')

prepare() {
    mkdir -p "$srcdir/$pkgname"
    tar -C "$startdir" --exclude='__pycache__' --exclude='*.i' \
        --exclude='vendor/bbcp/bin' --exclude='vendor/bbcp/obj' \
        -cf - Makefile README.md bbcptui bbcptui-gui bbcptui-watch bbcptui_app packaging/bbcptui.desktop vendor/bbcp debian/copyright |
        tar -C "$srcdir/$pkgname" -xf -
}

build() {
    cd "$srcdir/$pkgname"
    make
}

package() {
    cd "$srcdir/$pkgname"
    make install PREFIX=/usr DESTDIR="$pkgdir"
    install -Dm644 debian/copyright "$pkgdir/usr/share/licenses/$pkgname/copyright"
}
