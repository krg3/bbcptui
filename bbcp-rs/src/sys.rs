//! Operating system calls that std does not cover.

use std::collections::HashMap;
use std::ffi::{CStr, CString, OsStr};
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, IntoRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use crate::msg::{io_fail, Res};

fn check(result: libc::c_int) -> io::Result<()> {
    if result == 0 { Ok(()) } else { Err(io::Error::last_os_error()) }
}

fn c_path(path: &Path) -> io::Result<CString> {
    Ok(CString::new(path.as_os_str().as_bytes())?)
}

pub fn umask() -> u32 {
    // SAFETY: umask has no failure modes. It can only be read by setting it.
    unsafe {
        let mask = libc::umask(0);
        libc::umask(mask);
        u32::from(mask)
    }
}

/// The account's home directory and name. bbcp ignores $HOME and $USER.
fn account() -> (PathBuf, Vec<u8>) {
    // SAFETY: getpwuid returns null or a record that stays valid until the
    // next call. Only the main thread calls this, before starting others.
    unsafe {
        let record = libc::getpwuid(libc::geteuid());
        if record.is_null() {
            return ("/tmp".into(), b"anonymous".to_vec());
        }
        let home = CStr::from_ptr((*record).pw_dir).to_bytes();
        (OsStr::from_bytes(home).into(), CStr::from_ptr((*record).pw_name).to_bytes().to_vec())
    }
}

pub fn home_dir() -> PathBuf {
    account().0
}

pub fn user_name() -> Vec<u8> {
    account().1
}

pub fn random_bytes<const N: usize>() -> Res<[u8; N]> {
    let mut bytes = [0u8; N];
    match File::open("/dev/urandom").and_then(|mut source| io::Read::read_exact(&mut source, &mut bytes)) {
        Ok(()) => Ok(bytes),
        Err(error) => io_fail(&error, "Config", "reading /dev/urandom"),
    }
}

/// Group lookups use static storage, so one lock covers both directions.
static GROUP_NAMES: Mutex<Option<HashMap<u32, Vec<u8>>>> = Mutex::new(None);

pub fn group_name(gid: u32) -> Vec<u8> {
    let mut names = GROUP_NAMES.lock().unwrap();
    names.get_or_insert_default().entry(gid).or_insert_with(|| {
        // SAFETY: the record is copied before the lock is released.
        unsafe {
            let record = libc::getgrgid(gid);
            if record.is_null() {
                b"nogroup".to_vec()
            } else {
                CStr::from_ptr((*record).gr_name).to_bytes().to_vec()
            }
        }
    }).clone()
}

pub fn group_id(name: &[u8]) -> Option<u32> {
    let name = CString::new(name).ok()?;
    let _guard = GROUP_NAMES.lock().unwrap();
    // SAFETY: the record is read before the lock is released.
    unsafe {
        let record = libc::getgrnam(name.as_ptr());
        (!record.is_null()).then(|| (*record).gr_gid)
    }
}

/// Set the access and modification times, each as seconds and nanoseconds.
pub fn set_times(path: &Path, atime: (i64, u32), mtime: (i64, u32)) -> io::Result<()> {
    let path = c_path(path)?;
    let time = |(seconds, fraction): (i64, u32)| libc::timespec { tv_sec: seconds as _, tv_nsec: fraction.min(999_999_999) as _ };
    let times = [time(atime), time(mtime)];
    // SAFETY: the path is null terminated and times has the two entries needed.
    check(unsafe { libc::utimensat(libc::AT_FDCWD, path.as_ptr(), times.as_ptr(), 0) })
}

pub fn can_access(path: &Path, search: bool) -> bool {
    let mode = if search { libc::R_OK | libc::X_OK } else { libc::R_OK };
    // SAFETY: the path is null terminated.
    c_path(path).is_ok_and(|path| unsafe { libc::access(path.as_ptr(), mode) } == 0)
}

pub struct Space {
    pub block_size: u64,
    pub blocks_free: u64,
    /// `None` when the filesystem does not report file slots.
    pub files_free: Option<u64>,
}

#[cfg(target_os = "linux")]
#[allow(clippy::unnecessary_cast)] // Field widths differ between libcs.
pub fn space(path: &Path) -> io::Result<Space> {
    let path = c_path(path)?;
    // SAFETY: statvfs fills the zeroed structure.
    let info = unsafe {
        let mut info: libc::statvfs = std::mem::zeroed();
        check(libc::statvfs(path.as_ptr(), &mut info))?;
        info
    };
    let unit = if info.f_frsize != 0 { info.f_frsize } else { info.f_bsize };
    let reports_files = info.f_files != 0 || info.f_ffree != 0 || info.f_favail != 0;
    Ok(Space {
        block_size: unit as u64,
        blocks_free: info.f_bavail as u64,
        files_free: reports_files.then_some(info.f_favail as u64),
    })
}

/// Other systems have 32-bit counters in statvfs, so use statfs.
#[cfg(not(target_os = "linux"))]
#[allow(clippy::unnecessary_cast)]
pub fn space(path: &Path) -> io::Result<Space> {
    let path = c_path(path)?;
    // SAFETY: statfs fills the zeroed structure.
    let info = unsafe {
        let mut info: libc::statfs = std::mem::zeroed();
        check(libc::statfs(path.as_ptr(), &mut info))?;
        info
    };
    Ok(Space {
        block_size: info.f_bsize as u64,
        blocks_free: (info.f_bavail as i64).max(0) as u64,
        files_free: (info.f_files != 0).then_some((info.f_ffree as i64).max(0) as u64),
    })
}

/// Close a file and report errors such as an exceeded quota on NFS.
pub fn close(file: impl Into<OwnedFd>) -> io::Result<()> {
    // SAFETY: the descriptor is owned here and not used again.
    check(unsafe { libc::close(file.into().into_raw_fd()) })
}

