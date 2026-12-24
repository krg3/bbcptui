//! Ways to connect the agents when a firewall blocks the listener's port.
//!
//! The agents can always exchange short messages, because the control process
//! holds an ssh connection to both. That is enough to let both sides connect
//! to each other at the same moment. Each firewall then sees a connection from
//! its own side and lets the answer in. This is TCP's simultaneous open, known
//! as hole punching. If that fails too, the connections go through ssh itself.
//!
//! The connecting agent decides. It prints requests, and the control process
//! passes them on. Whatever the route, every connection starts with the same
//! encrypted handshake, so a route needs no trust.

use std::collections::VecDeque;
use std::io;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use socket2::{Domain, Protocol, Socket, Type};

use crate::config::Config;
use crate::debug;
use crate::msg::show;
use crate::net::{resolve, try_connect, words, Tuning};
use crate::sys;

pub const DIRECT: u8 = 1;
pub const PUNCH: u8 = 2;
pub const SSH: u8 = 4;
pub const ANY: u8 = DIRECT | PUNCH | SSH;

/// What the listener prints after its port if it knows this module.
pub const ANNOUNCEMENT: &str = " Routes: 1";
/// Starts the requests that the connecting agent prints.
pub const REQUEST: &str = "300";

/// Most streams through ssh. Each is a login of its own, and servers refuse
/// many at once.
const SSH_STREAMS: usize = 8;
/// A direct connection gets this long before the other routes are tried too.
const HEAD_START: Duration = Duration::from_millis(1500);
/// How long one pair of ports is tried. A packet that is lost comes again
/// after one second, and then after two more.
const PAIR_TIME: Duration = Duration::from_millis(3500);
const PAIRS: usize = 3;
/// When ssh is tried, while the last pairs of ports still are.
const PATIENCE: Duration = Duration::from_secs(5);
const SSH_WAIT: Duration = Duration::from_secs(20);

/// Ports that systems do not hand out by themselves, mostly.
const PUNCH_PORTS: std::ops::Range<u16> = 20000..32000;

pub fn parse(text: &[u8]) -> Option<u8> {
    match text {
        b"any" => Some(ANY),
        b"direct" => Some(DIRECT),
        b"punch" => Some(PUNCH),
        b"ssh" => Some(SSH),
        _ => None,
    }
}

fn name(route: u8) -> &'static str {
    match route {
        DIRECT => "directly",
        PUNCH => "from both sides at once, because the port is blocked",
        _ => "through ssh, because the port is blocked. This can be slower",
    }
}

// Messages that the control process passes to the listener

#[derive(Debug, PartialEq, Eq)]
struct Meeting {
    /// Where the other agent is, or `-` for where the ssh login came from.
    host: String,
    theirs: u16,
    ours: u16,
}

static MEETINGS: (Mutex<VecDeque<Meeting>>, Condvar) = (Mutex::new(VecDeque::new()), Condvar::new());
/// Whether the control process was asked for a connection through ssh.
static ASKED_FOR_SSH: AtomicBool = AtomicBool::new(false);
/// Whether the connections of this agent go through ssh.
static THROUGH_SSH: AtomicBool = AtomicBool::new(false);

/// Handle a line that the control process sent after the arguments.
pub fn told(line: &[u8]) {
    match words(line.trim_ascii())[..] {
        [b"punch", host, theirs, ours] => {
            let (Ok(theirs), Ok(ours)) = (show(theirs).parse(), show(ours).parse()) else { return };
            let mut meetings = MEETINGS.0.lock().unwrap();
            // Nobody asks for this many. Do not grow without end.
            if meetings.len() < 1024 {
                meetings.push_back(Meeting { host: show(host), theirs, ours });
                MEETINGS.1.notify_one();
            }
        }
        [b"ssh"] => ASKED_FOR_SSH.store(true, Ordering::SeqCst),
        _ => {}
    }
}

/// The most streams to use, which depends on the route.
pub fn most_streams(wanted: usize) -> usize {
    if THROUGH_SSH.load(Ordering::SeqCst) { wanted.min(SSH_STREAMS) } else { wanted }
}

/// Note the route of the first connection on the listening side.
pub fn accepted(stream: &TcpStream) {
    let own = stream.peer_addr().is_ok_and(|peer| peer.ip().to_canonical().is_loopback());
    THROUGH_SSH.store(own && ASKED_FOR_SSH.load(Ordering::SeqCst), Ordering::SeqCst);
}

// Connecting from both sides

fn bound(local: u16, peer: &SocketAddr, tuning: &Tuning) -> io::Result<Socket> {
    let socket = Socket::new(Domain::for_address(*peer), Type::STREAM, Some(Protocol::TCP))?;
    socket.set_reuse_address(true)?;
    tuning.apply(&socket)?;
    let any: IpAddr = if peer.is_ipv4() { Ipv4Addr::UNSPECIFIED.into() } else { Ipv6Addr::UNSPECIFIED.into() };
    socket.bind(&SocketAddr::new(any, local).into())?;
    Ok(socket)
}

