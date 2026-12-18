//! Operating system calls that std does not cover.

use std::fs::File;
use std::io;
use std::path::Path;
#[cfg(unix)]
use std::path::PathBuf;

#[cfg(unix)]
use std::collections::HashMap;
#[cfg(unix)]
use std::ffi::{CStr, CString, OsStr};
#[cfg(unix)]
use std::os::fd::{AsRawFd, IntoRawFd, OwnedFd};
#[cfg(unix)]
use std::os::unix::ffi::OsStrExt;
#[cfg(unix)]
use std::sync::Mutex;

#[cfg(unix)]
use crate::msg::{io_fail, Res};

#[cfg(windows)]
pub use windows::*;

/// Make a directory and those above it, for this user alone where that can be said.
pub fn make_private_dirs(dir: &Path) -> io::Result<()> {
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
    builder.create(dir)
}

#[cfg(unix)]
fn check(result: libc::c_int) -> io::Result<()> {
    if result == 0 { Ok(()) } else { Err(io::Error::last_os_error()) }
}

#[cfg(unix)]
fn c_path(path: &Path) -> io::Result<CString> {
    Ok(CString::new(path.as_os_str().as_bytes())?)
}

#[cfg(unix)]
pub fn umask() -> u32 {
    // SAFETY: umask has no failure modes. It can only be read by setting it.
    unsafe {
        let mask = libc::umask(0);
        libc::umask(mask);
        u32::from(mask)
    }
}

#[cfg(unix)]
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

#[cfg(unix)]
pub fn home_dir() -> PathBuf {
    account().0
}

#[cfg(unix)]
pub fn user_name() -> Vec<u8> {
    account().1
}

#[cfg(unix)]
pub fn random_bytes<const N: usize>() -> Res<[u8; N]> {
    let mut bytes = [0u8; N];
    match File::open("/dev/urandom").and_then(|mut source| io::Read::read_exact(&mut source, &mut bytes)) {
        Ok(()) => Ok(bytes),
        Err(error) => io_fail(&error, "Config", "reading /dev/urandom"),
    }
}

#[cfg(unix)]
/// Group lookups use static storage, so one lock covers both directions.
static GROUP_NAMES: Mutex<Option<HashMap<u32, Vec<u8>>>> = Mutex::new(None);

#[cfg(unix)]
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

#[cfg(unix)]
pub fn group_id(name: &[u8]) -> Option<u32> {
    let name = CString::new(name).ok()?;
    let _guard = GROUP_NAMES.lock().unwrap();
    // SAFETY: the record is read before the lock is released.
    unsafe {
        let record = libc::getgrnam(name.as_ptr());
        (!record.is_null()).then(|| (*record).gr_gid)
    }
}

#[cfg(unix)]
/// Set the access and modification times, each as seconds and nanoseconds.
pub fn set_times(path: &Path, atime: (i64, u32), mtime: (i64, u32)) -> io::Result<()> {
    let path = c_path(path)?;
    let time = |(seconds, fraction): (i64, u32)| libc::timespec { tv_sec: seconds as _, tv_nsec: fraction.min(999_999_999) as _ };
    let times = [time(atime), time(mtime)];
    // SAFETY: the path is null terminated and times has the two entries needed.
    check(unsafe { libc::utimensat(libc::AT_FDCWD, path.as_ptr(), times.as_ptr(), 0) })
}

#[cfg(unix)]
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
#[cfg(all(unix, not(target_os = "linux")))]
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

#[cfg(unix)]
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

#[cfg(unix)]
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
    #[cfg(not(any(target_os = "linux", target_vendor = "apple")))]
    let _ = (socket, bytes);
}

#[cfg(unix)]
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

#[cfg(unix)]
pub fn parent_pid() -> i32 {
    // SAFETY: getppid cannot fail.
    unsafe { libc::getppid() }
}

#[cfg(unix)]
pub fn terminate(pid: u32) {
    // SAFETY: the caller has not reaped this child, so the pid is still its own.
    unsafe { libc::kill(pid as libc::pid_t, libc::SIGTERM) };
}

#[cfg(unix)]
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

