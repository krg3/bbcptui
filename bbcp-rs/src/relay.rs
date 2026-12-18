//! Connections through ssh, for agents that cannot reach each other.
//!
//! The control process joins two ends. An end on its own host is a connection
//! to the agent's port. On another host, ssh starts this program there, which
//! connects to the port and passes everything on.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, Shutdown, TcpStream};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;

use crate::debug;
use crate::msg::{fail, io_fail, show, Res};

/// Printed by the far end when it is connected. A login script may print
/// something before it.
const READY: &[u8] = b"210 Relay ready";
const BUFFER: usize = 128 << 10;

/// Pass bytes on until either side ends.
fn pump(mut from: impl Read, mut to: impl Write) {
    let mut buffer = vec![0; BUFFER];
    while let Ok(read @ 1..) = from.read(&mut buffer) {
        if to.write_all(&buffer[..read]).and_then(|()| to.flush()).is_err() {
            break;
        }
    }
}

fn connect(port: u16) -> io::Result<TcpStream> {
    let stream = TcpStream::connect((Ipv4Addr::LOCALHOST, port))?;
    stream.set_nodelay(true)?;
    Ok(stream)
}

/// The far end: `bbcp RLY port`.
pub fn run(port: &[u8]) -> Res<()> {
    let Ok(port) = show(port).parse() else { return fail(1, "Relay", "Invalid port.") };
    let stream = match connect(port) {
        Ok(stream) => stream,
        Err(error) => return io_fail(&error, "Relay", format_args!("connecting to port {port} here")),
    };
    let mut output = io::stdout().lock();
    let started = [READY, b"\n"].concat();
    if output.write_all(&started).and_then(|()| output.flush()).is_err() {
        return Ok(());
    }
    let Ok(writer) = stream.try_clone() else { return fail(1, "Relay", "Cannot copy the connection.") };
    thread::spawn(move || {
        pump(io::stdin(), &writer);
        let _ = writer.shutdown(Shutdown::Both);
    });
    pump(&stream, output);
    Ok(())
}

/// Where an agent is, for joining.
#[derive(Clone)]
pub struct Place {
    /// What runs bbcp there, or nothing for this host.
    pub command: Option<Vec<Vec<u8>>>,
}

type Ends = (Box<dyn Read + Send>, Box<dyn Write + Send>, Closer);

enum Closer {
    Stream(TcpStream),
    Process(Child),
}

impl Closer {
    fn close(&mut self) {
        match self {
            Closer::Stream(stream) => {
                let _ = stream.shutdown(Shutdown::Both);
            }
            Closer::Process(child) => {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

/// Whether logins of their own work, or every stream has to share the one that
/// the user configured.
static SHARE: AtomicBool = AtomicBool::new(false);

impl Place {
    fn open(&self, port: u16, first: bool) -> io::Result<Ends> {
        let Some(command) = &self.command else {
            let stream = connect(port)?;
            return Ok((Box::new(stream.try_clone()?), Box::new(stream.try_clone()?), Closer::Stream(stream)));
        };
        let is_ssh = command[0] == b"ssh" || command[0].ends_with(b"/ssh");
        // Streams in one ssh connection would share the speed of one. The
        // first one only carries messages, and should not wait for a login.
        if is_ssh && !first && !SHARE.load(Ordering::SeqCst) {
            let mut own = command.clone();
            // ssh uses the first value of an option. Nobody can answer questions.
            own.splice(1..1, [&b"-oControlPath=none"[..], b"-oBatchMode=yes"].map(<[u8]>::to_vec));
            match start(&own, port, true) {
                Ok(ends) => return Ok(ends),
                Err(error) => debug!("a login of its own failed: {error}"),
            }
            SHARE.store(true, Ordering::SeqCst);
        }
        start(command, port, false)
    }
}

fn start(command: &[Vec<u8>], port: u16, quiet: bool) -> io::Result<Ends> {
    use std::ffi::OsStr;
    use crate::plat::OsStrExt;
    debug!("running {} RLY {port}", show(&command.join(&b' ')));
    let mut child = crate::plat::quiet(&mut Command::new(OsStr::from_bytes(&command[0])))
        .args(command[1..].iter().map(|word| OsStr::from_bytes(word))).args(["RLY", &port.to_string()])
        .stdin(Stdio::piped()).stdout(Stdio::piped())
        .stderr(if quiet { Stdio::null() } else { Stdio::inherit() }).spawn()?;
    let (input, output) = (child.stdin.take().expect("piped"), child.stdout.take().expect("piped"));
    let mut output = BufReader::with_capacity(BUFFER, output);
    let mut line = Vec::new();
    loop {
        line.clear();
        if output.read_until(b'\n', &mut line)? == 0 {
            let _ = child.kill();
            let _ = child.wait();
            return Err(io::Error::other("the other end did not start"));
        }
        if line.trim_ascii() == READY {
            return Ok((Box::new(output), Box::new(input), Closer::Process(child)));
        }
    }
}

/// Join a port on one host with a port on another, in the background.
pub fn join(ends: [(Place, u16); 2], first: bool) {
    thread::spawn(move || {
        let mut open = Vec::new();
        for (place, port) in ends {
            match place.open(port, first) {
                Ok(end) => open.push(end),
                Err(error) => {
                    debug!("connection through ssh: {error}");
                    open.iter_mut().for_each(|(_, _, closer): &mut Ends| closer.close());
                    return;
                }
            }
        }
        let ((far_in, far_out, mut far), (near_in, near_out, mut near)) = (open.remove(0), open.remove(0));
        let (done, ended) = std::sync::mpsc::channel();
        let other = done.clone();
        thread::spawn(move || {
            pump(far_in, near_out);
            let _ = done.send(());
        });
        thread::spawn(move || {
            pump(near_in, far_out);
            let _ = other.send(());
        });
        // An agent closes both directions when it is done. What was sent last
        // is on its way by then, so let the other direction finish.
        let _ = ended.recv();
        let _ = ended.recv_timeout(std::time::Duration::from_secs(2));
        far.close();
        near.close();
    });
}
