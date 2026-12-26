Name:           bbcptui
# make rpm-source fills in the version, in dist/bbcptui.spec.
Version:        @VERSION@
Release:        1%{?dist}
Summary:        Copy files to and from servers fast, over several connections
License:        GPL-3.0-only AND LGPL-3.0-or-later
URL:            https://github.com/krg3/bbcptui
Source0:        %{name}-%{version}.tar.gz
ExclusiveArch:  x86_64

BuildRequires:  make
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
# There is no package of watchdog for this Python. bbcp-watch says how to get it.
%else
%global python_bin /usr/bin/python3
BuildRequires:  python3 >= 3.10
Requires:       python3 >= 3.10
Requires:       python3-watchdog
%endif
%global __brp_python_bytecompile %{nil}
# The builds of bbcp are static, and one is for another architecture.
%global debug_package %{nil}
%global __strip /bin/true

%description
Browse the files on your computer and on a server side by side, and copy
between them with bbcp, which sends each copy over several connections at
once. Large files and folders arrive much faster than with scp or SFTP.
Logins and encryption go through SSH.

Copies are queued, can be paused, and continue where they stopped. Folders
are compared with the other side first, so that only what is missing is
copied. Copies can be checked with SHA-256 on both sides. A watcher sends
what arrives in folders to a server, also when the window is closed.

There is a graphical interface, with GTK or Qt, and one for the terminal.
The package includes its own bbcp, and puts it on servers that lack it.

%prep
%autosetup
sed -i '1c#!%{python_bin}' bbcp-tui bbcp-gui bbcp-watch bbcp-cli

%build
# The source has static builds of bbcp-rs, from `make remote-bbcp`.

%install
%make_install PREFIX=%{_prefix}
rm -f "%{buildroot}%{_docdir}/%{name}/bbcp-LICENSE" \
      "%{buildroot}%{_docdir}/%{name}/bbcp-COPYING.LESSER"

%check
%{python_bin} -c 'import curses'
"%{buildroot}%{_bindir}/bbcp-tui" --help
"%{buildroot}%{_bindir}/bbcp-cli" --help >/dev/null
test "$("%{buildroot}%{_prefix}/lib/%{name}/bbcp" -#)" = 17.12.00.00.0.3-%{version}

%files
%license LICENSE.md bbcp-rs/COPYING bbcp-rs/COPYING.LESSER debian/copyright
%{_bindir}/bbcp-tui
%{_bindir}/bbcp-gui
%{_bindir}/bbcp-watch
%{_bindir}/bbcp-cli
%{_datadir}/applications/bbcptui.desktop
%{_metainfodir}/io.github.krg3.bbcptui.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/bbcptui.svg
%dir %{_prefix}/lib/%{name}
%{_prefix}/lib/%{name}/bbcp-tui
%{_prefix}/lib/%{name}/bbcp-gui
%{_prefix}/lib/%{name}/bbcp-watch
%{_prefix}/lib/%{name}/bbcp-cli
%{_prefix}/lib/%{name}/bbcp
%{_prefix}/lib/%{name}/VERSION
%{_prefix}/lib/%{name}/remote-bbcp/
%{_prefix}/lib/%{name}/bbcptui_app/
%dir %{_docdir}/%{name}
%doc %{_docdir}/%{name}/README.md

%changelog
* Fri Dec 18 2026 Kyle Grablander <kyle.grablander@gmail.com> - 2.6+3-1
- Show an icon for the kind of each file in the lists.

* Fri Dec 18 2026 Kyle Grablander <kyle.grablander@gmail.com> - 2.6+1-1
- Sign the packages. The public key is in keys/public.

* Fri Dec 18 2026 Kyle Grablander <kyle.grablander@gmail.com> - 2.6-1
- Take the version from the commit, and carry it in the builds of bbcp.
- Update bbcp on servers when this version is newer, and check its SHA-256.
- Pause copies, and copy only what is missing in folders already there.
- Open local files with the default application, from the context menu.

* Thu Dec 17 2026 Kyle Grablander <kyle.grablander@gmail.com> - 2.5+4-1
- Use the Rust version of bbcp, which encrypts copies and needs no libraries.
- Include builds of it for x86_64 and ARM servers.
- Add a graphical version and watched folders.

* Wed Dec 09 2026 Kyle Grablander <kyle.grablander@gmail.com> - 1.5-1
- Stream folders with tar, add compression, verify options, and 32 streams.

* Tue Dec 08 2026 Kyle Grablander <kyle.grablander@gmail.com> - 1.1-2
- Package bbcptui with bbcp 17.12.00.00.0 for Fedora and Enterprise Linux.
