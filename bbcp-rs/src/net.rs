//! Sockets: listening, connecting, tuning, and the line-based control stream.

#[cfg(unix)]
use std::ffi::{CStr, CString};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream, ToSocketAddrs};
#[cfg(unix)]
use std::os::fd::AsRawFd;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use socket2::{Domain, Protocol, SockRef, Socket, Type};

use crate::config::{Config, Role};
use crate::debug;
use crate::msg::{describe, errno, fail, io_fail, say, Res};

const DEFAULT_PORTS: (u16, u16) = (5031, 5039);
const LONG_PATH_WINDOW: i64 = 4 << 20;
const ACCEPT_WAIT: Duration = Duration::from_secs(30);

/// Socket buffer settings negotiated between the two ends.
#[derive(Debug, Clone)]
pub struct Tuning {
    pub window: i64,
    pub autotune: bool,
    sender: bool,
    qos: u32,
}

impl Tuning {
    pub fn new(config: &Config) -> Tuning {
        let sender = config.role == Role::Source;
        let most = if config.max_window > 0 { config.max_window } else { largest_window(sender) };
        let window = if most > 0 { config.window.min(most) } else { config.window };
        if window < config.window && config.very_verbose && sender {
            say("Config", format_args!("Window size reduced to {window} bytes."));
        }
        debug!("window {window} of at most {most}");
        Tuning { window, autotune: kernel_autotunes() && !config.fixed_window, sender, qos: config.qos }
    }

    /// For connections that adapt to the path. Linux sizes their buffers well
    /// by itself. Elsewhere, start with room for a long path.
    pub fn automatic(config: &Config) -> Tuning {
        let mut config = config.clone();
        if !config.fixed_window && config.max_window == 0 {
            config.window = config.window.max(LONG_PATH_WINDOW);
        }
        Tuning::new(&config)
    }

    pub fn apply(&self, socket: &Socket) -> io::Result<()> {
        socket.set_tcp_nodelay(true)?;
        socket.set_keepalive(true)?;
        if self.qos != 0 {
            // Not every system accepts this on a dual-stack socket.
            if let Err(error) = socket.set_tos_v4(self.qos) {
                say("Network", format_args!("{} setting IP_TOS", describe(&error)));
            }
        }
        if !self.autotune {
            let size = if self.sender { self.window - self.window / 5 } else { self.window } as usize;
            let result = if self.sender {
                socket.set_send_buffer_size(size)
            } else {
                socket.set_recv_buffer_size(size)
            };
            if let Err(error) = result {
                say("Network", format_args!("{} setting a {size} byte window", describe(&error)));
            }
        }
        Ok(())
    }

    pub fn report(&self, host: &str, socket: &TcpStream, last: bool) {
        let socket = SockRef::from(socket);
        let (end, way, size) = if self.sender {
            ("Source", "send", socket.send_buffer_size())
        } else {
            ("Target", "recv", socket.recv_buffer_size())
        };
        let kind = if last { "a final" } else if self.autotune { "initial" } else { "a fixed" };
        crate::msg::line(format_args!("{end} {host} using {kind} {way} window of {}", size.unwrap_or(0)));
    }
}

#[cfg(target_os = "linux")]
fn kernel_setting(path: &str) -> Option<i64> {
    std::fs::read_to_string(path).ok()?.split_whitespace().next()?.parse().ok()
}

#[cfg(target_os = "linux")]
fn kernel_autotunes() -> bool {
    kernel_setting("/proc/sys/net/ipv4/tcp_moderate_rcvbuf") == Some(1)
}

#[cfg(not(target_os = "linux"))]
fn kernel_autotunes() -> bool {
    false
}

#[cfg(target_os = "linux")]
fn largest_window(sender: bool) -> i64 {
    let name = if sender { "wmem_max" } else { "rmem_max" };
    // The kernel doubles the requested size to allow for its own overhead.
    kernel_setting(&format!("/proc/sys/net/core/{name}"))
        .map_or(0, |size| size.min(1 << 29) * 2 / 8192 * 8192)
}

