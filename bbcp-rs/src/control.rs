//! The process the user starts. It runs an agent on each host, introduces
//! them to each other, and reports the result.

use std::ffi::OsStr;
use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use crate::plat::OsStrExt;
#[cfg(unix)]
use std::os::unix::process::ExitStatusExt;
use std::process::{ChildStdin, ChildStdout, Command, ExitStatus, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::config::{Config, Offer, Operand, Role};
use crate::debug;
use crate::link::PEER_GONE;
use crate::msg::{self, fail, io_fail, say, show, Fail, Res};
use crate::net::{own_name, words};
use crate::relay::{self, Place};
use crate::sys;
use crate::v2::memory::{self, Memory};
use crate::v2::route::DIRECT;

/// How long the second agent may take to report its side of a failure.
const GRACE: Duration = Duration::from_secs(3);

/// The standard error of both agents, kept with `-l`.
struct Log {
    file: Arc<Mutex<File>>,
    readers: Vec<JoinHandle<()>>,
}

impl Log {
    fn open(config: &Config) -> Res<Option<Log>> {
        let Some(path) = &config.log_file else { return Ok(None) };
        match OpenOptions::new().create(true).append(true).open(path) {
            Ok(file) => Ok(Some(Log { file: Arc::new(Mutex::new(file)), readers: Vec::new() })),
            Err(error) => {
                say("LogFile", format_args!("{} opening {}", msg::describe(&error), path.display()));
                Err(Fail(5))
            }
        }
    }

    fn follow(&mut self, errors: impl Read + Send + 'static) {
        let file = self.file.clone();
        self.readers.push(thread::spawn(move || {
            let mut errors = BufReader::new(errors);
            let mut line = Vec::new();
            while errors.read_until(b'\n', &mut line).is_ok_and(|read| read > 0) {
                let text = line.trim_ascii_end();
                if !text.is_empty() {
                    let entry = [msg::timestamp().as_bytes(), b" ", text, b"\n"].concat();
                    if file.lock().unwrap().write_all(&entry).is_err() {
                        msg::line(show(text));
                    }
                }
                line.clear();
            }
        }));
    }

    fn finish(self) {
        for reader in self.readers {
            let _ = reader.join();
        }
        let _ = self.file.lock().unwrap().write_all(b"=-=-=-=-=-=-=-=\n");
    }
}

struct Agent {
    name: String,
    pid: u32,
    /// Held open for the whole copy. An agent exits when it closes.
    input: ChildStdin,
    output: Option<BufReader<ChildStdout>>,
    ended: Receiver<io::Result<ExitStatus>>,
}

/// Split a command such as `ssh %I -l %U %H bbcp` and fill in its fields.
fn expand(config: &Config, command: &[u8], operand: &Operand, ipv4: bool) -> Vec<Vec<u8>> {
    let mut argv: Vec<Vec<u8>> = Vec::new();
    // ssh takes IPv6 addresses without brackets.
    let host = operand.host.clone().unwrap_or_else(|| b"localhost".to_vec());
    let host = host.strip_prefix(b"[").and_then(|host| host.strip_suffix(b"]")).unwrap_or(&host).to_vec();
    for word in crate::plat::command_words(command) {
        match word.as_slice() {
            b"%I" => if let Some(identity) = &config.identity {
                argv.extend([b"-i".to_vec(), identity.clone()]);
            },
            b"%U" => argv.push(operand.user.clone().unwrap_or_else(sys::user_name)),
            b"%H" => argv.push(host.clone()),
            b"%4" => if ipv4 {
                argv.push(b"-4".to_vec());
            },
            _ => argv.push(word),
        }
    }
    argv
}

impl Agent {
    fn start(config: &Config, role: Role, operand: &Operand, log: Option<&mut Log>) -> Res<Agent> {
        let (command, extra, name) = if role == Role::Source {
            (&config.source_command, &config.source_args, "SRC")
        } else {
            (&config.sink_command, &config.sink_args, "SNK")
        };
        let mut argv = if operand.host.is_none() {
            match std::env::current_exe() {
                Ok(path) => vec![path.into_os_string().as_bytes().to_vec()],
                Err(error) => return io_fail(&error, "Run", "finding the bbcp executable"),
            }
        } else {
            expand(config, command, operand, config.ipv4)
        };
        argv.push(name.into());
        argv.extend(words(extra).into_iter().map(<[u8]>::to_vec));
        debug!("running {}", show(&argv.join(&b' ')));

        let mut command = Command::new(OsStr::from_bytes(&argv[0]));
        crate::plat::quiet(&mut command);
        command.args(argv[1..].iter().map(|arg| OsStr::from_bytes(arg)));
        command.stdin(Stdio::piped()).stdout(Stdio::piped());
        if log.is_some() {
            command.stderr(Stdio::piped());
        }
        let mut child = match command.spawn() {
            Ok(child) => child,
            Err(error) => return io_fail(&error, "Exec", format_args!("executing {}", show(&argv[0]))),
        };
        if let (Some(log), Some(errors)) = (log, child.stderr.take()) {
            log.follow(errors);
        }
        let (input, output) = (child.stdin.take().expect("piped"), child.stdout.take().expect("piped"));
        let pid = child.id();
        let (sender, ended) = channel();
        thread::spawn(move || {
            let _ = sender.send(child.wait());
        });
        let name = operand.host.as_deref().map_or_else(|| own_name(config.no_dns, config.ipv4), show);
        Ok(Agent { name, pid, input, output: Some(BufReader::new(output)), ended })
    }

    fn send_arguments(
        &mut self, options: &[u8], ipv4: bool, callback: &str, files: &[Operand], offer: Option<&Offer>,
    ) -> Res<()> {
        let mut text = options.to_vec();
        if ipv4 {
            text.extend(b" -4");
        }
        text.extend(format!(" -H {callback}\n").into_bytes());
        for file in files {
            text.extend(&file.path);
            text.push(b'\n');
        }
        text.push(0);
        if let Some(offer) = offer {
            text.extend(offer.encode());
        }
        if self.input.write_all(&text).and_then(|()| self.input.flush()).is_err() {
            return self.died();
        }
        Ok(())
    }

    /// Read what the first agent says about itself.
    fn callback(&mut self) -> Res<Callback> {
        let mut line = Vec::new();
        let output = self.output.as_mut().expect("not taken yet");
        while output.read_until(b'\n', &mut line).is_ok_and(|read| read > 0) {
            // Skip anything a login script prints.
            if let [b"200", b"Port:", port, ref rest @ ..] = words(line.trim_ascii())[..] {
                if let Ok(port) = show(port).parse() {
                    let host = match rest {
                        [b"Host:", host, ..] => Some(show(host)),
                        _ => None,
                    };
                    return Ok(Callback {
                        port, host, protocol_2: rest.ends_with(&[b"Proto:", b"2"]),
                        routes: rest.contains(&&b"Routes:"[..]), early: rest.contains(&&b"Early:"[..]),
                    });
                }
            }
            line.clear();
        }
        self.died()
    }

    fn died<T>(&self) -> Res<T> {
        let code = match self.ended.recv_timeout(GRACE) {
            Ok(Ok(status)) => status.code().filter(|&code| code != 0),
            _ => {
                sys::terminate(self.pid);
                None
            }
        };
        fail(code.unwrap_or(255), "Protocol", format_args!("bbcp unexpectedly terminated on {}", self.name))
    }
}

/// Where the first agent listens, and what it can do.
struct Callback {
    port: u16,
    /// The name it goes by.
    host: Option<String>,
    protocol_2: bool,
    /// It can also connect in the ways of `v2::route`.
    routes: bool,
    /// It takes streams before the control connection.
    early: bool,
}

/// Passes requests of the connecting agent on, if it cannot reach the listener.
struct Helper<'a> {
    /// The input of the listener.
    listener: &'a ChildStdin,
    /// Both hosts, the listener's first.
    places: [Place; 2],
    port: u16,
    /// Where the listener finds the other agent. `-` is where its login came from.
    host: String,
    /// Connections made through ssh so far.
    relays: u32,
    /// Where routes are remembered, and the name of this pair of hosts there.
    memory: &'a Memory,
    key: Option<String>,
}

