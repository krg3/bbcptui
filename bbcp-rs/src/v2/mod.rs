//! Protocol 2: encrypted, with many files in flight and streams that adapt.
//!
//! The agents learn over ssh whether both of them speak it, so nobody on the
//! network can talk them out of using encryption. One connection carries
//! control messages. The others (links) carry blocks from the source to the
//! sink. Any block can travel on any link, and the sink confirms each one, so
//! links can be added, left idle, or lost while files are being copied.

mod extents;
mod proto;
pub mod route;
mod secure;
pub mod sink;
pub mod source;
mod tuner;

use std::io;
use std::net::TcpStream;
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use crate::config::{Config, Role};
use crate::debug;
use crate::msg::{errno, fail, say, Res};
use crate::net::{Listener, Tuning};
use crate::session::Session;

use secure::{initiate, respond, Key, Reader, Writer, MAGIC};

const FIRST_LINE_TIMEOUT: Duration = Duration::from_secs(5);
/// For connections from anyone. The peer itself waits longer, because the
/// listener may be held up by a stranger first.
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(8);
const FIRST_CONTACT: Duration = Duration::from_secs(30);
const LOGIN_LIMIT: Duration = Duration::from_secs(15);
/// How long the listener looks at its port before it looks for other routes.
const GLANCE: Duration = Duration::from_millis(10);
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
    route: u8,
}

impl Opener {
    fn log_in(stream: &TcpStream, key: &Key, purpose: &[u8]) -> io::Result<(Writer, Reader)> {
        with_timeout(stream, LOGIN_LIMIT, || initiate(stream.try_clone()?, key, purpose))
    }

    /// Make the first connection, by whatever route works.
    fn first(config: &Config, tuning: &Tuning, key: &Key, routes: u8) -> Res<(Writer, Reader, u8)> {
        let (host, port) = config.callback.clone().unwrap_or_default();
        let deadline = Instant::now() + FIRST_CONTACT;
        let search = route::search(config, tuning, routes);
        let mut problem = None;
        let mut left = routes.count_ones();
        while left > 0 {
            let Ok(found) = search.next(deadline.saturating_duration_since(Instant::now())) else { break };
            left -= 1;
            match found.stream.and_then(|stream| Opener::log_in(&stream, key, b"control")) {
                Ok((writer, reader)) => {
                    search.decide(config, found.route);
                    return Ok((writer, reader, found.route));
                }
                Err(error) => {
                    debug!("route {}: {error}", found.route);
                    // The first one is the direct connection, if there is one.
                    if problem.is_none() || found.route == route::DIRECT {
                        problem = Some(error);
                    }
                }
            }
        }
        let problem = problem.unwrap_or_else(|| io::ErrorKind::TimedOut.into());
        let others = if routes == route::ANY { "; connecting from both sides and through ssh failed too" } else { "" };
        fail(errno(&problem), "Connect", format_args!(
            "{} unable to connect to port {host}:{port}{others}", crate::msg::describe(&problem)
        ))
    }

    /// Open links in the background. Failures are left for the source to
    /// notice, because it keeps count of the links it has.
    pub fn open(&self, count: u32) {
        for _ in 0..count {
            let opener = self.clone();
            thread::spawn(move || {
                let id = opener.next.fetch_add(1, Ordering::SeqCst);
                let purpose = [b"link".as_slice(), &id.to_le_bytes()].concat();
                let opened = route::again(&opener.config, &opener.tuning, opener.route)
                    .and_then(|stream| Opener::log_in(&stream, &opener.key, &purpose));
                match opened {
                    Ok((writer, reader)) => {
                        let _ = opener.ready.send(Link { id, writer, reader });
                    }
                    Err(error) => debug!("link {id}: {error}"),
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
    let (writer, reader, route) = Opener::first(config, &tuning, &offer.key, offer.routes)?;
    let (ready, joined) = channel();
    let opener = Opener { config: Arc::new(config.clone()), tuning, key: offer.key, next: Arc::default(), ready, route };
    Ok(Opened::V2(Box::new(Channel { writer, reader, joined, opener: Some(opener) })))
}

fn warn_unencrypted() {
    say("Version", "Warning: the other side has an older bbcp, so this copy is not encrypted.");
}

fn accept(config: &Config, listener: Listener, key: Key, required: bool) -> Res<Opened> {
    let deadline = Instant::now() + FIRST_CONTACT;
    let punched = route::answer_all(config, &Tuning::automatic(config));
    while Instant::now() < deadline {
        let stream = match listener.poll(GLANCE) {
            Ok(Some(stream)) => stream,
            Ok(None) => match punched.try_recv() {
                Ok(stream) => stream,
                Err(_) => continue,
            },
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
                    route::accepted(&stream);
                    let (ready, joined) = channel();
                    accept_links(listener, punched, key, ready);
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

/// Take links from the listener and from connections made by both sides.
fn accept_links(listener: Listener, punched: Receiver<TcpStream>, key: Key, ready: Sender<Link>) {
    let door = Door { key, ready, busy: Arc::default() };
    let other = door.clone();
    thread::spawn(move || punched.iter().for_each(|stream| other.admit(stream)));
    thread::spawn(move || loop {
        match listener.poll(Duration::from_secs(60)) {
            Ok(Some(stream)) => door.admit(stream),
            Ok(None) => {}
            Err(_) => thread::sleep(Duration::from_millis(50)),
        }
    });
}

#[derive(Clone)]
struct Door {
    key: Key,
    ready: Sender<Link>,
    busy: Arc<AtomicUsize>,
}

impl Door {
    /// Let a stream in if it knows the key.
    fn admit(&self, stream: TcpStream) {
        if self.busy.load(Ordering::SeqCst) >= MOST_HANDSHAKES {
            return;
        }
        self.busy.fetch_add(1, Ordering::SeqCst);
        let door = self.clone();
        thread::spawn(move || {
            let accepted = with_timeout(&stream, HANDSHAKE_TIMEOUT, || respond(stream.try_clone()?, &door.key));
            door.busy.fetch_sub(1, Ordering::SeqCst);
            if let Ok((purpose, writer, reader)) = accepted {
                if let Some(id) = purpose.strip_prefix(b"link").and_then(|id| id.try_into().ok()) {
                    let _ = door.ready.send(Link { id: u32::from_le_bytes(id), writer, reader });
                }
            }
        });
    }
}

fn side(config: &Config) -> &'static str {
    if config.role == Role::Source { "source" } else { "sink" }
}