/// Search for the largest socket buffer the system grants.
#[cfg(not(target_os = "linux"))]
fn largest_window(sender: bool) -> i64 {
    let Ok(socket) = Socket::new(Domain::IPV4, Type::STREAM, None) else { return 0 };
    let granted = |size: i64| {
        let result = if sender {
            socket.set_send_buffer_size(size as usize)
        } else {
            socket.set_recv_buffer_size(size as usize)
        };
        result.is_ok()
    };
    let (mut low, mut high) = (0, 1 << 30);
    while high - low > 1024 {
        let middle = low + (high - low) / 2;
        if granted(middle) { low = middle } else { high = middle }
    }
    low
}

/// The name or address that other hosts can use to reach this one.
pub fn own_name(numeric: bool, ipv4: bool) -> String {
    look_up_own_name(numeric, ipv4).unwrap_or_else(|| "localhost".into())
}

fn look_up_own_name(numeric: bool, ipv4: bool) -> Option<String> {
    #[cfg(windows)]
    let name = crate::sys::host_name()?;
    #[cfg(unix)]
    let mut buffer = [0u8; 256];
    // SAFETY: the buffer keeps a terminating null because its last byte is not offered.
    #[cfg(unix)]
    let name = unsafe {
        if libc::gethostname(buffer.as_mut_ptr().cast(), buffer.len() - 1) != 0 {
            return None;
        }
        CStr::from_bytes_until_nul(&buffer).ok()?.to_str().ok()?.to_string()
    };
    let address = resolve(&name, 0, ipv4).ok()?.into_iter().next()?;
    if !numeric {
        if let Some(name) = reverse(&address) {
            return Some(name);
        }
    }
    Some(match address {
        SocketAddr::V4(address) => address.ip().to_string(),
        SocketAddr::V6(address) => format!("[{}]", address.ip()),
    })
}

/// Windows gives names through its own calls. The address does as well.
#[cfg(windows)]
fn reverse(_: &SocketAddr) -> Option<String> {
    None
}

#[cfg(unix)]
fn reverse(address: &SocketAddr) -> Option<String> {
    let address = socket2::SockAddr::from(*address);
    let mut buffer = [0u8; 1025];
    // SAFETY: both pointers come with their true lengths.
    let result = unsafe {
        libc::getnameinfo(
            address.as_ptr().cast(), address.len(),
            buffer.as_mut_ptr().cast(), buffer.len() as _,
            std::ptr::null_mut(), 0, libc::NI_NAMEREQD,
        )
    };
    let name = CStr::from_bytes_until_nul(&buffer).ok()?.to_str().ok()?;
    (result == 0 && !name.is_empty()).then(|| name.to_ascii_lowercase())
}

pub fn resolve(host: &str, port: u16, ipv4: bool) -> io::Result<Vec<SocketAddr>> {
    let host = host.strip_prefix('[').and_then(|host| host.strip_suffix(']')).unwrap_or(host);
    let found: Vec<SocketAddr> = (host, port).to_socket_addrs()?.filter(|address| !ipv4 || address.is_ipv4()).collect();
    if found.is_empty() {
        return Err(io::Error::new(io::ErrorKind::NotFound, "no usable address found"));
    }
    Ok(found)
}

/// Windows has no /etc/services.
#[cfg(windows)]
fn service_port(_: &str) -> Option<u16> {
    None
}

/// Look up a port in /etc/services, where sites may reserve a range for bbcp.
#[cfg(unix)]
fn service_port(name: &str) -> Option<u16> {
    let name = CString::new(name).ok()?;
    // SAFETY: the static record is read at once, before other threads start.
    unsafe {
        let record = libc::getservbyname(name.as_ptr(), c"tcp".as_ptr());
        (!record.is_null()).then(|| u16::from_be((*record).s_port as u16))
    }
}

pub struct Listener {
    listener: TcpListener,
    pub port: u16,
    tuning: Tuning,
}

impl Listener {
    pub fn bind(config: &Config, tuning: &Tuning) -> Res<Listener> {
        let reserved = || {
            let (first, last) = (service_port("bbcpfirst")?, service_port("bbcplast")?);
            (first <= last).then_some((first, last))
        };
        let ranges = match config.ports.or_else(reserved) {
            Some(range) => vec![range],
            None => vec![DEFAULT_PORTS, (0, 0)],
        };
        let mut problem = io::Error::from(io::ErrorKind::AddrInUse);
        for (first, last) in ranges {
            for port in first..=last {
                match Listener::listen(port, config.ipv4, tuning) {
                    Ok(listener) => return Ok(listener),
                    Err(error) => problem = error,
                }
            }
        }
        io_fail(&problem, "Bind", "binding socket")
    }

