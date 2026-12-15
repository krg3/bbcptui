//! Encrypted connections.
//!
//! Every connection runs its own Noise handshake with the key that the control
//! process gave both agents over ssh. After that, data travels in records that
//! cannot be read, changed, reordered, or replayed on the way.

use std::io::{self, Read, Write};
use std::net::TcpStream;
use std::sync::Arc;

use snow::{Builder, HandshakeState, StatelessTransportState};

pub type Key = [u8; 32];

/// Opens every connection. It has the length of the `login ` that opens a
/// version 1 connection, so a listener can tell them apart.
pub const MAGIC: &[u8; 6] = b"BBCP2\n";

const PATTERN: &str = "Noise_NNpsk0_25519_AESGCM_SHA256";
const PROLOGUE: &[u8] = b"bbcp protocol 2";
const TAG: usize = 16;
const RECORD: usize = 65535;
/// Plain bytes in a full record.
pub const PLAIN: usize = RECORD - TAG;

fn invalid(error: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, format!("encryption failed: {error}"))
}

fn builder(key: &Key) -> io::Result<Builder<'_>> {
    let params = PATTERN.parse().map_err(invalid)?;
    Builder::new(params).prologue(PROLOGUE).and_then(|builder| builder.psk(0, key)).map_err(invalid)
}

fn send_handshake(state: &mut HandshakeState, stream: &mut TcpStream, start: &[u8], payload: &[u8]) -> io::Result<()> {
    let mut message = vec![0; payload.len() + 128];
    let length = state.write_message(payload, &mut message).map_err(invalid)?;
    let parts = [start, &(length as u16).to_be_bytes(), &message[..length]];
    stream.write_all(&parts.concat())
}

fn read_handshake(state: &mut HandshakeState, stream: &mut TcpStream) -> io::Result<Vec<u8>> {
    let mut length = [0; 2];
    stream.read_exact(&mut length)?;
    let mut message = vec![0; u16::from_be_bytes(length).into()];
    stream.read_exact(&mut message)?;
    let mut payload = vec![0; message.len()];
    let length = state.read_message(&message, &mut payload).map_err(invalid)?;
    payload.truncate(length);
    Ok(payload)
}

/// Start a connection. `purpose` tells the listener what it is for.
pub fn initiate(mut stream: TcpStream, key: &Key, purpose: &[u8]) -> io::Result<(Writer, Reader)> {
    let mut state = builder(key)?.build_initiator().map_err(invalid)?;
    send_handshake(&mut state, &mut stream, MAGIC, purpose)?;
    read_handshake(&mut state, &mut stream)?;
    let (mut writer, reader) = split(stream, state)?;
    // A replayed first message gets this far, but cannot produce this record.
    writer.send(&[&[0]])?;
    Ok((writer, reader))
}

/// Answer a connection, and return its purpose once the peer is proven.
pub fn respond(mut stream: TcpStream, key: &Key) -> io::Result<(Vec<u8>, Writer, Reader)> {
    let mut magic = [0; MAGIC.len()];
    stream.read_exact(&mut magic)?;
    if &magic != MAGIC {
        return Err(invalid("not a bbcp connection"));
    }
    let mut state = builder(key)?.build_responder().map_err(invalid)?;
    let purpose = read_handshake(&mut state, &mut stream)?;
    send_handshake(&mut state, &mut stream, &[], &[])?;
    let (writer, mut reader) = split(stream, state)?;
    reader.read_exact(&mut [0])?;
    Ok((purpose, writer, reader))
}

fn split(stream: TcpStream, state: HandshakeState) -> io::Result<(Writer, Reader)> {
    let state = Arc::new(state.into_stateless_transport_mode().map_err(invalid)?);
    let reader = Reader {
        stream: stream.try_clone()?, state: state.clone(), nonce: 0,
        raw: vec![0; 4 * (RECORD + 2)], start: 0, end: 0, plain: vec![0; RECORD], at: 0, length: 0,
    };
    Ok((Writer { stream, state, nonce: 0, plain: Vec::with_capacity(PLAIN), sealed: Vec::new() }, reader))
}

pub struct Writer {
    stream: TcpStream,
    state: Arc<StatelessTransportState>,
    nonce: u64,
    plain: Vec<u8>,
    sealed: Vec<u8>,
}

impl Writer {
    pub fn stream(&self) -> &TcpStream {
        &self.stream
    }

    fn seal(state: &StatelessTransportState, nonce: &mut u64, plain: &[u8], sealed: &mut Vec<u8>) -> io::Result<()> {
        let start = sealed.len();
        sealed.extend(((plain.len() + TAG) as u16).to_be_bytes());
        sealed.resize(start + 2 + plain.len() + TAG, 0);
        state.write_message(*nonce, plain, &mut sealed[start + 2..]).map_err(invalid)?;
        *nonce += 1;
        Ok(())
    }