impl Helper<'_> {
    fn tell(&mut self, text: &str) {
        debug!("telling the listener: {text}");
        // If this fails, the agent is gone and `wait` sees that.
        let _ = self.listener.write_all(format!("{text}\n").as_bytes());
    }

    fn request(&mut self, request: &[&[u8]]) {
        match request {
            [b"Punch:", theirs, ours] => self.tell(&format!("punch {} {} {}", self.host, show(theirs), show(ours))),
            [b"Ssh:", port] => {
                let Ok(port) = show(port).parse() else { return };
                self.tell("ssh");
                let [far, near] = self.places.clone();
                // The control connection and the first stream use the login
                // that is there, so that the copy starts without waiting for
                // another. The other streams get logins of their own.
                relay::join([(far, self.port), (near, port)], self.relays < 2);
                self.relays += 1;
            }
            [b"Route:", route] => {
                if let (Some(key), Ok(route)) = (&self.key, show(route).parse()) {
                    self.memory.remember(key, route);
                }
            }
            _ => {}
        }
    }
}

struct Totals {
    files: u64,
    bytes: i64,
}

struct Reports {
    file: Option<File>,
    path: String,
    kind: &'static str,
}

impl Reports {
    fn open(config: &Config) -> Res<Reports> {
        let kind = config.checks.as_ref().map_or("", |checks| checks.kind.name());
        let Some(path) = config.checks.as_ref().and_then(|checks| checks.report_path.as_ref()) else {
            return Ok(Reports { file: None, path: String::new(), kind });
        };
        match OpenOptions::new().create(true).append(true).open(path) {
            Ok(file) => Ok(Reports { file: Some(file), path: path.display().to_string(), kind }),
            Err(error) => {
                say("Config", format_args!("{} opening checksum file {}", msg::describe(&error), path.display()));
                Err(Fail(2))
            }
        }
    }

