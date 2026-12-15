PREFIX ?= /usr/local
APPDIR = $(PREFIX)/lib/bbcptui
DOCDIR = $(PREFIX)/share/doc/bbcptui

.PHONY: all bbcp install clean

all: bbcp

bbcp:
	$(MAKE) -C vendor/bbcp/src

install: bbcp
	install -d "$(DESTDIR)$(APPDIR)/bbcptui_app" "$(DESTDIR)$(PREFIX)/bin" "$(DESTDIR)$(DOCDIR)"
	install -m755 bbcptui "$(DESTDIR)$(APPDIR)/bbcptui"
	install -m755 "vendor/bbcp/bin/$$(cd vendor/bbcp/src && ../MakeSname)/bbcp" "$(DESTDIR)$(APPDIR)/bbcp"
	install -m644 bbcptui_app/*.py "$(DESTDIR)$(APPDIR)/bbcptui_app/"
	install -m644 README.md "$(DESTDIR)$(DOCDIR)/README.md"
	install -m644 vendor/bbcp/src/COPYING.LESSER "$(DESTDIR)$(DOCDIR)/bbcp-COPYING.LESSER"
	install -m644 vendor/bbcp/LICENSE "$(DESTDIR)$(DOCDIR)/bbcp-LICENSE"
	install -m644 vendor/bbcp/src/NetLogger.h "$(DESTDIR)$(DOCDIR)/NetLogger.h"
	ln -sfn ../lib/bbcptui/bbcptui "$(DESTDIR)$(PREFIX)/bin/bbcptui"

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
		Makefile README.md bbcptui bbcptui_app vendor/bbcp debian/copyright
