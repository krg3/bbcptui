//! Messages on the control connection, and the header of a data block.

use std::io;

use crate::checksum::Sum;
use crate::wire::Entry;

use super::secure::{Reader, Writer};

pub const MAX_BLOCK: usize = 1 << 20;
const MAX_MESSAGE: usize = 64 << 20;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Message {
    /// Source: part of the list of everything to copy.
    Entries(Vec<Entry>),
    /// Source: the list is complete, or could not be made if `code` is not 0.
    EntriesEnd { code: i32 },
    /// Sink: send these parts (offset, length) of a file.
    Want { seq: u32, extents: Vec<(u64, u64)> },
    /// Sink: how many blocks each link has delivered since it opened.
    Acks(Vec<(u32, u64)>),
    /// Sink: an ordered output has everything up to here.
    Flushed { offset: u64 },
    /// Source: a program or pipe ended after this many bytes.
    InputEnd { size: u64 },
    /// Source: open this many more links.
    OpenLinks(u32),
    /// Source: the checksum of a file as it was read.
    FileSum { seq: u32, sum: Sum },
    /// Either side: the copy is over. 0 is success.
    Finish { code: i32 },
    Ping(u64),
    Pong(u64),
}

struct Body(Vec<u8>);

impl Body {
    fn u32(&mut self, value: u32) -> &mut Self {
        self.0.extend(value.to_le_bytes());
        self
    }
    fn u64(&mut self, value: u64) -> &mut Self {
        self.0.extend(value.to_le_bytes());
        self
    }
    fn bytes(&mut self, value: &[u8]) -> &mut Self {
        self.u32(value.len() as u32);
        self.0.extend(value);
        self
    }
}

struct Fields<'a>(&'a [u8]);

impl<'a> Fields<'a> {
    fn take(&mut self, count: usize) -> Option<&'a [u8]> {
        let (first, rest) = self.0.split_at_checked(count)?;
        self.0 = rest;
        Some(first)
    }
    fn u32(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.take(4)?.try_into().ok()?))
    }
    fn u64(&mut self) -> Option<u64> {
        Some(u64::from_le_bytes(self.take(8)?.try_into().ok()?))
    }
    fn bytes(&mut self) -> Option<Vec<u8>> {
        let length = self.u32()? as usize;
        Some(self.take(length)?.to_vec())
    }
    fn list<T>(&mut self, mut item: impl FnMut(&mut Self) -> Option<T>) -> Option<Vec<T>> {
        // The count is not trusted for reserving memory.
        (0..self.u32()?).map(|_| item(self)).collect()
    }
}

impl Message {
    /// Append the length, type, and contents.
    pub fn encode(&self, output: &mut Vec<u8>) {
        let mut body = Body(Vec::new());
        let kind = match self {
            Message::Entries(entries) => {
                body.u32(entries.len() as u32);
                for entry in entries {
                    body.u32(entry.seq as u32).u32(entry.kind.into()).u64(entry.fileid as u64).u32(entry.mode);
                    body.u64(entry.size as u64).u64(entry.atime as u64).u32(entry.atime_ns);
                    body.u64(entry.mtime as u64).u32(entry.mtime_ns).bytes(&entry.group).bytes(&entry.name);
                    body.u32(entry.link.is_some().into()).bytes(entry.link.as_deref().unwrap_or_default());
                }
                1
            }
            Message::EntriesEnd { code } => {
                body.u32(*code as u32);
                2
            }
            Message::Want { seq, extents } => {
                body.u32(*seq).u32(extents.len() as u32);
                for (offset, length) in extents {
                    body.u64(*offset).u64(*length);
                }
                3
            }
            Message::Acks(counts) => {
                body.u32(counts.len() as u32);
                for (link, count) in counts {
                    body.u32(*link).u64(*count);
                }
                4
            }
            Message::Flushed { offset } => {
                body.u64(*offset);
                5
            }
            Message::InputEnd { size } => {
                body.u64(*size);
                6
            }
            Message::OpenLinks(count) => {
                body.u32(*count);
                7
            }
            Message::FileSum { seq, sum } => {
                body.u32(*seq).bytes(sum);
                8
            }
            Message::Finish { code } => {
                body.u32(*code as u32);
                9
            }
            Message::Ping(value) => {
                body.u64(*value);
                10
            }
            Message::Pong(value) => {
                body.u64(*value);
                11
            }
        };
        output.extend((body.0.len() as u32 + 1).to_le_bytes());
        output.push(kind);
        output.extend(body.0);
    }