    fn add(&mut self, sum: &[u8], host: &str, file: &[u8]) {
        let line = [b"Checksum: ", self.kind.as_bytes(), b" ", sum, b" ", host.as_bytes(), b":", file, b"\n"].concat();
        let result = match &mut self.file {
            Some(output) => output.write_all(&line),
            None => io::stderr().write_all(&line),
        };
        if let Err(error) = result {
            say("Protocol", format_args!("{} writing checksum to {}", msg::describe(&error), self.path));
        }
    }
}

/// Read what an agent prints. The sink reports checksums, then the totals. The
/// agent that connects can have requests.
fn read_totals(mut output: impl BufRead, host: &str, reports: &mut Reports, mut helper: Option<Helper>) -> Totals {
    let mut totals = Totals { files: 0, bytes: 0 };
    let mut line = Vec::new();
    while output.read_until(b'\n', &mut line).is_ok_and(|read| read > 0) {
        let text = line.strip_suffix(b"\n").unwrap_or(&line);
        if let Some(rest) = text.strip_prefix(b"200 cks: ") {
            if let Some(space) = rest.iter().position(|&c| c == b' ') {
                reports.add(&rest[..space], host, &rest[space + 1..]);
            }
        } else if let [b"200", b"End:", files, bytes] = words(text)[..] {
            totals.files = show(files).parse().unwrap_or(0);
            totals.bytes = show(bytes).parse().unwrap_or(0);
        } else if let (Some(helper), [b"300", request @ ..]) = (&mut helper, &words(text)[..]) {
            helper.request(request);
        }
        line.clear();
    }
    totals
}