    fn listen(port: u16, ipv4: bool, tuning: &Tuning) -> io::Result<Listener> {
        let open = |domain| Socket::new(domain, Type::STREAM, Some(Protocol::TCP));
        let (socket, address) = match open(Domain::IPV6) {
            Ok(socket) if !ipv4 => {
                // Accept IPv4 connections too.
                socket.set_only_v6(false)?;
                (socket, SocketAddr::from((Ipv6Addr::UNSPECIFIED, port)))
            }
            _ => (open(Domain::IPV4)?, SocketAddr::from((Ipv4Addr::UNSPECIFIED, port))),
        };
        socket.set_reuse_address(true)?;
        // The window must be set before the connection handshake.
        tuning.apply(&socket)?;
        socket.bind(&address.into())?;
        socket.listen(128)?;
        let listener = TcpListener::from(socket);
        let port = listener.local_addr()?.port();
        Ok(Listener { listener, port, tuning: tuning.clone() })
    }

    /// Wait for a connection for a limited time.
    pub fn poll(&self, wait: Duration) -> io::Result<Option<TcpStream>> {
        #[cfg(windows)]
        if !crate::sys::wait_socket(&self.listener, false, Some(wait))? {
            return Ok(None);
        }
        #[cfg(unix)]
        let mut poll = libc::pollfd { fd: self.listener.as_raw_fd(), events: libc::POLLIN, revents: 0 };
        // SAFETY: poll is given one valid entry.
        #[cfg(unix)]
        match unsafe { libc::poll(&mut poll, 1, wait.as_millis() as libc::c_int) } {
            0 => return Ok(None),
            1.. => {}
            _ => {
                let error = io::Error::last_os_error();
                return if error.kind() == io::ErrorKind::Interrupted { Ok(None) } else { Err(error) };
            }
        }
        let (stream, _) = self.listener.accept()?;
        // This fails if the client has already gone. Its login will tell.
        if let Err(error) = self.tuning.apply(&SockRef::from(&stream)) {
            debug!("setting socket options: {error}");
        }
        Ok(Some(stream))
    }

    /// Change the settings of connections accepted from now on.
    pub fn set_tuning(&mut self, tuning: &Tuning) {
        self.tuning = tuning.clone();
    }

    pub fn accept(&self) -> Res<TcpStream> {
        let deadline = Instant::now() + ACCEPT_WAIT;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            match self.poll(left) {
                Ok(Some(stream)) => return Ok(stream),
                Ok(None) if left.is_zero() => {
                    return fail(libc::ETIMEDOUT, "Accept", format_args!("Accept timed out on port {}", self.port));
                }
                Ok(None) => {}
                Err(error) => {
                    say("Accept", format_args!("{} performing accept on port {}", describe(&error), self.port));
                    std::thread::sleep(Duration::from_millis(50));
                }
            }
        }
    }

    /// Tell the control process where to connect. bbcp 17.12 ignores the
    /// protocol field.
    pub fn announce(&self, config: &Config) {
        let host = own_name(config.no_dns, config.ipv4);
        let host = if host == "localhost" { String::new() } else { format!(" Host: {host}") };
        let protocol = if config.offer.is_some() { " Proto: 2" } else { "" };
        let routes = if config.offer.is_some() { [crate::v2::route::ANNOUNCEMENT, crate::v2::EARLY].concat() } else { String::new() };
        // Older versions look for the protocol at the end.
        println!("200 Port: {}{host}{routes}{protocol}", self.port);
    }
}

fn attempt(address: &SocketAddr, tuning: &Tuning) -> io::Result<TcpStream> {
    let socket = Socket::new(Domain::for_address(*address), Type::STREAM, Some(Protocol::TCP))?;
    tuning.apply(&socket)?;
    socket.connect(&(*address).into())?;
    debug!("connected to {address}");
    Ok(socket.into())
}

/// Connect once, and leave problems to the caller.
pub fn try_connect(config: &Config, tuning: &Tuning) -> io::Result<TcpStream> {
    let Some((host, port)) = &config.callback else { return Err(io::ErrorKind::InvalidInput.into()) };
    let mut problem = io::Error::from(io::ErrorKind::AddrNotAvailable);
    for address in resolve(host, *port, config.ipv4)? {
        match attempt(&address, tuning) {
            Ok(stream) => return Ok(stream),
            Err(error) => problem = error,
        }
    }
    Err(problem)
}

