//! Protocol 2: encrypted, with many files in flight and streams that adapt.
//!
//! The agents learn over ssh whether both of them speak it, so nobody on the
//! network can talk them out of using encryption. One connection carries
//! control messages. The others (links) carry blocks from the source to the
//! sink. Any block can travel on any link, and the sink confirms each one, so
//! links can be added, left idle, or lost while files are being copied.

mod extents;
mod proto;
mod secure;
pub mod sink;
pub mod source;
mod tuner;

use std::net::TcpStream;
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::config::{Config, Role};
use crate::debug;
use crate::msg::{fail, io_fail, say, Res};
use crate::net::{connect, Listener, Tuning};
use crate::session::Session;

use secure::{initiate, respond, Key, Reader, Writer, MAGIC};

const FIRST_LINE_TIMEOUT: Duration = Duration::from_secs(5);
/// For connections from anyone. The peer itself waits longer, because the
/// listener may be held up by a stranger first.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(8);
const FIRST_CONTACT: Duration = Duration::from_secs(30);
/// Connections that may be logging in at once, to bound what strangers can tie up.
const MOST_HANDSHAKES: usize = 128;
/// How often each side shows that it is alive, and when it is given up on.
const PING_INTERVAL: Duration = Duration::from_secs(5);
const SILENCE_LIMIT: Duration = Duration::from_secs(60);

pub enum Opened {
    V1(Box<Session>),
    V2(Box<Channel>),
}

pub struct Link {
    pub id: u32,
    pub writer: Writer,
    pub reader: Reader,
}

/// An open control connection and the means to get links.
pub struct Channel {
    pub writer: Writer,
    pub reader: Reader,
    /// Links, as they become ready.
    pub joined: Receiver<Link>,
    /// Set on the side that makes the connections.
    pub opener: Option<Opener>,
}

#[derive(Clone)]
pub struct Opener {
    config: Arc<Config>,
    tuning: Tuning,
    key: Key,
    next: Arc<AtomicU32>,
    ready: Sender<Link>,
}

impl Opener {
    fn connect(config: &Config, tuning: &Tuning, key: &Key, purpose: &[u8], retries: u32) -> Res<(Writer, Reader)> {
        let stream = connect(config, tuning, retries)?;
        let secured = with_timeout(&stream, FIRST_CONTACT, || initiate(stream.try_clone()?, key, purpose));
        secured.or_else(|error| io_fail(&error, "Connect", "logging in to the other side"))
    }

    /// Open links in the background. Failures are left for the source to
    /// notice, because it keeps count of the links it has.
    pub fn open(&self, count: u32) {
        for _ in 0..count {
            let opener = self.clone();
            thread::spawn(move || {
                let id = opener.next.fetch_add(1, Ordering::SeqCst);
                let purpose = [b"link".as_slice(), &id.to_le_bytes()].concat();
                if let Ok((writer, reader)) = Opener::connect(&opener.config, &opener.tuning, &opener.key, &purpose, 0) {
                    let _ = opener.ready.send(Link { id, writer, reader });
                }
            });
        }
    }
}

fn with_timeout<T>(
    stream: &TcpStream, limit: Duration, handshake: impl FnOnce() -> std::io::Result<T>,
) -> std::io::Result<T> {
    stream.set_read_timeout(Some(limit))?;
    stream.set_write_timeout(Some(limit))?;
    let result = handshake()?;
    stream.set_read_timeout(None)?;
    stream.set_write_timeout(None)?;
    Ok(result)
}

/// Connect to the other agent with the best protocol both have.
pub fn open(config: &Config) -> Res<Opened> {
    let Some(offer) = &config.offer else { return Session::open(config).map(|session| Opened::V1(Box::new(session))) };
    if config.listens() {
        let listener = Listener::bind(config, &Tuning::automatic(config))?;
        listener.announce(config);
        return accept(config, listener, offer.key, offer.required);
    }
    if !offer.peer_ready {
        warn_unencrypted();
        return Session::open(config).map(|session| Opened::V1(Box::new(session)));
    }
    let tuning = Tuning::automatic(config);
    let (writer, reader) = Opener::connect(config, &tuning, &offer.key, b"control", 3)?;
    let (ready, joined) = channel();
    let opener = Opener { config: Arc::new(config.clone()), tuning, key: offer.key, next: Arc::default(), ready };
    Ok(Opened::V2(Box::new(Channel { writer, reader, joined, opener: Some(opener) })))
}