/// Ask for I/O that bypasses the page cache. Returns whether the kernel then
/// requires aligned transfers.
#[cfg(target_os = "linux")]
pub fn set_direct(file: &File, on: bool) -> io::Result<bool> {
    // SAFETY: fcntl on an open descriptor.
    unsafe {
        let flags = libc::fcntl(file.as_raw_fd(), libc::F_GETFL);
        let flags = if on { flags | libc::O_DIRECT } else { flags & !libc::O_DIRECT };
        check(libc::fcntl(file.as_raw_fd(), libc::F_SETFL, flags))?;
    }
    Ok(on)
}

#[cfg(target_vendor = "apple")]
pub fn set_direct(file: &File, on: bool) -> io::Result<bool> {
    // SAFETY: fcntl on an open descriptor.
    check(unsafe { libc::fcntl(file.as_raw_fd(), libc::F_NOCACHE, libc::c_int::from(on)) })?;
    Ok(false)
}

#[cfg(not(any(target_os = "linux", target_vendor = "apple")))]
pub fn set_direct(_: &File, _: bool) -> io::Result<bool> {
    Ok(false)
}

/// Tell the kernel that a file will be read or written in order.
pub fn advise_sequential(_file: &File) {
    #[cfg(target_os = "linux")]
    // SAFETY: this only passes advice about an open descriptor.
    unsafe {
        libc::posix_fadvise(_file.as_raw_fd(), 0, 0, libc::POSIX_FADV_SEQUENTIAL);
    }
}

/// Try to take a shared lock on a whole file. False if a writer holds it.
pub fn try_read_lock(file: &File) -> io::Result<bool> {
    // SAFETY: an all-zero flock covers the whole file from its start.
    let result = unsafe {
        let mut lock: libc::flock = std::mem::zeroed();
        lock.l_type = libc::F_RDLCK as _;
        lock.l_whence = libc::SEEK_SET as _;
        libc::fcntl(file.as_raw_fd(), libc::F_SETLK, &lock)
    };
    if result != -1 {
        return Ok(true);
    }
    let error = io::Error::last_os_error();
    match error.raw_os_error() {
        Some(libc::EAGAIN | libc::EACCES | libc::EINTR) => Ok(false),
        _ => Err(error),
    }
}

/// Report a socket as writable only once little is waiting to be sent, so that
/// data is not committed to a slow connection long before it can leave.
pub fn limit_unsent(socket: &std::net::TcpStream, bytes: u32) {
    #[cfg(target_os = "linux")]
    const NOTSENT_LOWAT: libc::c_int = libc::TCP_NOTSENT_LOWAT;
    // From <netinet/tcp.h>. The libc crate does not have it for macOS.
    #[cfg(target_vendor = "apple")]
    const NOTSENT_LOWAT: libc::c_int = 0x201;
    #[cfg(any(target_os = "linux", target_vendor = "apple"))]
    // SAFETY: the option reads one int. Failure only costs some latency.
    unsafe {
        let bytes = bytes as libc::c_int;
        libc::setsockopt(
            socket.as_raw_fd(), libc::IPPROTO_TCP, NOTSENT_LOWAT, (&raw const bytes).cast(),
            size_of::<libc::c_int>() as libc::socklen_t,
        );
    }
}

/// Wait until a socket is writable or has failed.
pub fn wait_writable(socket: &std::net::TcpStream) {
    let mut poll = libc::pollfd { fd: socket.as_raw_fd(), events: libc::POLLOUT, revents: 0 };
    // SAFETY: poll is given one valid entry.
    while unsafe { libc::poll(&mut poll, 1, -1) } < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {}
}

/// Bytes written to a socket that the other host has not acknowledged yet.
#[cfg(target_os = "linux")]
pub fn unacknowledged(socket: &std::net::TcpStream) -> io::Result<usize> {
    let mut bytes: libc::c_int = 0;
    // SAFETY: the request writes one int.
    check(unsafe { libc::ioctl(socket.as_raw_fd(), libc::TIOCOUTQ, &mut bytes) })?;
    Ok(bytes as usize)
}

#[cfg(target_vendor = "apple")]
pub fn unacknowledged(socket: &std::net::TcpStream) -> io::Result<usize> {
    let mut bytes: libc::c_int = 0;
    let mut length = size_of::<libc::c_int>() as libc::socklen_t;
    // SAFETY: the option writes one int, and length says so.
    check(unsafe {
        libc::getsockopt(socket.as_raw_fd(), libc::SOL_SOCKET, libc::SO_NWRITE, (&raw mut bytes).cast(), &mut length)
    })?;
    Ok(bytes as usize)
}

#[cfg(not(any(target_os = "linux", target_vendor = "apple")))]
pub fn unacknowledged(_: &std::net::TcpStream) -> io::Result<usize> {
    Ok(0)
}

pub fn parent_pid() -> i32 {
    // SAFETY: getppid cannot fail.
    unsafe { libc::getppid() }
}

pub fn terminate(pid: u32) {
    // SAFETY: the caller has not reaped this child, so the pid is still its own.
    unsafe { libc::kill(pid as libc::pid_t, libc::SIGTERM) };
}

/// System and user CPU seconds used so far.
pub fn cpu_seconds() -> (f64, f64) {
    // SAFETY: getrusage fills the zeroed structure.
    let usage = unsafe {
        let mut usage: libc::rusage = std::mem::zeroed();
        libc::getrusage(libc::RUSAGE_SELF, &mut usage);
        usage
    };
    let seconds = |time: libc::timeval| time.tv_sec as f64 + time.tv_usec as f64 / 1e6;
    (seconds(usage.ru_stime), seconds(usage.ru_utime))
}
