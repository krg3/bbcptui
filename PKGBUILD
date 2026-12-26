# Build from a bbcptui source checkout with makepkg, after `make remote-bbcp`.
pkgname=bbcptui
# The version comes from the names of the commits.
pkgver=$(packaging/version.sh 2>/dev/null || echo 0)
pkgrel=1
pkgdesc='Copy files to and from servers fast, over several connections'
arch=('x86_64')
url='https://github.com/krg3/bbcptui'
license=('GPL-3.0-only' 'LGPL-3.0-or-later')
depends=('python>=3.10' 'openssh' 'findutils' 'python-watchdog')
optdepends=('python-gobject: graphical version with GTK' 'gtk4: graphical version with GTK'
            'pyside6: graphical version with Qt'
            'apprise: reports through services such as ntfy and Telegram')
# The builds of bbcp are static, and one is for another architecture.
options=('!debug' '!strip')

prepare() {
    mkdir -p "$srcdir/$pkgname"
    make -s -C "$startdir" package-source > "$srcdir/source.tar"
    tar -C "$srcdir/$pkgname" -xf "$srcdir/source.tar"
}

package() {
    cd "$srcdir/$pkgname"
    make install PREFIX=/usr DESTDIR="$pkgdir"
    install -Dm644 debian/copyright "$pkgdir/usr/share/licenses/$pkgname/copyright"
    install -Dm644 LICENSE.md "$pkgdir/usr/share/licenses/$pkgname/LICENSE.md"
}
