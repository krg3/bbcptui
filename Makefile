PREFIX ?= /usr/local
APPDIR = $(PREFIX)/lib/bbcptui
DOCDIR = $(PREFIX)/share/doc/bbcptui

.PHONY: all bbcp install clean

all: bbcp

bbcp:
	$(MAKE) -C vendor/bbcp/src

install: bbcp
	install -d "$(DESTDIR)$(APPDIR)/bbcptui_app/gui" "$(DESTDIR)$(APPDIR)/bbcptui_app/watch" \
		"$(DESTDIR)$(PREFIX)/share/applications" \
		"$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps" "$(DESTDIR)$(PREFIX)/bin" "$(DESTDIR)$(DOCDIR)"
	install -m755 bbcptui bbcptui-gui bbcptui-watch "$(DESTDIR)$(APPDIR)/"
	install -m755 "vendor/bbcp/bin/$$(cd vendor/bbcp/src && ../MakeSname)/bbcp" "$(DESTDIR)$(APPDIR)/bbcp"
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
	install -m644 vendor/bbcp/src/COPYING.LESSER "$(DESTDIR)$(DOCDIR)/bbcp-COPYING.LESSER"
	install -m644 vendor/bbcp/LICENSE "$(DESTDIR)$(DOCDIR)/bbcp-LICENSE"
	install -m644 vendor/bbcp/src/NetLogger.h "$(DESTDIR)$(DOCDIR)/NetLogger.h"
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

.PHONY: rpm-source
rpm-source:
	install -d dist
	version=$$(awk '/^Version:/ { print $$2; exit }' packaging/rpm/bbcptui.spec); \
	tar --exclude='__pycache__' --exclude='*.i' \
		--exclude='vendor/bbcp/bin' --exclude='vendor/bbcp/obj' \
		--transform="s,^,bbcptui-$$version/," \
		-czf "dist/bbcptui-$$version.tar.gz" \
		Makefile README.md bbcptui bbcptui-gui bbcptui-watch bbcptui_app packaging/bbcptui.desktop vendor/bbcp debian/copyright
