//! What differs between Unix and Windows, outside of `sys`.
//!
//! On Unix these are the standard extensions. Windows has no byte paths, file
//! modes, or positioned I/O by those names, so they are made from what it has.

#[cfg(unix)]
pub use std::os::unix::ffi::{OsStrExt, OsStringExt};

#[cfg(windows)]
pub use windows::{OsStrExt, OsStringExt};

use std::fs::{File, Metadata, OpenOptions};
use std::io;
use std::process::{Command, Stdio};

/// Write all of `buffer` at `offset` without moving a shared position.
pub fn write_all_at(file: &File, buffer: &[u8], offset: u64) -> io::Result<()> {
    #[cfg(unix)]
    return std::os::unix::fs::FileExt::write_all_at(file, buffer, offset);
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        let (mut buffer, mut offset) = (buffer, offset);
        while !buffer.is_empty() {
            match file.seek_write(buffer, offset) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(written) => {
                    buffer = &buffer[written..];
                    offset += written as u64;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
}

/// Fill `buffer` from `offset` without moving a shared position.
pub fn read_exact_at(file: &File, buffer: &mut [u8], offset: u64) -> io::Result<()> {
    #[cfg(unix)]
    return std::os::unix::fs::FileExt::read_exact_at(file, buffer, offset);
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        let (mut buffer, mut offset) = (buffer, offset);
        while !buffer.is_empty() {
            match file.seek_read(buffer, offset) {
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(read) => {
                    buffer = &mut buffer[read..];
                    offset += read as u64;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
}

/// The permissions a new file gets. Windows has only a read-only flag.
pub fn create_mode(options: &mut OpenOptions, _mode: u32) -> &mut OpenOptions {
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(options, _mode);
    options
}

/// Unix permission bits. On Windows, made up from the read-only flag.
pub fn mode(data: &Metadata) -> u32 {
    #[cfg(unix)]
    return std::os::unix::fs::MetadataExt::mode(data) & 0o7777;
    #[cfg(windows)]
    {
        let base = if data.is_dir() { 0o755 } else { 0o644 };
        if data.permissions().readonly() { base & !0o222 } else { base }
    }
}

/// Set Unix permission bits. On Windows, only whether the owner may write.
pub fn set_mode(path: &std::path::Path, mode: u32) -> io::Result<()> {
    #[cfg(unix)]
    return std::fs::set_permissions(path, std::os::unix::fs::PermissionsExt::from_mode(mode));
    #[cfg(windows)]
    {
        let mut permissions = std::fs::metadata(path)?.permissions();
        permissions.set_readonly(mode & 0o200 == 0);
        std::fs::set_permissions(path, permissions)
    }
}

/// Seconds and nanoseconds since 1970 of the last access and change.
pub fn times(data: &Metadata) -> ((i64, u32), (i64, u32)) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        ((data.atime(), data.atime_nsec() as u32), (data.mtime(), data.mtime_nsec() as u32))
    }
    #[cfg(windows)]
    {
        let split = |time: io::Result<std::time::SystemTime>| match time.map(|time| time.duration_since(std::time::UNIX_EPOCH)) {
            Ok(Ok(since)) => (since.as_secs() as i64, since.subsec_nanos()),
            _ => (0, 0),
        };
        (split(data.accessed()), split(data.modified()))
    }
}

/// A number for the file that is the same for its other names, or 0.
pub fn file_id(data: &Metadata) -> i64 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        ((data.dev() << 32) | data.ino()) as i64
    }
    #[cfg(windows)]
    {
        let _ = data;
        0
    }
}

/// The group of a file, as a number to look up. Windows has none.
pub fn group(data: &Metadata) -> Option<u32> {
    #[cfg(unix)]
    return Some(std::os::unix::fs::MetadataExt::gid(data));
    #[cfg(windows)]
    {
        let _ = data;
        None
    }
}

pub fn is_fifo(kind: std::fs::FileType) -> bool {
    #[cfg(unix)]
    return std::os::unix::fs::FileTypeExt::is_fifo(&kind);
    #[cfg(windows)]
    {
        let _ = kind;
        false
    }
}

/// Where a child's standard output goes when it must not mix with ours.
pub fn stderr_for_child() -> Stdio {
    #[cfg(unix)]
    let copy = std::os::fd::AsFd::as_fd(&io::stderr()).try_clone_to_owned();
    #[cfg(windows)]
    let copy = std::os::windows::io::AsHandle::as_handle(&io::stderr()).try_clone_to_owned();
    copy.map_or_else(|_| Stdio::null(), Stdio::from)
}

/// Start programs without a console window of their own on Windows, where a
/// program run from a window would otherwise open one for each.
pub fn quiet(command: &mut Command) -> &mut Command {
    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        std::os::windows::process::CommandExt::creation_flags(command, CREATE_NO_WINDOW);
    }
    command
}

/// The words of a command line. Windows paths often have spaces, so there
/// double quotes keep a word together. Unix keeps the bbcp rule: no quoting.
pub fn command_words(line: &[u8]) -> Vec<Vec<u8>> {
    if cfg!(unix) {
        return line.split(|&c| c == b' ').filter(|word| !word.is_empty()).map(<[u8]>::to_vec).collect();
    }
    let (mut words, mut word, mut quoted, mut started) = (Vec::new(), Vec::new(), false, false);
    for &c in line {
        match c {
            b'"' => {
                quoted = !quoted;
                started = true;
            }
            b' ' if !quoted => {
                if started {
                    words.push(std::mem::take(&mut word));
                }
                started = false;
            }
            _ => {
                word.push(c);
                started = true;
            }
        }
    }
    if started {
        words.push(word);
    }
    words
}

/// Whether a path starts with a drive letter, as in C:/ or C:\, which is local
/// on Windows and not a host called C.
pub fn has_drive(spec: &[u8]) -> bool {
    cfg!(windows) && spec.len() >= 3 && spec[0].is_ascii_alphabetic() && spec[1] == b':' && matches!(spec[2], b'/' | b'\\')
}

#[cfg(windows)]
mod windows {
    use std::ffi::{OsStr, OsString};

    /// Names travel as UTF-8. Windows keeps them as UTF-16, which std shows
    /// as WTF-8: the same bytes for any name that is valid Unicode.
    pub trait OsStrExt {
        fn from_bytes(bytes: &[u8]) -> &Self;
        fn as_bytes(&self) -> &[u8];
    }

    impl OsStrExt for OsStr {
        fn from_bytes(bytes: &[u8]) -> &OsStr {
            match std::str::from_utf8(bytes) {
                Ok(text) => OsStr::new(text),
                // A name from a Unix host that is not UTF-8 cannot exist here.
                // This is rare, so the replacement is simply kept.
                Err(_) => OsStr::new(Box::leak(String::from_utf8_lossy(bytes).into_owned().into_boxed_str())),
            }
        }

        fn as_bytes(&self) -> &[u8] {
            self.as_encoded_bytes()
        }
    }

    pub trait OsStringExt {
        fn into_vec(self) -> Vec<u8>;
    }

    impl OsStringExt for OsString {
        fn into_vec(self) -> Vec<u8> {
            self.into_encoded_bytes()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_words_follow_the_platform() {
        let words = command_words(br#"ssh  -x "C:/Program Files/x" b"#);
        if cfg!(windows) {
            assert_eq!(words, [&b"ssh"[..], b"-x", b"C:/Program Files/x", b"b"]);
        } else {
            assert_eq!(words, [&b"ssh"[..], b"-x", b"\"C:/Program", b"Files/x\"", b"b"]);
        }
    }
}
