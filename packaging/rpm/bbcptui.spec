Name:           bbcptui
Version:        1.5
Release:        1%{?dist}
Summary:        Dual-pane terminal file browser and transfer queue for bbcp
License:        LicenseRef-bbcptui AND LGPL-3.0-or-later AND GPL-3.0-only AND LicenseRef-NetLogger
URL:            https://github.com/krg3/bbcptui
Source0:        %{name}-%{version}.tar.gz
ExclusiveArch:  x86_64

BuildRequires:  gcc-c++
BuildRequires:  make
BuildRequires:  openssl-devel
BuildRequires:  zlib-devel
BuildRequires:  redhat-rpm-config
%if 0%{?fedora} >= 45
BuildRequires:  /usr/bin/add-det
BuildRequires:  /usr/bin/linkdupes
%endif
Requires:       openssh-clients
Requires:       findutils
# Either of these adds the graphical version.
Suggests:       (python3-gobject and gtk4)
Suggests:       python3-pyside6
Suggests:       apprise

%if 0%{?rhel} == 9
%global python_bin /usr/bin/python3.12
BuildRequires:  python3.12
Requires:       python3.12
# There is no package of watchdog for this Python. bbcptui-watch says how to get it.
%else
%global python_bin /usr/bin/python3
BuildRequires:  python3 >= 3.10
Requires:       python3 >= 3.10
Requires:       python3-watchdog
%endif
%global __brp_python_bytecompile %{nil}

%description
Browse local and SSH directories, queue file and directory transfers, and
track live output in a Midnight Commander-inspired terminal interface.
The package includes a private copy of the bbcp transfer engine.

%prep
%autosetup
sed -i '1c#!%{python_bin}' bbcptui bbcptui-gui bbcptui-watch

%build
%make_build LNXLIBS64="-lpthread -lrt -lz -lcrypto"

%install
%make_install PREFIX=%{_prefix} LNXLIBS64="-lpthread -lrt -lz -lcrypto"
rm -f "%{buildroot}%{_docdir}/%{name}/bbcp-LICENSE" \
      "%{buildroot}%{_docdir}/%{name}/bbcp-COPYING.LESSER" \
      "%{buildroot}%{_docdir}/%{name}/NetLogger.h"

%check
%{python_bin} -c 'import curses'
"%{buildroot}%{_bindir}/bbcptui" --help
test "$("%{buildroot}%{_prefix}/lib/%{name}/bbcp" -#)" = 17.12.00.00.0

%files
%license vendor/bbcp/LICENSE vendor/bbcp/src/COPYING.LESSER vendor/bbcp/src/NetLogger.h debian/copyright
%{_bindir}/bbcptui
%{_bindir}/bbcptui-gui
%{_bindir}/bbcptui-watch
%{_datadir}/applications/bbcptui.desktop
%{_datadir}/icons/hicolor/scalable/apps/bbcptui.svg
%dir %{_prefix}/lib/%{name}
%{_prefix}/lib/%{name}/bbcptui
%{_prefix}/lib/%{name}/bbcptui-gui
%{_prefix}/lib/%{name}/bbcptui-watch
%{_prefix}/lib/%{name}/bbcp
%{_prefix}/lib/%{name}/bbcptui_app/
%dir %{_docdir}/%{name}
%doc %{_docdir}/%{name}/README.md

%changelog
* Wed Dec 09 2026 Kyle Grablander <kyle.grablander@gmail.com> - 1.5-1
- Stream folders with tar, add compression, verify options, and 32 streams.

* Tue Dec 08 2026 Kyle Grablander <kyle.grablander@gmail.com> - 1.1-2
- Package bbcptui with bbcp 17.12.00.00.0 for Fedora and Enterprise Linux.