/// The same functions for Windows.
#[cfg(windows)]
mod windows {
    use std::ffi::OsString;
    use std::fs::File;
    use std::io;
    use std::os::windows::ffi::OsStrExt as _;
    use std::os::windows::fs::OpenOptionsExt;
    use std::os::windows::io::{AsRawHandle, AsRawSocket};
    use std::path::{Path, PathBuf};
    use std::sync::OnceLock;
    use std::time::{Duration, SystemTime, UNIX_EPOCH};

    use windows_sys::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, WAIT_TIMEOUT};
    use windows_sys::Win32::Networking::WinSock::{WSAPoll, POLLRDNORM, POLLWRNORM, SOCKET, WSAPOLLFD};
    use windows_sys::Win32::Security::Cryptography::{BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG};
    use windows_sys::Win32::Storage::FileSystem::{GetDiskFreeSpaceExW, FILE_FLAG_BACKUP_SEMANTICS, FILE_WRITE_ATTRIBUTES};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
    };
    use windows_sys::Win32::System::Threading::{
        GetCurrentProcess, GetCurrentProcessId, GetProcessTimes, OpenProcess, TerminateProcess, WaitForSingleObject,
        PROCESS_SYNCHRONIZE, PROCESS_TERMINATE,
    };

    use super::Space;
    use crate::msg::{io_fail, Res};

    /// New files get the permissions Windows gives them.
    pub fn umask() -> u32 {
        0o022
    }

    pub fn home_dir() -> PathBuf {
        std::env::var_os("USERPROFILE").map_or_else(|| PathBuf::from("C:/"), PathBuf::from)
    }

    pub fn user_name() -> Vec<u8> {
        std::env::var("USERNAME").unwrap_or_else(|_| "anonymous".into()).into_bytes()
    }

    pub fn random_bytes<const N: usize>() -> Res<[u8; N]> {
        let mut bytes = [0u8; N];
        // SAFETY: the buffer and its length match.
        let status = unsafe {
            BCryptGenRandom(std::ptr::null_mut(), bytes.as_mut_ptr(), N as u32, BCRYPT_USE_SYSTEM_PREFERRED_RNG)
        };
        if status == 0 {
            Ok(bytes)
        } else {
            io_fail(&io::Error::other(format!("status {status:#x}")), "Config", "getting random numbers")
        }
    }

    /// Windows has no Unix groups.
    pub fn group_name(_: u32) -> Vec<u8> {
        b"users".to_vec()
    }

    pub fn set_times(path: &Path, atime: (i64, u32), mtime: (i64, u32)) -> io::Result<()> {
        let time = |(seconds, fraction): (i64, u32)| {
            UNIX_EPOCH + Duration::new(seconds.max(0) as u64, fraction.min(999_999_999))
        };
        // Folders open only with this flag.
        let file = File::options().access_mode(FILE_WRITE_ATTRIBUTES).custom_flags(FILE_FLAG_BACKUP_SEMANTICS).open(path)?;
        file.set_times(std::fs::FileTimes::new().set_accessed(time(atime)).set_modified(time(mtime)))
    }

    pub fn can_access(path: &Path, search: bool) -> bool {
        if search { std::fs::read_dir(path).is_ok() } else { File::open(path).is_ok() }
    }

    pub fn space(path: &Path) -> io::Result<Space> {
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain([0]).collect();
        let mut free = 0u64;
        // SAFETY: the path is null terminated and the counters may be null.
        let found = unsafe { GetDiskFreeSpaceExW(wide.as_ptr(), &mut free, std::ptr::null_mut(), std::ptr::null_mut()) };
        if found == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Space { block_size: 1, blocks_free: free, files_free: None })
    }

    /// Windows reports errors on writing, not on closing.
    pub fn close(file: File) -> io::Result<()> {
        drop(file);
        Ok(())
    }

    /// Writers on Windows keep others out with sharing modes instead.
    pub fn try_read_lock(_: &File) -> io::Result<bool> {
        Ok(true)
    }

    /// Wait until a socket can be read or written, for at most `wait`, or
    /// without a limit. Returns whether it can.
    pub fn wait_socket(socket: &impl AsRawSocket, write: bool, wait: Option<Duration>) -> io::Result<bool> {
        let mut entry = WSAPOLLFD {
            fd: socket.as_raw_socket() as SOCKET, events: if write { POLLWRNORM } else { POLLRDNORM }, revents: 0,
        };
        let millis = wait.map_or(-1, |wait| wait.as_millis().min(i32::MAX as u128) as i32);
        // SAFETY: WSAPoll is given one valid entry.
        match unsafe { WSAPoll(&mut entry, 1, millis) } {
            0 => Ok(false),
            1.. => Ok(true),
            _ => Err(io::Error::last_os_error()),
        }
    }

    pub fn wait_writable(socket: &std::net::TcpStream) {
        let _ = wait_socket(socket, true, None);
    }

    /// The process that started this one, while it runs. Windows does not give
    /// orphans a new parent, so this turns into 0 once the parent has ended.
    pub fn parent_pid() -> i32 {
        static PARENT: OnceLock<(u32, usize)> = OnceLock::new();
        let (pid, handle) = *PARENT.get_or_init(|| {
            let pid = find_parent().unwrap_or(0);
            // SAFETY: OpenProcess returns null or a handle that is kept open.
            let handle = if pid == 0 { std::ptr::null_mut() } else { unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) } };
            (pid, handle as usize)
        });
        if handle == 0 {
            return pid as i32;
        }
        // SAFETY: the handle stays open for the life of this process.
        let running = unsafe { WaitForSingleObject(handle as HANDLE, 0) } == WAIT_TIMEOUT;
        if running { pid as i32 } else { 0 }
    }

    fn find_parent() -> Option<u32> {
        // SAFETY: the snapshot is walked with a correctly sized entry and closed.
        unsafe {
            let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
            if snapshot.is_null() || snapshot as isize == -1 {
                return None;
            }
            let own = GetCurrentProcessId();
            let mut entry: PROCESSENTRY32W = std::mem::zeroed();
            entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
            let mut found = None;
            let mut more = Process32FirstW(snapshot, &mut entry) != 0;
            while more {
                if entry.th32ProcessID == own {
                    found = Some(entry.th32ParentProcessID);
                    break;
                }
                more = Process32NextW(snapshot, &mut entry) != 0;
            }
            CloseHandle(snapshot);
            found
        }
    }

    pub fn terminate(pid: u32) {
        // SAFETY: the handle is checked and closed.
        unsafe {
            let process = OpenProcess(PROCESS_TERMINATE, 0, pid);
            if !process.is_null() {
                TerminateProcess(process, 1);
                CloseHandle(process);
            }
        }
    }

    /// System and user CPU seconds used so far.
    pub fn cpu_seconds() -> (f64, f64) {
        let zero = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        let (mut created, mut ended, mut kernel, mut user) = (zero, zero, zero, zero);
        // SAFETY: all four times are written by the call.
        unsafe { GetProcessTimes(GetCurrentProcess(), &mut created, &mut ended, &mut kernel, &mut user) };
        let seconds = |time: FILETIME| (u64::from(time.dwHighDateTime) << 32 | u64::from(time.dwLowDateTime)) as f64 / 1e7;
        (seconds(kernel), seconds(user))
    }

    /// The name of this computer, for peers to connect back to.
    pub fn host_name() -> Option<String> {
        std::env::var_os("COMPUTERNAME").and_then(|name: OsString| name.into_string().ok())
    }

    /// The local time as year, month, day, hour, minute, and second.
    pub fn local_time() -> (i32, i32, i32, i32, i32, i32) {
        use windows_sys::Win32::System::SystemInformation::GetLocalTime;
        // SAFETY: GetLocalTime fills the zeroed structure.
        let now = unsafe {
            let mut now = std::mem::zeroed();
            GetLocalTime(&mut now);
            now
        };
        let _ = SystemTime::now();
        (now.wYear as i32, now.wMonth as i32, now.wDay as i32, now.wHour as i32, now.wMinute as i32, now.wSecond as i32)
    }

    #[allow(dead_code)]
    fn handle_of(file: &File) -> HANDLE {
        file.as_raw_handle() as HANDLE
    }
}
