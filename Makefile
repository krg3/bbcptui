PREFIX ?= /usr/local
APPDIR = $(PREFIX)/lib/bbcptui
DOCDIR = $(PREFIX)/share/doc/bbcptui

# The static build of bbcp-rs for this computer, from `make remote-bbcp`.
# Without it, the original C++ bbcp is built and installed instead.
RUST_BBCP = $(wildcard remote-bbcp/linux-$(shell uname -m))

.PHONY: all bbcp install clean

all: bbcp

bbcp:
	$(if $(RUST_BBCP),@echo "using $(RUST_BBCP)",$(MAKE) -C vendor/bbcp/src)

install: bbcp
	install -d "$(DESTDIR)$(APPDIR)/bbcptui_app/gui" "$(DESTDIR)$(APPDIR)/bbcptui_app/watch" \
		"$(DESTDIR)$(PREFIX)/share/applications" "$(DESTDIR)$(PREFIX)/share/metainfo" \
		"$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps" "$(DESTDIR)$(PREFIX)/bin" "$(DESTDIR)$(DOCDIR)"
	install -m755 bbcptui bbcptui-gui bbcptui-watch bbcpcli "$(DESTDIR)$(APPDIR)/"
	$(if $(RUST_BBCP),ln -sfn "$(RUST_BBCP)" "$(DESTDIR)$(APPDIR)/bbcp",\
		install -m755 "vendor/bbcp/bin/$$(cd vendor/bbcp/src && ../MakeSname)/bbcp" "$(DESTDIR)$(APPDIR)/bbcp")
	# The builds for servers, from `make remote-bbcp`. Without them, the app
	# uploads its own bbcp, which does not run on systems with an older glibc.
	if [ -d remote-bbcp ]; then \
		install -d "$(DESTDIR)$(APPDIR)/remote-bbcp" && \
		install -m755 remote-bbcp/linux-* "$(DESTDIR)$(APPDIR)/remote-bbcp/"; \
	else \
		echo "warning: no remote-bbcp folder, so servers with an older glibc will not work" >&2; \
	fi
	install -m644 bbcptui_app/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/"
	# For Help > About: from git in a checkout, else from the VERSION of a source package.
	{ packaging/version.sh 2>/dev/null || cat VERSION; } > "$(DESTDIR)$(APPDIR)/VERSION"
	chmod 644 "$(DESTDIR)$(APPDIR)/VERSION"
	install -m644 bbcptui_app/gui/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/gui/"
	install -m644 bbcptui_app/watch/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/watch/"
	install -m644 packaging/bbcptui.desktop "$(DESTDIR)$(PREFIX)/share/applications/bbcptui.desktop"
	# What software centers such as GNOME Software show about the app.
	install -m644 packaging/io.github.krg3.bbcptui.metainfo.xml "$(DESTDIR)$(PREFIX)/share/metainfo/"
	python3 bbcptui_app/gui/icons.py app > "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/bbcptui.svg"
	install -m644 README.md "$(DESTDIR)$(DOCDIR)/README.md"
	install -m644 bbcp-rs/COPYING.LESSER "$(DESTDIR)$(DOCDIR)/bbcp-COPYING.LESSER"
	install -m644 bbcp-rs/COPYING "$(DESTDIR)$(DOCDIR)/bbcp-LICENSE"
	$(if $(RUST_BBCP),,install -m644 vendor/bbcp/src/NetLogger.h "$(DESTDIR)$(DOCDIR)/NetLogger.h")
	ln -sfn ../lib/bbcptui/bbcptui "$(DESTDIR)$(PREFIX)/bin/bbcptui"
	ln -sfn ../lib/bbcptui/bbcptui-gui "$(DESTDIR)$(PREFIX)/bin/bbcptui-gui"
	ln -sfn ../lib/bbcptui/bbcptui-watch "$(DESTDIR)$(PREFIX)/bin/bbcptui-watch"
	ln -sfn ../lib/bbcptui/bbcpcli "$(DESTDIR)$(PREFIX)/bin/bbcpcli"

# Qt for the window, in a folder of its own, for systems without a package.
.PHONY: gui-env watch-env
gui-env: watch-env
	.venv/bin/pip install --upgrade PySide6-Essentials