fn exit_code(agent: &Agent, status: io::Result<ExitStatus>, stopped: bool) -> i32 {
    match status {
        Ok(status) => status.code().unwrap_or_else(|| {
            #[cfg(unix)]
            let signal = status.signal();
            #[cfg(windows)]
            let signal: Option<i32> = None;
            if let Some(signal) = signal.filter(|_| !stopped) {
                say("Waitpid", format_args!("Copy process {} was killed via signal {signal}", agent.pid));
            }
            255
        }),
        Err(_) => 255,
    }
}

/// Wait for both agents. After one fails, give the other a moment to finish.
fn wait(agents: [&Agent; 2]) -> Res<()> {
    let mut codes = [None, None];
    let mut deadline = None;
    let mut stopped = false;
    while codes.contains(&None) {
        for (agent, code) in agents.iter().zip(&mut codes) {
            if code.is_some() {
                continue;
            }
            match agent.ended.recv_timeout(Duration::from_millis(20)) {
                Ok(status) => *code = Some(exit_code(agent, status, stopped)),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => *code = Some(255),
            }
        }
        if codes.iter().flatten().any(|&code| code != 0) && !stopped {
            let deadline = *deadline.get_or_insert_with(|| Instant::now() + GRACE);
            if Instant::now() >= deadline {
                stopped = true;
                for (agent, code) in agents.iter().zip(&codes) {
                    if code.is_none() {
                        sys::terminate(agent.pid);
                    }
                }
            }
        }
    }
    // An agent that only lost its peer does not know the reason.
    let failures: Vec<i32> = codes.into_iter().flatten().filter(|&code| code != 0).collect();
    match failures.iter().find(|&&code| code != PEER_GONE && !(stopped && code == 255)).or(failures.first()) {
        None => Ok(()),
        Some(&PEER_GONE) => fail(PEER_GONE, "Protocol", "The connection between the source and target was lost."),
        Some(&code) => Err(Fail(code)),
    }
}

/// Copy files that are all on one host.
fn copy(
    config: &Config, sources: &[Operand], options: &[u8], log: &mut Option<Log>, reports: &mut Reports, memory: &Memory,
) -> Res<Totals> {
    let target = std::slice::from_ref(config.target.as_ref().expect("checked on the command line"));
    let source_end = (Role::Source, sources, config.source_ipv4);
    let sink_end = (Role::Sink, target, config.sink_ipv4);
    // The first agent listens and the second connects to it.
    let (first, second) = if config.reverse { (source_end, sink_end) } else { (sink_end, source_end) };
    let key = memory::key(first.1[0].host.as_deref(), second.1[0].host.as_deref());
    let preferred = key.as_deref().map_or(0, |key| memory.recall(key));

    let mut listener = Agent::start(config, first.0, &first.1[0], log.as_mut())?;
    let mut offer = match config.only_protocol_1() {
        Some(_) => None,
        // Every pair of agents gets its own key.
        None => Some(Offer {
            key: sys::random_bytes()?, peer_ready: false, required: config.protocol == Some(2),
            most_streams: config.most_streams, routes: config.routes, preferred, early: false,
        }),
    };
    listener.send_arguments(options, first.2, "none:0", first.1, offer.as_ref())?;
    let Callback { port, host: advertised, protocol_2: ready, routes, early } = listener.callback()?;
    if let Some(offer) = &mut offer {
        offer.peer_ready = ready;
        offer.early = early;
        if !routes {
            offer.routes = DIRECT;
        }
        if offer.required && !ready {
            sys::terminate(listener.pid);
            return fail(1, "Protocol", format_args!("{} has an older bbcp without protocol 2.", listener.name));
        }
    }
    // Prefer the name used for ssh. The host's own name may be private to a
    // container or network that the other agent cannot reach.
    let host = match (&first.1[0].host, &second.1[0].host) {
        (Some(host), _) => show(host),
        (None, None) => "localhost".into(),
        (None, Some(_)) => advertised.unwrap_or_else(|| own_name(true, config.ipv4)),
    };
    let started = Agent::start(config, second.0, &second.1[0], log.as_mut()).and_then(|mut agent| {
        agent.send_arguments(options, second.2, &format!("{host}:{port}"), second.1, offer.as_ref())?;
        Ok(agent)
    });
    let mut connector = match started {
        Ok(agent) => agent,
        Err(failure) => {
            sys::terminate(listener.pid);
            return Err(failure);
        }
    };
    let place = |role, operand: &Operand, ipv4| Place {
        command: operand.host.is_some().then(|| {
            let command = if role == Role::Source { &config.source_command } else { &config.sink_command };
            expand(config, command, operand, ipv4)
        }),
    };
    let places = [place(first.0, &first.1[0], first.2), place(second.0, &second.1[0], second.2)];
    let other = second.1[0].host.as_ref().map_or_else(|| "-".into(), |host| show(host));
    let mut outputs = [&mut listener, &mut connector].map(|agent| agent.output.take().expect("read once"));
    let sink_first = !config.reverse;
    let sink_name = if sink_first { listener.name.clone() } else { connector.name.clone() };
    thread::scope(|scope| {
        let [one, two] = &mut outputs;
        let (from_sink, from_source) = if sink_first { (one, two) } else { (two, one) };
        let helper = Helper { listener: &listener.input, places, port, host: other, relays: 0, memory, key };
        let (for_sink, for_source) = if sink_first { (None, Some(helper)) } else { (Some(helper), None) };
        let totals = scope.spawn(|| read_totals(from_sink, &sink_name, reports, for_sink));
        scope.spawn(|| {
            let mut unused = Reports { file: None, path: String::new(), kind: "" };
            read_totals(from_source, "", &mut unused, for_source)
        });
        let result = wait([&listener, &connector]);
        let totals = totals.join().unwrap();
        result.map(|()| totals)
    })
}