    /// Send the parts as one run of bytes.
    pub fn send(&mut self, parts: &[&[u8]]) -> io::Result<()> {
        self.sealed.clear();
        self.plain.clear();
        for part in parts {
            let mut part = *part;
            while !part.is_empty() {
                if self.plain.is_empty() && part.len() >= PLAIN {
                    Self::seal(&self.state, &mut self.nonce, &part[..PLAIN], &mut self.sealed)?;
                    part = &part[PLAIN..];
                } else {
                    let length = part.len().min(PLAIN - self.plain.len());
                    self.plain.extend_from_slice(&part[..length]);
                    part = &part[length..];
                    if self.plain.len() == PLAIN {
                        Self::seal(&self.state, &mut self.nonce, &self.plain, &mut self.sealed)?;
                        self.plain.clear();
                    }
                }
                if self.sealed.len() >= 4 * RECORD {
                    self.stream.write_all(&self.sealed)?;
                    self.sealed.clear();
                }
            }
        }
        if !self.plain.is_empty() {
            Self::seal(&self.state, &mut self.nonce, &self.plain, &mut self.sealed)?;
        }
        self.stream.write_all(&self.sealed)
    }
}

pub struct Reader {
    stream: TcpStream,
    state: Arc<StatelessTransportState>,
    nonce: u64,
    /// Bytes from the network. `start..end` have not been used yet.
    raw: Vec<u8>,
    start: usize,
    end: usize,
    /// The current record. `at..length` have not been used yet.
    plain: Vec<u8>,
    at: usize,
    length: usize,
}

impl Reader {
    pub fn stream(&self) -> &TcpStream {
        &self.stream
    }

    fn fetch(&mut self, count: usize) -> io::Result<()> {
        if self.start + count > self.raw.len() {
            self.raw.copy_within(self.start..self.end, 0);
            self.end -= self.start;
            self.start = 0;
        }
        while self.end - self.start < count {
            match self.stream.read(&mut self.raw[self.end..]) {
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(read) => self.end += read,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }

    pub fn read_exact(&mut self, mut output: &mut [u8]) -> io::Result<()> {
        while !output.is_empty() {
            if self.at < self.length {
                let length = output.len().min(self.length - self.at);
                output[..length].copy_from_slice(&self.plain[self.at..self.at + length]);
                self.at += length;
                output = &mut output[length..];
                continue;
            }
            self.fetch(2)?;
            let length = usize::from(u16::from_be_bytes([self.raw[self.start], self.raw[self.start + 1]]));
            if length < TAG {
                return Err(invalid("short record"));
            }
            self.fetch(2 + length)?;
            let sealed = &self.raw[self.start + 2..self.start + 2 + length];
            // Decrypt in place of a copy when the whole record is wanted.
            if output.len() >= length {
                let read = self.state.read_message(self.nonce, sealed, output).map_err(invalid)?;
                output = &mut output[read..];
            } else {
                self.length = self.state.read_message(self.nonce, sealed, &mut self.plain).map_err(invalid)?;
                self.at = 0;
            }
            self.nonce += 1;
            self.start += 2 + length;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::thread;

    fn sockets() -> (TcpStream, TcpStream) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        (client, listener.accept().unwrap().0)
    }

    #[test]
    fn data_survives_any_split() {
        let (client, server) = sockets();
        let data: Vec<u8> = (0..500_000u32).map(|at| (at * 7 / 3) as u8).collect();
        let sent = data.clone();
        let sender = thread::spawn(move || {
            let (mut writer, _reader) = initiate(client, &[5; 32], b"data").unwrap();
            writer.send(&[&sent[..10], &sent[10..200_000]]).unwrap();
            writer.send(&[&sent[200_000..200_001], &[], &sent[200_001..]]).unwrap();
        });
        let (purpose, _writer, mut reader) = respond(server, &[5; 32]).unwrap();
        assert_eq!(purpose, b"data");
        let mut found = vec![0; data.len()];
        let (first, rest) = found.split_at_mut(3);
        reader.read_exact(first).unwrap();
        reader.read_exact(rest).unwrap();
        assert!(found == data);
        assert!(reader.read_exact(&mut [0]).is_err());
        sender.join().unwrap();
    }

    #[test]
    fn the_wrong_key_is_refused() {
        let (client, server) = sockets();
        let sender = thread::spawn(move || initiate(client, &[1; 32], b"").is_err());
        assert!(respond(server, &[2; 32]).is_err());
        assert!(sender.join().unwrap());
    }

    #[test]
    fn nothing_readable_is_sent_and_changes_are_noticed() {
        let (client, server) = sockets();
        let (proxy_client, proxy_server) = sockets();
        let (mut from, mut to) = (server, proxy_client);
        let (mut back_from, mut back_to) = (to.try_clone().unwrap(), from.try_clone().unwrap());
        thread::spawn(move || io::copy(&mut back_from, &mut back_to));
        let relay = thread::spawn(move || {
            let (mut seen, mut buffer) = (Vec::<u8>::new(), [0; 4096]);
            while let Ok(read @ 1..) = from.read(&mut buffer) {
                seen.extend(&buffer[..read]);
                // Damage one byte well after the handshake.
                if seen.len() > 1000 {
                    buffer[read / 2] ^= 1;
                }
                if to.write_all(&buffer[..read]).is_err() {
                    break;
                }
            }
            seen
        });
        let sender = thread::spawn(move || {
            let (mut writer, _reader) = initiate(client, &[5; 32], b"data").unwrap();
            let _ = writer.send(&[&b"secret contents ".repeat(500)]);
        });
        let (_, writer, mut reader) = respond(proxy_server, &[5; 32]).unwrap();
        let problem = reader.read_exact(&mut [0; 8000]).unwrap_err();
        assert_eq!(problem.kind(), io::ErrorKind::InvalidData);
        sender.join().unwrap();
        drop((reader, writer));
        assert!(!relay.join().unwrap().windows(6).any(|part| part == b"secret"));
    }
}
