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
		"$(DESTDIR)$(PREFIX)/share/applications" \
		"$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps" "$(DESTDIR)$(PREFIX)/bin" "$(DESTDIR)$(DOCDIR)"
	install -m755 bbcptui bbcptui-gui bbcptui-watch "$(DESTDIR)$(APPDIR)/"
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
	install -m644 bbcptui_app/gui/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/gui/"
	install -m644 bbcptui_app/watch/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/watch/"
	install -m644 packaging/bbcptui.desktop "$(DESTDIR)$(PREFIX)/share/applications/bbcptui.desktop"
	python3 bbcptui_app/gui/icons.py app > "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/bbcptui.svg"
	install -m644 README.md "$(DESTDIR)$(DOCDIR)/README.md"
	install -m644 bbcp-rs/COPYING.LESSER "$(DESTDIR)$(DOCDIR)/bbcp-COPYING.LESSER"
	install -m644 bbcp-rs/COPYING "$(DESTDIR)$(DOCDIR)/bbcp-LICENSE"
	$(if $(RUST_BBCP),,install -m644 vendor/bbcp/src/NetLogger.h "$(DESTDIR)$(DOCDIR)/NetLogger.h")
	ln -sfn ../lib/bbcptui/bbcptui "$(DESTDIR)$(PREFIX)/bin/bbcptui"
	ln -sfn ../lib/bbcptui/bbcptui-gui "$(DESTDIR)$(PREFIX)/bin/bbcptui-gui"
	ln -sfn ../lib/bbcptui/bbcptui-watch "$(DESTDIR)$(PREFIX)/bin/bbcptui-watch"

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

# Static Linux builds that the app uploads to servers without bbcp.
.PHONY: remote-bbcp
remote-bbcp:
	bbcp-rs/build-static.sh remote-bbcp

clean:
	$(MAKE) -C vendor/bbcp/src clean

# What the packages are made of. They contain the static builds, so that they
# need no libraries, and the source of these.
PACKAGED = Makefile README.md bbcptui bbcptui-gui bbcptui-watch bbcptui_app packaging/bbcptui.desktop \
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

# dist/SHA256SUMS, signed with your GPG key as dist/SHA256SUMS.asc. Check
# them with: gpg --verify SHA256SUMS.asc && sha256sum -c SHA256SUMS
.PHONY: sign
sign:
	cd dist && find . -maxdepth 1 -type f ! -name 'SHA256SUMS*' -printf '%f\n' | sort | \
		xargs -r -d '\n' sha256sum -- > SHA256SUMS && gpg --armor --detach-sign --yes SHA256SUMS
	@echo "Signed dist/SHA256SUMS"