/// Connect to a peer that connects to us, until the time is over.
fn meet(mut socket: Socket, peer: SocketAddr, tuning: &Tuning, stop: &AtomicBool) -> io::Result<TcpStream> {
    let deadline = Instant::now() + PAIR_TIME;
    let local = socket.local_addr()?.as_socket().map_or(0, |address| address.port());
    loop {
        let left = deadline.saturating_duration_since(Instant::now()).max(Duration::from_millis(1));
        let problem = match socket.connect_timeout(&peer.into(), left) {
            Ok(()) => {
                // connect_timeout leaves nothing behind but the connection.
                debug!("met {peer} from port {local}");
                return Ok(socket.into());
            }
            Err(error) => error,
        };
        // A refusal means that the other side was not there yet. Be gone as
        // briefly as possible, because its attempt may arrive at any moment.
        if Instant::now() >= deadline || stop.load(Ordering::SeqCst) {
            return Err(problem);
        }
        drop(socket);
        thread::sleep(Duration::from_millis(10));
        socket = bound(local, &peer, tuning)?;
    }
}

/// Ask the other agent to connect from `lport`, and connect to it.
fn punch(config: &Config, tuning: &Tuning, stop: &AtomicBool) -> io::Result<TcpStream> {
    let host = config.callback.as_ref().map_or("", |(host, _)| host);
    let mut problem = io::Error::from(io::ErrorKind::AddrNotAvailable);
    for pair in 0..PAIRS {
        if stop.load(Ordering::SeqCst) {
            break;
        }
        // The server's end is chosen here as well, which saves a round trip.
        // Another pair is tried if it is taken there.
        let random = u16::from_le_bytes(sys::random_bytes().map_err(|_| io::Error::other("no random numbers"))?);
        let theirs = PUNCH_PORTS.start + random % (PUNCH_PORTS.end - PUNCH_PORTS.start);
        let peers = resolve(host, theirs, config.ipv4)?;
        let peer = peers[pair % peers.len()];
        let socket = bound(0, &peer, tuning)?;
        let ours = socket.local_addr()?.as_socket().map_or(0, |address| address.port());
        request(format_args!("Punch: {ours} {theirs}"));
        match meet(socket, peer, tuning, stop) {
            Ok(stream) => return Ok(stream),
            Err(error) => problem = error,
        }
    }
    Err(problem)
}

fn request(text: std::fmt::Arguments) {
    println!("{REQUEST} {text}");
    let _ = io::Write::flush(&mut io::stdout());
}

/// Where our ssh login came from, as this host sees it.
fn login_address() -> Option<IpAddr> {
    let connection = std::env::var("SSH_CONNECTION").ok()?;
    let address = connection.split_whitespace().next()?;
    // Addresses of one link have a zone at the end.
    address.split('%').next()?.parse().ok().map(|address: IpAddr| address.to_canonical())
}

fn answer(config: &Config, tuning: &Tuning, meeting: &Meeting) -> io::Result<TcpStream> {
    let peers = if meeting.host == "-" {
        let address = login_address().ok_or_else(|| io::Error::other("the address of the other side is not known"))?;
        vec![SocketAddr::new(address, meeting.theirs)]
    } else {
        resolve(&meeting.host, meeting.theirs, config.ipv4)?
    };
    meet(bound(meeting.ours, &peers[0], tuning)?, peers[0], tuning, &AtomicBool::new(false))
}

/// Connect to the other agent whenever it asks for that.
pub fn answer_all(config: &Config, tuning: &Tuning) -> Receiver<TcpStream> {
    let (sender, streams) = channel();
    let (config, tuning) = (Arc::new(config.clone()), tuning.clone());
    thread::spawn(move || loop {
        let meeting = {
            let mut meetings = MEETINGS.0.lock().unwrap();
            loop {
                match meetings.pop_front() {
                    Some(meeting) => break meeting,
                    None => meetings = MEETINGS.1.wait(meetings).unwrap(),
                }
            }
        };
        let (sender, config, tuning) = (sender.clone(), config.clone(), tuning.clone());
        thread::spawn(move || match answer(&config, &tuning, &meeting) {
            Ok(stream) => {
                let _ = sender.send(stream);
            }
            Err(error) => debug!("{meeting:?}: {error}"),
        });
    });
    streams
}

// Through ssh

/// Have the control process connect to a port here and to the listener.
fn through_ssh() -> io::Result<TcpStream> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    listener.set_nonblocking(true)?;
    request(format_args!("Ssh: {}", listener.local_addr()?.port()));
    let deadline = Instant::now() + SSH_WAIT;
    loop {
        match listener.accept() {
            Ok((stream, _)) => {
                stream.set_nonblocking(false)?;
                stream.set_nodelay(true)?;
                return Ok(stream);
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock && Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(5));
            }
            Err(error) => return Err(error),
        }
    }
}

// Choosing

type Attempt = Box<dyn FnOnce(&Config, &Tuning, &AtomicBool) -> io::Result<TcpStream> + Send>;

