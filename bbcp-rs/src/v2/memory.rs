//! Which route worked between two hosts, so that the next copy between them
//! starts with it instead of waiting for the direct connection to fail.
//!
//! The control process keeps this, in a file with a line for each pair of hosts
//! that needed another route: the route, when it worked, and the pair.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use super::route::{DIRECT, PUNCH, SSH};
use crate::debug;

/// Networks change. An old note is not worth the wait it can cause.
const LIFETIME: u64 = 7 * 24 * 3600;
/// Pairs kept, the latest first.
const MOST: usize = 500;

pub struct Memory {
    path: Option<PathBuf>,
}

/// The two hosts, the listener's first. Copies on this host need no routes.
pub fn key(listener: Option<&[u8]>, connector: Option<&[u8]>) -> Option<String> {
    if listener.is_none() && connector.is_none() {
        return None;
    }
    let name = |host: Option<&[u8]>| host.map_or_else(|| "-".into(), |host| String::from_utf8_lossy(host).into_owned());
    let key = format!("{} {}", name(listener), name(connector));
    // One line each, and nothing that splits it.
    (!key.contains(['\n', '\r'])).then_some(key)
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |time| time.as_secs())
}

fn state_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    let base = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    #[cfg(unix)]
    let base = std::env::var_os("XDG_STATE_HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .or_else(|| Some(crate::sys::home_dir().join(".local").join("state")));
    base.map(|base| base.join("bbcp"))
}

/// The notes in a file: route, time, and key.
fn read(path: &Path) -> Vec<(u8, u64, String)> {
    let Ok(text) = fs::read_to_string(path) else { return Vec::new() };
    text.lines()
        .filter_map(|line| {
            let mut fields = line.splitn(3, ' ');
            let route = fields.next()?.parse().ok()?;
            let time = fields.next()?.parse().ok()?;
            Some((route, time, fields.next()?.to_string()))
        })
        .filter(|(route, _, _)| [PUNCH, SSH].contains(route))
        .collect()
}

impl Memory {
    /// Find the file. Call this before other threads start: see `sys::home_dir`.
    pub fn open() -> Memory {
        Memory { path: state_dir().map(|dir| dir.join("routes")) }
    }

    #[cfg(test)]
    fn at(path: PathBuf) -> Memory {
        Memory { path: Some(path) }
    }

    /// The route that worked last time, or 0 for none.
    pub fn recall(&self, key: &str) -> u8 {
        self.recall_at(key, now())
    }

    fn recall_at(&self, key: &str, now: u64) -> u8 {
        let Some(path) = &self.path else { return 0 };
        read(path)
            .into_iter()
            .find(|(_, time, found)| found == key && now.saturating_sub(*time) < LIFETIME)
            .map_or(0, |(route, _, _)| route)
    }

    /// Note the route that worked. A direct connection needs no note.
    pub fn remember(&self, key: &str, route: u8) {
        self.remember_at(key, route, now());
    }

    fn remember_at(&self, key: &str, route: u8, now: u64) {
        let Some(path) = &self.path else { return };
        let mut notes = read(path);
        let before = notes.len();
        notes.retain(|(_, time, found)| found != key && now.saturating_sub(*time) < LIFETIME);
        if route == DIRECT && notes.len() == before {
            return;
        }
        if route != DIRECT {
            notes.insert(0, (route, now, key.to_string()));
        }
        notes.truncate(MOST);
        let text: String = notes.iter().map(|(route, time, key)| format!("{route} {time} {key}\n")).collect();
        // Several copies can end at once. Each replaces the file whole.
        let temporary = path.with_extension(format!("{}.tmp", std::process::id()));
        let written = path.parent().map_or(Ok(()), fs::create_dir_all).and_then(|()| {
            let mut file = fs::File::create(&temporary)?;
            file.write_all(text.as_bytes())?;
            fs::rename(&temporary, path)
        });
        if let Err(error) = written {
            let _ = fs::remove_file(&temporary);
            debug!("cannot note the route in {}: {error}", path.display());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn memory() -> (Memory, PathBuf) {
        let dir = std::env::temp_dir().join(format!("bbcp-memory-{}-{:?}", std::process::id(), std::thread::current().id()));
        let _ = fs::remove_dir_all(&dir);
        (Memory::at(dir.join("state").join("routes")), dir)
    }

    #[test]
    fn routes_are_remembered_for_a_while() {
        let (memory, dir) = memory();
        let pair = key(Some(b"server"), None).unwrap();
        assert_eq!(pair, "server -");
        assert_eq!(memory.recall_at(&pair, 1000), 0);
        memory.remember_at(&pair, PUNCH, 1000);
        memory.remember_at("other -", SSH, 1000);
        assert_eq!(memory.recall_at(&pair, 1000 + 3600), PUNCH);
        assert_eq!(memory.recall_at("other -", 1000), SSH);
        assert_eq!(memory.recall_at(&pair, 1000 + LIFETIME), 0);
        // A direct connection removes the note.
        memory.remember_at(&pair, DIRECT, 2000);
        assert_eq!(memory.recall_at(&pair, 2000), 0);
        assert_eq!(memory.recall_at("other -", 2000), SSH);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn damaged_lines_are_skipped() {
        let (memory, dir) = memory();
        let path = memory.path.clone().unwrap();
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, "garbage\n9 5 a -\n2 x a -\n4 100 a -\n").unwrap();
        assert_eq!(memory.recall_at("a -", 200), SSH);
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn local_copies_have_no_key() {
        assert_eq!(key(None, None), None);
        assert_eq!(key(Some(b"a"), Some(b"b")).as_deref(), Some("a b"));
        assert_eq!(key(Some(b"a\nb"), None), None);
    }
}
