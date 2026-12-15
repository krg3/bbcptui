//! Moving blocks over one data stream.

use std::io::{self, IoSlice, Read, Write};
use std::net::TcpStream;
use std::sync::Mutex;

use crate::checksum::{Kind, Sum};
use crate::flow::{Block, Pool, Queue, Stop, Window};
use crate::msg::{fail, io_fail, Fail, Res};
use crate::wire::{Command, Header, HeaderError, HEADER_SIZE};

/// Exit code for a copy that ended because the other side went away. The
/// control process prefers the other side's code, which has the real reason.
pub const PEER_GONE: i32 = libc::EPIPE;

/// What the source tells the sink once all blocks are queued.
#[derive(Default)]
pub struct Ending {
    pub offset: i64,
    /// Whole-file checksum. Only one link delivers it.
    pub sum: Option<Sum>,
}

fn write_frame(mut link: &TcpStream, header: &Header, data: &[u8]) -> io::Result<()> {
    let header = header.encode();
    let mut parts = [IoSlice::new(&header), IoSlice::new(data)];
    let mut parts = &mut parts[..];
    let mut left = header.len() + data.len();
    while left > 0 {
        match link.write_vectored(parts) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(sent) => {
                left -= sent;
                IoSlice::advance_slices(&mut parts, sent);
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

fn lost<T>(error: &io::Error, stop: &Stop, action: &str) -> Res<T> {
    use io::ErrorKind::{BrokenPipe, ConnectionAborted, ConnectionReset, NotConnected, UnexpectedEof};
    let closed = matches!(error.kind(), BrokenPipe | ConnectionAborted | ConnectionReset | NotConnected | UnexpectedEof);
    if closed || stop.is_set() {
        return Err(Fail(PEER_GONE));
    }
    io_fail(error, "Link", action)
}

/// Send blocks until the queue closes, then send this link's end marker.
pub fn send(
    link: &TcpStream, queue: &Queue, pool: &Pool, window: Option<&Window>, check: Option<Kind>,
    ending: &Mutex<Ending>, stop: &Stop,
) -> Res<()> {
    loop {
        let turn = window.map(Window::enter).transpose()?;
        let block = queue.pop()?;
        let (header, data) = match &block {
            Some(block) => {
                let sum = check.map_or(block.sum, |kind| kind.of(block.data()));
                (Header { command: Command::Data, length: block.length, offset: block.offset, sum }, block.data())
            }
            None => {
                let mut ending = ending.lock().unwrap();
                let sum = ending.sum.take();
                let command = if sum.is_some() { Command::CloseWithSum } else { Command::Close };
                (Header { command, length: 0, offset: ending.offset, sum: sum.unwrap_or_default() }, &[][..])
            }
        };
        if let Err(error) = write_frame(link, &header, data) {
            return lost(&error, stop, "writing data");
        }
        if let (Some(window), Some(turn)) = (window, turn) {
            window.leave(turn);
        }
        match block {
            Some(block) => pool.give(block.buffer),
            None => return Ok(()),
        }
    }
}

/// Receive blocks until this link's end marker.
pub fn receive(
    mut link: &TcpStream, queue: &Queue, pool: &Pool, check: Option<Kind>,
    sum: &Mutex<Option<Sum>>, stop: &Stop,
) -> Res<()> {
    loop {
        let mut raw = [0; HEADER_SIZE];
        if let Err(error) = link.read_exact(&mut raw) {
            return lost(&error, stop, "reading data");
        }
        let header = match Header::decode(&raw) {
            Ok(header) => header,
            Err(problem) => return fail(128, "Net2Buff", match problem {
                HeaderError::Checksum => "Invalid hdr checksum",
                HeaderError::Length => "Invalid buffer length",
                HeaderError::Command => "Invalid command code",
            }),
        };
        match header.command {
            Command::Data => {}
            Command::Close => break,
            Command::CloseWithSum => {
                *sum.lock().unwrap() = Some(header.sum);
                break;
            }
            Command::Abort => return Err(Fail(PEER_GONE)),
        }
        if header.length > pool.size() || header.offset < 0 {
            return fail(128, "Net2Buff", "Invalid buffer length");
        }
        let mut buffer = pool.take();
        if let Err(error) = link.read_exact(&mut buffer[..header.length]) {
            return lost(&error, stop, "reading data");
        }
        let mut block = Block::new(buffer, header.length, header.offset);
        if let Some(kind) = check {
            let size = kind.size();
            if kind.of(block.data())[..size] != header.sum[..size] {
                return fail(128, "Net2Buff", format_args!("Invalid checksum at offset {}", header.offset));
            }
        }
        block.sum = header.sum;
        queue.push(block)?;
    }
    queue.close();
    Ok(())
}