fn warn_unencrypted() {
    say("Version", "Warning: the other side has an older bbcp, so this copy is not encrypted.");
}

fn accept(config: &Config, listener: Listener, key: Key, required: bool) -> Res<Opened> {
    let deadline = Instant::now() + FIRST_CONTACT;
    while Instant::now() < deadline {
        let stream = match listener.poll(deadline.saturating_duration_since(Instant::now())) {
            Ok(Some(stream)) => stream,
            Ok(None) => continue,
            Err(error) => {
                debug!("accept failed: {error}");
                thread::sleep(Duration::from_millis(50));
                continue;
            }
        };
        let start = first_line(&stream);
        // Only the real peer has the token, so nobody else can choose this.
        let login = format!("login ctlr {} ", config.token);
        if start.starts_with(login.as_bytes()) && !required {
            warn_unencrypted();
            return Session::accept(config, listener, stream).map(|session| Opened::V1(Box::new(session)));
        }
        let peer = stream.peer_addr().map_or_else(|_| "unknown".into(), |peer| peer.ip().to_canonical().to_string());
        if start.starts_with(MAGIC) {
            match with_timeout(&stream, HANDSHAKE_TIMEOUT, || respond(stream.try_clone()?, &key)) {
                Ok((purpose, writer, reader)) if purpose == b"control" => {
                    let (ready, joined) = channel();
                    thread::spawn(move || accept_links(&listener, key, &ready));
                    return Ok(Opened::V2(Box::new(Channel { writer, reader, joined, opener: None })));
                }
                Ok(_) => {}
                Err(error) => debug!("handshake failed: {error}"),
            }
        }
        // This could be a port scan, so keep waiting for the real peer.
        say("Accept", format_args!("Invalid login from {peer}"));
    }
    fail(libc::ETIMEDOUT, "Accept", format_args!("Accept timed out on port {}", listener.port))
}

/// Look at the first line of a connection without consuming it.
fn first_line(stream: &TcpStream) -> Vec<u8> {
    let mut start = [0; 512];
    let deadline = Instant::now() + FIRST_LINE_TIMEOUT;
    let _ = stream.set_read_timeout(Some(FIRST_LINE_TIMEOUT));
    let mut line = Vec::new();
    while let Ok(length @ 1..) = stream.peek(&mut start) {
        line = start[..length].to_vec();
        if line.contains(&b'\n') || length == start.len() || Instant::now() > deadline {
            break;
        }
        thread::sleep(Duration::from_millis(5));
    }
    let _ = stream.set_read_timeout(None);
    line
}

fn accept_links(listener: &Listener, key: Key, ready: &Sender<Link>) {
    let busy = Arc::new(AtomicUsize::new(0));
    loop {
        let stream = match listener.poll(Duration::from_secs(60)) {
            Ok(Some(stream)) => stream,
            Ok(None) => continue,
            Err(_) => {
                thread::sleep(Duration::from_millis(50));
                continue;
            }
        };
        if busy.load(Ordering::SeqCst) >= MOST_HANDSHAKES {
            continue;
        }
        busy.fetch_add(1, Ordering::SeqCst);
        let (ready, busy) = (ready.clone(), busy.clone());
        thread::spawn(move || {
            let accepted = with_timeout(&stream, HANDSHAKE_TIMEOUT, || respond(stream.try_clone()?, &key));
            busy.fetch_sub(1, Ordering::SeqCst);
            if let Ok((purpose, writer, reader)) = accepted {
                if let Some(id) = purpose.strip_prefix(b"link").and_then(|id| id.try_into().ok()) {
                    let _ = ready.send(Link { id: u32::from_le_bytes(id), writer, reader });
                }
            }
        });
    }
}

fn side(config: &Config) -> &'static str {
    if config.role == Role::Source { "source" } else { "sink" }
}