pub struct Found {
    pub route: u8,
    pub stream: io::Result<TcpStream>,
}

/// A flag that threads can wait for.
type Signal = Arc<(Mutex<bool>, Condvar)>;

fn signal(on: bool) -> Signal {
    Arc::new((Mutex::new(on), Condvar::new()))
}

fn raise(signal: &Signal) {
    *signal.0.lock().unwrap() = true;
    signal.1.notify_all();
}

/// Wait until the flag is up or the time is over.
fn await_signal(signal: &Signal, limit: Duration) {
    let up = signal.0.lock().unwrap();
    drop(signal.1.wait_timeout_while(up, limit, |up| !*up));
}

/// Try the allowed routes, the fastest first. Each success is sent, and one
/// failure for every route. Dropping the receiver ends the search.
///
/// `preferred` is the route that worked last time between these hosts. It
/// starts at once, alongside the direct connection, which wins if the port is
/// open by now.
pub fn search(config: &Config, tuning: &Tuning, routes: u8, preferred: u8) -> Search {
    let (sender, found) = channel();
    let stop = Arc::new(AtomicBool::new(false));
    let refused = signal(routes & DIRECT == 0);
    let punch_failed = signal(routes & PUNCH == 0);
    let preferred = preferred & routes & !DIRECT;
    let run = |route: u8, work: Attempt| {
        let (config, tuning, sender, stop) = (config.clone(), tuning.clone(), sender.clone(), stop.clone());
        thread::spawn(move || {
            let stream = work(&config, &tuning, &stop);
            if !stop.load(Ordering::SeqCst) {
                let _ = sender.send(Found { route, stream });
            }
        });
    };
    if routes & DIRECT != 0 {
        let refused = refused.clone();
        run(DIRECT, Box::new(move |config, tuning, _| {
            let result = try_connect(config, tuning);
            // A connection that works ends the search once it has logged in.
            // Only a failure lets the other routes start early.
            if result.is_err() {
                raise(&refused);
            }
            result
        }));
    }
    if routes & PUNCH != 0 {
        let (refused, punch_failed) = (refused.clone(), punch_failed.clone());
        run(PUNCH, Box::new(move |config, tuning, stop| {
            // Until the direct connection had its chance.
            if preferred != PUNCH {
                await_signal(&refused, HEAD_START);
            }
            let result = punch(config, tuning, stop);
            if result.is_err() {
                raise(&punch_failed);
            }
            result
        }));
    }
    if routes & SSH != 0 {
        let refused = refused.clone();
        run(SSH, Box::new(move |_, _, stop| {
            if preferred != SSH {
                await_signal(&refused, HEAD_START);
                // Also until the other side had its chance to answer, unless
                // that has failed already.
                await_signal(&punch_failed, PATIENCE);
            }
            if stop.load(Ordering::SeqCst) {
                return Err(io::ErrorKind::Interrupted.into());
            }
            through_ssh()
        }));
    }
    Search { found, stop, refused }
}

pub struct Search {
    found: Receiver<Found>,
    stop: Arc<AtomicBool>,
    refused: Signal,
}

impl Search {
    pub fn next(&self, limit: Duration) -> Result<Found, RecvTimeoutError> {
        self.found.recv_timeout(limit)
    }

    /// The direct connection was made but could not log in, so the other
    /// routes need not wait for it.
    pub fn direct_failed(&self) {
        raise(&self.refused);
    }

    /// Keep this route for the streams that follow.
    pub fn decide(&self, config: &Config, route: u8) {
        self.stop.store(true, Ordering::SeqCst);
        THROUGH_SSH.store(route == SSH, Ordering::SeqCst);
        debug!("connected {}", name(route));
        if config.verbose && route != DIRECT {
            crate::msg::say("Route", format_args!("Connected {}.", name(route)));
        }
        // For the control process, which remembers it for next time. One
        // that offers no other routes would not know this request.
        if config.offer.as_ref().is_some_and(|offer| offer.routes != DIRECT) {
            request(format_args!("Route: {route}"));
        }
    }
}

impl Drop for Search {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

/// Open another stream the way that worked before.
pub fn again(config: &Config, tuning: &Tuning, route: u8) -> io::Result<TcpStream> {
    match route {
        PUNCH => punch(config, tuning, &AtomicBool::new(false)),
        SSH => through_ssh(),
        _ => try_connect(config, tuning),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn messages_from_the_control_process() {
        told(b"punch - 40000 25000\n");
        told(b"punch host x 1\n");
        told(b"something else\n");
        assert_eq!(MEETINGS.0.lock().unwrap().pop_front(), Some(Meeting { host: "-".into(), theirs: 40000, ours: 25000 }));
        assert!(MEETINGS.0.lock().unwrap().is_empty());
    }

    #[test]
    fn route_names() {
        assert_eq!((parse(b"any"), parse(b"ssh"), parse(b"x")), (Some(ANY), Some(SSH), None));
    }
}
