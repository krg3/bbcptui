//! Encodings shared with bbcp 17.12 peers: data frames and file list entries.

use crate::checksum::Sum;
use crate::msg::{fail, show, Res};

/// Peers compare the first 11 characters. build-static.sh adds the bbcptui
/// release after a dash, as in 17.12.00.00.0.3-2.6, so that the app can tell
/// which of two builds is newer.
pub const VERSION: &str = match option_env!("BBCP_VERSION") {
    Some(version) => version,
    None => ENGINE,
};
pub const ENGINE: &str = "17.12.00.00.0.3";
pub const HEADER_SIZE: usize = 32;

const HEADER_CHECKED: u8 = 0x80;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Command {
    Data,
    /// End of file, with the checksum of the whole file.
    CloseWithSum,
    Close,
    Abort,
}

impl Command {
    fn code(self) -> u8 {
        match self {
            Command::Data => 0x00,
            Command::CloseWithSum => 0x03,
            Command::Close => 0x04,
            Command::Abort => 0xff,
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct Header {
    pub command: Command,
    pub length: usize,
    pub offset: i64,
    pub sum: Sum,
}

#[derive(Debug, PartialEq, Eq)]
pub enum HeaderError {
    Checksum,
    Length,
    Command,
}

fn xor(bytes: &[u8]) -> u8 {
    bytes.iter().fold(0, |all, byte| all ^ byte)
}

impl Header {
    /// Layout: command, header checksum, flags, reserved, length (4, big
    /// endian), offset (8, big endian), checksum (16).
    pub fn encode(&self) -> [u8; HEADER_SIZE] {
        let mut raw = [0u8; HEADER_SIZE];
        raw[0] = self.command.code();
        raw[2] = HEADER_CHECKED;
        raw[4..8].copy_from_slice(&(self.length as u32).to_be_bytes());
        raw[8..16].copy_from_slice(&self.offset.to_be_bytes());
        raw[16..].copy_from_slice(&self.sum);
        // Only a closing checksum is covered by the header checksum.
        let covered = if self.command == Command::CloseWithSum { HEADER_SIZE } else { 16 };
        raw[1] = xor(&raw[..covered]);
        raw
    }

    pub fn decode(raw: &[u8; HEADER_SIZE]) -> Result<Header, HeaderError> {
        let covered = if raw[0] == Command::CloseWithSum.code() { HEADER_SIZE } else { 16 };
        // Very old peers leave the flag clear and send no header checksum.
        if raw[2] & HEADER_CHECKED != 0 && xor(&raw[..covered]) != 0 {
            return Err(HeaderError::Checksum);
        }
        let command = [Command::Data, Command::CloseWithSum, Command::Close, Command::Abort]
            .into_iter()
            .find(|command| command.code() == raw[0])
            .ok_or(HeaderError::Command)?;
        let length = i32::from_be_bytes(raw[4..8].try_into().unwrap());
        Ok(Header {
            command,
            length: usize::try_from(length).map_err(|_| HeaderError::Length)?,
            offset: i64::from_be_bytes(raw[8..16].try_into().unwrap()),
            sum: raw[16..].try_into().unwrap(),
        })
    }
}

/// Stands in for a space inside a field of a space-separated line.
const SPACE: u8 = 0x1a;
const LONGEST_NAME: usize = 2054;
const LONGEST_GROUP: usize = 31;

pub fn hide_spaces(text: &[u8]) -> Vec<u8> {
    text.iter().map(|&c| if c == b' ' { SPACE } else { c }).collect()
}

pub fn restore_spaces(text: &[u8]) -> Vec<u8> {
    text.iter().map(|&c| if c == SPACE { b' ' } else { c }).collect()
}

/// One object in the list the source sends to the sink.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub seq: i32,
    /// `f` file, `d` directory, `l` symlink, or `p` named pipe.
    pub kind: u8,
    pub fileid: i64,
    pub mode: u32,
    pub size: i64,
    pub atime: i64,
    pub mtime: i64,
    /// Fractions of a second. Protocol 1 cannot send them.
    pub atime_ns: u32,
    pub mtime_ns: u32,
    pub group: Vec<u8>,
    pub name: Vec<u8>,
    /// Symlink contents.
    pub link: Option<Vec<u8>>,
}

impl Entry {
    /// The name as it appears in protocol lines, including `get` requests.
    pub fn wire_name(&self) -> Vec<u8> {
        hide_spaces(&self.name)
    }

    pub fn encode(&self) -> Res<Vec<u8>> {
        let unsendable = |text: &[u8]| text.is_empty() || text.iter().any(|c| b"\t\n\r\x0b\x0c\x1a\0".contains(c));
        let link = self.link.as_deref();
        let length = self.name.len() + link.map_or(0, |link| link.len() + 1);
        if length > LONGEST_NAME || unsendable(&self.name) || link.is_some_and(unsendable) {
            return fail(22, "Encode", format_args!(
                "File name cannot be represented in the transfer protocol: {:?}", show(&self.name[..self.name.len().min(200)])
            ));
        }
        // An upper-case type tells the peer to restore spaces.
        let spaced = self.name.contains(&b' ') || link.is_some_and(|link| link.contains(&b' '));
        let kind = if spaced { self.kind.to_ascii_uppercase() } else { self.kind };
        let size = if link.is_some() { self.name.len() as i64 } else { self.size };
        let mut group = hide_spaces(&self.group);
        group.truncate(LONGEST_GROUP);
        if unsendable(&restore_spaces(&group)) {
            group = b"nogroup".to_vec();
        }
        let mut line = format!(
            "{} {} {} {:o} {} {:x} {:x} ",
            self.seq, kind as char, self.fileid, self.mode, size, self.atime, self.mtime
        ).into_bytes();
        line.extend(group);
        line.push(b' ');
        line.extend(self.wire_name());
        if let Some(link) = link {
            line.push(b':');
            line.extend(hide_spaces(link));
        }
        line.push(b'\n');
        Ok(line)
    }

    pub fn decode(line: &[u8], from: &str) -> Res<Entry> {
        let fields: Vec<&[u8]> = line
            .split(u8::is_ascii_whitespace)
            .filter(|field| !field.is_empty())
            .collect();
        let bad = |item: usize| fail(22, "Decode", format_args!(
            "Unable to decode item {item} in file specification from {from}"
        ));
        fn number<T>(field: &[u8], parse: impl Fn(&str) -> Option<T>) -> Option<T> {
            std::str::from_utf8(field).ok().and_then(parse)
        }
        if fields.len() != 9 {
            return bad(fields.len().min(9) + 1);
        }
        let decimal = |text: &str| text.parse::<i64>().ok();
        // Times are printed as unsigned hexadecimal, so dates before 1970 wrap.
        let hexadecimal = |text: &str| u64::from_str_radix(text, 16).ok().map(|time| time as i64);
        let Some(seq) = number(fields[0], |text| text.parse().ok()) else { return bad(1) };
        let [kind] = *fields[1] else { return bad(2) };
        let Some(fileid) = number(fields[2], decimal) else { return bad(3) };
        let Some(mode) = number(fields[3], |text| u32::from_str_radix(text, 8).ok()) else { return bad(4) };
        let Some(size) = number(fields[4], decimal) else { return bad(5) };
        let Some(atime) = number(fields[5], hexadecimal) else { return bad(6) };
        let Some(mtime) = number(fields[6], hexadecimal) else { return bad(7) };

        let (mut name, mut link) = (fields[8], None);
        if kind.eq_ignore_ascii_case(&b'l') {
            match usize::try_from(size) {
                Ok(at) if at > 0 && at + 1 < name.len() && name[at] == b':' => {
                    link = Some(&name[at + 1..]);
                    name = &name[..at];
                }
                _ => return fail(22, "Decode", "Invalid symbolic link file specification."),
            }
        }
        let text = |field: &[u8]| {
            if kind.is_ascii_uppercase() { restore_spaces(field) } else { field.to_vec() }
        };
        Ok(Entry {
            seq,
            kind: kind.to_ascii_lowercase(),
            fileid,
            mode,
            size,
            atime,
            mtime,
            atime_ns: 0,
            mtime_ns: 0,
            group: restore_spaces(fields[7]),
            name: text(name),
            link: link.map(text),
        })
    }
}

/// Remove everything up to the last `..` so a name cannot leave the target.
pub fn contained(name: &[u8]) -> Vec<u8> {
    let parts: Vec<&[u8]> = name.split(|&c| c == b'/').collect();
    match parts.iter().rposition(|part| *part == b"..") {
        None => name.to_vec(),
        Some(last) => {
            let rest = parts[last + 1..].join(&b'/');
            if rest.is_empty() { b".".to_vec() } else { rest }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(name: &[u8]) -> Entry {
        Entry {
            seq: 3, kind: b'f', fileid: 72057662759350189, mode: 0o644, size: 7,
            atime: 0x6b20d416, mtime: -1, atime_ns: 0, mtime_ns: 0, group: b"wheel".to_vec(), name: name.to_vec(), link: None,
        }
    }

    #[test]
    fn entry_matches_the_original_format() {
        let mut plain = entry(b"a");
        plain.mtime = 0x6b20d325;
        assert_eq!(plain.encode().unwrap(), b"3 f 72057662759350189 644 7 6b20d416 6b20d325 wheel a\n");
        assert_eq!(entry(b"b c").encode().unwrap(),
            b"3 F 72057662759350189 644 7 6b20d416 ffffffffffffffff wheel b\x1ac\n");
    }

    #[test]
    fn entries_round_trip() {
        let mut link = entry(b"dir/my link");
        link.kind = b'l';
        link.link = Some(b"over there:x".to_vec());
        link.size = link.name.len() as i64;
        link.group = b"domain users".to_vec();
        for item in [entry(b"a"), entry(b"b c"), entry(b"\xff\xfe"), link] {
            assert_eq!(Entry::decode(&item.encode().unwrap(), "peer").unwrap(), item);
        }
    }

    #[test]
    fn bad_entries_are_refused() {
        assert!(entry(b"new\nline").encode().is_err());
        assert!(entry(b"tab\t").encode().is_err());
        assert!(entry(&[b'a'; 3000]).encode().is_err());
        assert!(Entry::decode(b"3 f 1 644 7 1 1 wheel", "peer").is_err());
        assert!(Entry::decode(b"3 l 1 644 9 1 1 wheel name:x", "peer").is_err());
        assert!(Entry::decode(b"3 l 1 644 -1 1 1 wheel name:x", "peer").is_err());
        assert!(Entry::decode(b"x f 1 644 7 1 1 wheel name", "peer").is_err());
    }

    #[test]
    fn headers_round_trip_and_detect_damage() {
        for command in [Command::Data, Command::CloseWithSum, Command::Close, Command::Abort] {
            let header = Header { command, length: 147456, offset: 1 << 40, sum: [7; 16] };
            let raw = header.encode();
            assert_eq!(Header::decode(&raw).unwrap(), header);
            let mut damaged = raw;
            damaged[9] ^= 4;
            assert_eq!(Header::decode(&damaged), Err(HeaderError::Checksum));
        }
        let mut raw = Header { command: Command::Data, length: 1, offset: 0, sum: [0; 16] }.encode();
        raw[0] = 9;
        raw[2] = 0;
        assert_eq!(Header::decode(&raw), Err(HeaderError::Command));
    }

    #[test]
    fn names_stay_inside_the_target() {
        assert_eq!(contained(b"a/b"), b"a/b");
        assert_eq!(contained(b"../a/b"), b"a/b");
        assert_eq!(contained(b"a/../../b"), b"b");
        assert_eq!(contained(b".."), b".");
        assert_eq!(contained(b"a..b/..c"), b"a..b/..c");
    }
}