pub fn run(config: &Config) -> Res<()> {
    let clock = Instant::now();
    let options = config.agent_options()?;
    let mut reports = Reports::open(config)?;
    let mut log = Log::open(config)?;
    // Before any thread starts.
    let memory = Memory::open();
    let mut totals = Totals { files: 0, bytes: 0 };
    let mut result = Ok(());
    for group in config.sources.chunk_by(|a, b| (&a.user, &a.host) == (&b.user, &b.host)) {
        match copy(config, group, &options, &mut log, &mut reports, &memory) {
            Ok(added) => {
                totals.files += added.files;
                totals.bytes = totals.bytes.saturating_add(added.bytes);
            }
            Err(failure) => {
                result = Err(failure);
                break;
            }
        }
    }
    if config.verbose && result.is_ok() && totals.files > 0 && totals.bytes > 0 {
        msg::line(format_args!(
            "{} file{} copied at effectively {}", totals.files, if totals.files == 1 { "" } else { "s" },
            msg::rate(totals.bytes as f64, clock.elapsed().as_secs_f64())
        ));
    }
    relay::stop_all();
    if let Some(log) = log {
        log.finish();
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn commands_are_expanded() {
        let mut config = Config::new(Role::Control);
        let words = |config: &Config, spec: &str, ipv4| {
            let argv = expand(config, &config.source_command, &Operand::parse(spec.as_bytes()), ipv4);
            show(&argv.join(&b' '))
        };
        assert_eq!(words(&config, "me@host:/x", false), "ssh -x -a -l me host bbcp");
        config.identity = Some(b"/my key".to_vec());
        assert_eq!(words(&config, "me@[::1]:/x", true), "ssh -x -a -4 -i /my key -l me ::1 bbcp");
    }

    #[test]
    fn totals_are_read_after_noise() {
        let mut reports = Reports { file: None, path: String::new(), kind: "md5" };
        let totals = read_totals(b"hello\n200 End: 3 4096\n".as_slice(), "host", &mut reports, None);
        assert_eq!((totals.files, totals.bytes), (3, 4096));
    }
}