    fn decode(kind: u8, body: &[u8]) -> Option<Message> {
        let mut fields = Fields(body);
        let message = match kind {
            1 => Message::Entries(fields.list(|fields| {
                Some(Entry {
                    seq: fields.u32()? as i32, kind: fields.u32()? as u8, fileid: fields.u64()? as i64,
                    mode: fields.u32()?, size: fields.u64()? as i64,
                    atime: fields.u64()? as i64, atime_ns: fields.u32()?,
                    mtime: fields.u64()? as i64, mtime_ns: fields.u32()?,
                    group: fields.bytes()?, name: fields.bytes()?,
                    link: match (fields.u32()?, fields.bytes()?) {
                        (0, _) => None,
                        (_, link) => Some(link),
                    },
                })
            })?),
            2 => Message::EntriesEnd { code: fields.u32()? as i32 },
            3 => Message::Want { seq: fields.u32()?, extents: fields.list(|fields| Some((fields.u64()?, fields.u64()?)))? },
            4 => Message::Acks(fields.list(|fields| Some((fields.u32()?, fields.u64()?)))?),
            5 => Message::Flushed { offset: fields.u64()? },
            6 => Message::InputEnd { size: fields.u64()? },
            7 => Message::OpenLinks(fields.u32()?),
            8 => Message::FileSum { seq: fields.u32()?, sum: fields.bytes()?.try_into().ok()? },
            9 => Message::Finish { code: fields.u32()? as i32 },
            10 => Message::Ping(fields.u64()?),
            11 => Message::Pong(fields.u64()?),
            _ => return None,
        };
        fields.0.is_empty().then_some(message)
    }

    pub fn read(reader: &mut Reader) -> io::Result<Message> {
        let mut length = [0; 4];
        reader.read_exact(&mut length)?;
        let length = u32::from_le_bytes(length) as usize;
        let bad = || io::Error::new(io::ErrorKind::InvalidData, "unexpected control message");
        if !(1..=MAX_MESSAGE).contains(&length) {
            return Err(bad());
        }
        let mut body = vec![0; length];
        reader.read_exact(&mut body)?;
        Message::decode(body[0], &body[1..]).ok_or_else(bad)
    }
}

/// Send several messages at once.
pub fn send(writer: &mut Writer, messages: &[Message]) -> io::Result<()> {
    let mut output = Vec::new();
    for message in messages {
        message.encode(&mut output);
    }
    writer.send(&[&output])
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BlockHeader {
    pub seq: u32,
    pub offset: u64,
    /// Length in the file.
    pub length: u32,
    /// Length as sent. Shorter than `length` if compressed with zstd.
    pub stored: u32,
}

impl BlockHeader {
    pub const SIZE: usize = 20;

    pub fn encode(&self) -> [u8; Self::SIZE] {
        let mut raw = [0; Self::SIZE];
        raw[..4].copy_from_slice(&self.seq.to_le_bytes());
        raw[4..12].copy_from_slice(&self.offset.to_le_bytes());
        raw[12..16].copy_from_slice(&self.length.to_le_bytes());
        raw[16..].copy_from_slice(&self.stored.to_le_bytes());
        raw
    }

    pub fn decode(raw: &[u8; Self::SIZE]) -> Option<BlockHeader> {
        let word = |at: usize| u32::from_le_bytes(raw[at..at + 4].try_into().unwrap());
        let header = BlockHeader {
            seq: word(0), offset: u64::from_le_bytes(raw[4..12].try_into().unwrap()), length: word(12), stored: word(16),
        };
        let fits = (1..=MAX_BLOCK).contains(&(header.length as usize)) && (1..=header.length).contains(&header.stored);
        (fits && header.offset.checked_add(header.length.into()).is_some()).then_some(header)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn messages_round_trip() {
        let entry = Entry {
            seq: 7, kind: b'l', fileid: -5, mode: 0o644, size: 1 << 40, atime: -1, atime_ns: 5, mtime: 9, mtime_ns: 6,
            group: b"staff".to_vec(), name: b"odd\n\tname \xff".to_vec(), link: Some(b"to".to_vec()),
        };
        for message in [
            Message::Entries(vec![entry.clone(), Entry { link: None, ..entry }]), Message::EntriesEnd { code: -2 },
            Message::Want { seq: 1, extents: vec![(0, 5), (9, u64::MAX)] }, Message::Acks(vec![(1, 2)]),
            Message::Flushed { offset: 4 }, Message::InputEnd { size: 8 }, Message::OpenLinks(3),
            Message::FileSum { seq: 1, sum: [9; 16] }, Message::Finish { code: 22 }, Message::Ping(1), Message::Pong(2),
        ] {
            let mut raw = Vec::new();
            message.encode(&mut raw);
            assert_eq!(Message::decode(raw[4], &raw[5..]), Some(message.clone()));
            // Cut or padded messages are refused, and never panic.
            for length in 5..raw.len() {
                assert_eq!(Message::decode(raw[4], &raw[5..length]), None, "{message:?}");
            }
            raw.push(0);
            assert_eq!(Message::decode(raw[4], &raw[5..]), None);
        }
    }

    #[test]
    fn block_headers_are_checked() {
        let header = BlockHeader { seq: 1, offset: 1 << 33, length: 100, stored: 60 };
        assert_eq!(BlockHeader::decode(&header.encode()), Some(header));
        for bad in [
            BlockHeader { length: 0, stored: 0, ..header }, BlockHeader { stored: 101, ..header },
            BlockHeader { length: MAX_BLOCK as u32 + 1, ..header }, BlockHeader { offset: u64::MAX, ..header },
        ] {
            assert_eq!(BlockHeader::decode(&bad.encode()), None);
        }
    }
}
