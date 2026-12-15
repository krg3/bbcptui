//! File metadata and the rules for `/dev/null`, `/dev/zero`, and pipes.

use std::ffi::OsStr;
use std::fs::{self, Metadata};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::msg::{io_fail, say};
use crate::sys;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fs {
    Unix,
    /// `/dev/null` and everything "below" it, and `/dev/zero`.
    Null,
    /// A named pipe or a program.
    Pipe,
}

#[derive(Debug, Clone)]
pub struct Info {
    /// `f`, `d`, `l`, `p`, or `?`.
    pub kind: u8,
    pub fileid: i64,
    pub mode: u32,
    pub size: i64,
    pub atime: i64,
    pub mtime: i64,
    pub atime_ns: u32,
    pub mtime_ns: u32,
    pub group: Vec<u8>,
}

impl Info {
    pub fn new(data: &Metadata) -> Info {
        let kind = data.file_type();
        Info {
            kind: if kind.is_file() { b'f' }
                else if kind.is_dir() { b'd' }
                else if kind.is_symlink() { b'l' }
                else if kind.is_fifo() { b'p' }
                else { b'?' },
            fileid: ((data.dev() << 32) | data.ino()) as i64,
            mode: data.mode() & 0o7777,
            size: data.size() as i64,
            atime: data.atime(),
            mtime: data.mtime(),
            atime_ns: data.atime_nsec() as u32,
            mtime_ns: data.mtime_nsec() as u32,
            group: sys::group_name(data.gid()),
        }
    }

    fn made_up(kind: u8, mode: u32, size: i64, time: i64, group: &[u8]) -> Info {
        Info { kind, fileid: 0, mode, size, atime: time, mtime: time, atime_ns: 0, mtime_ns: 0, group: group.to_vec() }
    }
}

pub fn os_path(bytes: &[u8]) -> &Path {
    Path::new(OsStr::from_bytes(bytes))
}

impl Fs {
    pub fn of(path: &Path, pipe: bool) -> Fs {
        if path.starts_with("/dev/null") || path == Path::new("/dev/zero") {
            Fs::Null
        } else if pipe {
            Fs::Pipe
        } else {
            Fs::Unix
        }
    }

    pub fn stat(self, path: &Path) -> io::Result<Info> {
        match self {
            Fs::Unix => fs::metadata(path).map(|data| Info::new(&data)),
            Fs::Null if path == Path::new("/dev/null") => Ok(Info::made_up(b'd', 0, 0, 0, b"other")),
            Fs::Null if path == Path::new("/dev/zero") => Ok(Info::made_up(b'f', 0, i64::MAX, 0, b"other")),
            Fs::Null => Err(io::Error::from_raw_os_error(libc::ENOENT)),
            Fs::Pipe => match fs::metadata(path) {
                // A name that does not exist here is a program on the PATH.
                Err(error) if error.kind() == io::ErrorKind::NotFound => {
                    let now = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |time| time.as_secs());
                    Ok(Info::made_up(b'f', 0o111, 0, now as i64, b"any"))
                }
                found => found.map(|data| Info::new(&data)),
            },
        }
    }

    pub fn make_dir(self, path: &Path, mode: u32) -> io::Result<()> {
        if self != Fs::Unix {
            return Ok(());
        }
        fs::create_dir(path)?;
        fs::set_permissions(path, fs::Permissions::from_mode(mode))
    }

    pub fn remove(self, path: &Path) -> io::Result<()> {
        if self == Fs::Unix { fs::remove_file(path) } else { Ok(()) }
    }

    pub fn set_mode(self, path: &Path, mode: u32) -> io::Result<()> {
        if self == Fs::Unix { fs::set_permissions(path, fs::Permissions::from_mode(mode)) } else { Ok(()) }
    }

    /// Check that the filesystem holding `path` can take this much more.
    pub fn has_room(self, path: &Path, bytes: i64, files: u64) -> bool {
        if self != Fs::Unix {
            return true;
        }
        let space = match sys::space(path) {
            Ok(space) => space,
            Err(error) => {
                let _ = io_fail::<()>(&error, "Enough",
                    format_args!("checking space at destination {}", path.display()));
                return false;
            }
        };
        if space.block_size == 0 || bytes < 0 {
            say("Enough", format_args!("Invalid block size or transfer size at destination {}", path.display()));
            return false;
        }
        let needed = (bytes as u64).div_ceil(space.block_size);
        if needed > space.blocks_free {
            say("Enough", format_args!(
                "Destination {} needs {needed} blocks, {} available ({} bytes per block)",
                path.display(), space.blocks_free, space.block_size
            ));
            return false;
        }
        if let Some(available) = space.files_free.filter(|&available| available < files) {
            say("Enough", format_args!(
                "Destination {} needs {files} file slots, {available} available", path.display()
            ));
            return false;
        }
        true
    }
}

pub fn join(dir: &Path, name: &[u8]) -> PathBuf {
    // Path::join would replace the directory if the name were absolute.
    let mut path = dir.as_os_str().as_bytes().to_vec();
    if path.last() != Some(&b'/') {
        path.push(b'/');
    }
    path.extend(name);
    PathBuf::from(OsStr::from_bytes(&path))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn devices_are_special() {
        assert_eq!(Fs::of(Path::new("/dev/null/x"), false), Fs::Null);
        assert_eq!(Fs::of(Path::new("/dev/nullish"), false), Fs::Unix);
        assert_eq!(Fs::of(Path::new("/dev/null"), true), Fs::Null);
        assert_eq!(Fs::of(Path::new("cat"), true), Fs::Pipe);
        assert_eq!(Fs::Null.stat(Path::new("/dev/null")).unwrap().kind, b'd');
        assert!(Fs::Null.stat(Path::new("/dev/null/x")).is_err());
        assert_eq!(Fs::Pipe.stat(Path::new("no-such-program")).unwrap().mode, 0o111);
    }

    #[test]
    fn space_is_checked() {
        let here = Path::new(".");
        assert!(Fs::Unix.has_room(here, 1, 1));
        assert!(!Fs::Unix.has_room(here, i64::MAX, 1));
        assert!(Fs::Null.has_room(Path::new("/dev/null"), i64::MAX, 1));
    }

    #[test]
    fn joined_names_stay_below_the_directory() {
        assert_eq!(join(Path::new("/a/"), b"b"), Path::new("/a/b"));
        assert_eq!(join(Path::new("."), b"/etc/x").as_os_str(), ".//etc/x");
    }
}