# What bbcptui-watch needs, in the same folder.
watch-env:
	python3 -m venv .venv
	.venv/bin/pip install --upgrade watchdog apprise

# dist/bbcp-<version>-<architecture>.dmg, with everything the app needs.
.PHONY: macos
macos:
	packaging/macos/build.sh

# dist/bbcptui-<version>-windows-x64-setup.exe, built in Docker.
.PHONY: windows
windows:
	packaging/windows/build.sh

# Static Linux builds that the app uploads to servers without bbcp.
.PHONY: remote-bbcp
remote-bbcp:
	bbcp-rs/build-static.sh remote-bbcp

clean:
	$(MAKE) -C vendor/bbcp/src clean

# What the packages are made of. They contain the static builds, so that they
# need no libraries, and the source of these.
PACKAGED = Makefile README.md bbcptui bbcptui-gui bbcptui-watch bbcpcli bbcptui_app packaging/bbcptui.desktop packaging/io.github.krg3.bbcptui.metainfo.xml \
	remote-bbcp bbcp-rs debian/copyright

# The version of this checkout, from the names of its commits: see
# packaging/version.sh.
.PHONY: version
version:
	@packaging/version.sh

# Packages are made from a commit, with the builds of bbcp for that commit.
# Writes the version to VERSION, for the source of the packages.
.PHONY: release-check
release-check:
	@version=$$(packaging/version.sh --release) || exit 1; \
	test -x remote-bbcp/linux-x86_64 || { echo 'Run "make remote-bbcp" first' >&2; exit 1; }; \
	built=$$(cat remote-bbcp/VERSION 2>/dev/null); \
	test "$$built" = "$$version" && test "$$(remote-bbcp/linux-$$(uname -m) -#)" = "17.12.00.00.0.3-$$version" || \
		{ echo "remote-bbcp is from version $${built:-unknown}, not $$version. Run \"make remote-bbcp\" again." >&2; exit 1; }; \
	echo "$$version" > VERSION

.PHONY: package-source
package-source: release-check
	@tar --exclude='__pycache__' --exclude='bbcp-rs/target' -cf - VERSION $(PACKAGED)

# dist/bbcptui-<version>.tar.gz, and dist/bbcptui.spec to build it with.
.PHONY: rpm-source
rpm-source: release-check
	install -d dist
	version=$$(cat VERSION); \
	tar --exclude='__pycache__' --exclude='bbcp-rs/target' --transform="s,^,bbcptui-$$version/," \
		-czf "dist/bbcptui-$$version.tar.gz" VERSION $(PACKAGED) && \
	sed "s/@VERSION@/$$version/" packaging/rpm/bbcptui.spec > dist/bbcptui.spec

# Signs the packages of this version in dist, with the key in keys/private if
# there is one, else your own. dist/bbcptui-<version>.sha256 has their SHA-256,
# and bbcptui-<version>.sha256.asc is its signature. The Debian package is
# copied to dist from the folder above, where dpkg-buildpackage puts it. To check
# them, with the public key from keys/public:
#   gpg --import bbcptui-signing-key.asc
#   gpg --verify bbcptui-<version>.sha256.asc && sha256sum -c bbcptui-<version>.sha256
GPG = gpg $(if $(wildcard keys/private),--homedir "$(CURDIR)/keys/private")

.PHONY: sign
sign:
	@version=$$(packaging/version.sh) && install -d dist && \
	for deb in ../bbcptui_$${version}_*.deb; do [ ! -f "$$deb" ] || cp -n "$$deb" dist/; done; \
	cd dist && set -- $$(ls -d bbcptui-$${version}-* bbcptui-$${version}.tar.gz bbcptui_$${version}_* 2>/dev/null | grep -v '\.sha256'); \
	[ $$# -gt 0 ] || { echo "dist has no packages of version $$version" >&2; exit 1; }; \
	sha256sum -- "$$@" > "bbcptui-$$version.sha256" && \
	$(GPG) --batch --yes --armor --detach-sign "bbcptui-$$version.sha256" && \
	$(GPG) --verify "bbcptui-$$version.sha256.asc" "bbcptui-$$version.sha256" 2>/dev/null && \
	echo "Signed $$# files of version $$version in dist/bbcptui-$$version.sha256"