pub fn connect(config: &Config, tuning: &Tuning, retries: u32) -> Res<TcpStream> {
    let Some((host, port)) = &config.callback else {
        return fail(1, "Connect", "Callback host not specified.");
    };
    let addresses = match resolve(host, *port, config.ipv4) {
        Ok(addresses) => addresses,
        Err(error) => return fail(errno(&error), "Connect", format_args!("Unable to connect to {host}; {}", describe(&error))),
    };
    let mut tries = 0;
    loop {
        let mut problem = io::Error::from(io::ErrorKind::AddrNotAvailable);
        for address in &addresses {
            match attempt(address, tuning) {
                Ok(stream) => return Ok(stream),
                Err(error) => problem = error,
            }
        }
        tries += 1;
        if tries > retries || problem.kind() != io::ErrorKind::ConnectionRefused {
            return io_fail(&problem, "Connect", format_args!("unable to connect to port {host}:{port}"));
        }
        std::thread::sleep(Duration::from_secs(1));
    }
}

/// The half of a control stream that sends lines. Clones share one lock so
/// that keepalives never split a command.
#[derive(Clone)]
pub struct Sender(Arc<Mutex<TcpStream>>);

impl Sender {
    pub fn send(&self, text: &[u8]) -> io::Result<()> {
        self.0.lock().unwrap().write_all(text)
    }
}

pub struct Control {
    reader: BufReader<TcpStream>,
    pub sender: Sender,
    pub peer: String,
}

impl Control {
    pub fn new(stream: TcpStream) -> Res<Control> {
        let peer = stream.peer_addr().ok().map_or_else(|| "peer".into(), |address| {
            reverse(&address).unwrap_or_else(|| address.ip().to_canonical().to_string())
        });
        match stream.try_clone() {
            Ok(copy) => Ok(Control { reader: BufReader::new(copy), sender: Sender(Arc::new(Mutex::new(stream))), peer }),
            Err(error) => io_fail(&error, "Network", "copying the control socket"),
        }
    }

    pub fn send(&self, text: &[u8]) -> Res<()> {
        debug!("sending to {}: {}", self.peer, crate::msg::show(text).trim_end());
        self.sender.send(text).or_else(|error| io_fail(&error, "Put", format_args!("writing to {}", self.peer)))
    }

    /// Read one line without its ending. `None` means the peer closed.
    pub fn line(&mut self) -> Res<Option<Vec<u8>>> {
        let mut line = Vec::new();
        match self.reader.read_until(b'\n', &mut line) {
            Ok(_) if line.last() == Some(&b'\n') => {
                line.pop();
                debug!("received from {}: {}", self.peer, crate::msg::show(&line));
                Ok(Some(line))
            }
            Ok(_) => Ok(None),
            // The peer exits without reading everything when it fails.
            Err(error) if error.kind() == io::ErrorKind::ConnectionReset => Ok(None),
            Err(error) => io_fail(&error, "GetLine", format_args!("reading from {}", self.peer)),
        }
    }
}

impl Control {
    /// After a failure, wait briefly for the exit code the sink sends.
    pub fn exit_code(&mut self) -> Option<i32> {
        self.reader.get_ref().set_read_timeout(Some(Duration::from_secs(3))).ok()?;
        loop {
            let mut line = Vec::new();
            self.reader.read_until(b'\n', &mut line).ok().filter(|&read| read > 0)?;
            if let [b"exit", code] = words(line.trim_ascii())[..] {
                return std::str::from_utf8(code).ok()?.parse().ok();
            }
        }
    }
}

/// Read a short line one byte at a time, leaving the rest in the socket.
pub fn unbuffered_line(stream: &mut TcpStream) -> io::Result<Vec<u8>> {
    let mut line = Vec::new();
    let mut byte = [0];
    while line.len() < 512 {
        if stream.read(&mut byte)? == 0 || byte[0] == b'\n' {
            return Ok(line);
        }
        line.push(byte[0]);
    }
    Err(io::Error::new(io::ErrorKind::InvalidData, "Line too long"))
}

pub fn words(line: &[u8]) -> Vec<&[u8]> {
    line.split(|&c| c == b' ').filter(|word| !word.is_empty()).collect()
}
