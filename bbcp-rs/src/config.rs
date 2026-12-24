//! Options: parsing, validation, and the line that passes them to the agents.

use std::ffi::OsStr;
use std::io::{BufRead, Read};
use crate::plat::OsStrExt;
use std::path::{Path, PathBuf};

use crate::checksum::{unhex, Kind};
use crate::getopt::Getopt;
use crate::msg::{self, fail, io_fail, show, Fail, Res};
use crate::sys;
use crate::v2::route::{self, ANY, DIRECT};
use crate::wire::{hide_spaces, restore_spaces, VERSION};

pub const MAX_STREAMS: i64 = 64;
const MAX_SIZE: i64 = 1 << 30;
/// bbcp 17.12 peers cut the option line at this length.
const LONGEST_OPTION_LINE: usize = 1900;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    /// The command the user runs. It starts the other two and waits.
    Control,
    Source,
    Sink,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Symlinks {
    Ignore,
    Follow,
    Keep,
}

/// What to compute and check, from `-e` and `-E`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Checks {
    pub kind: Kind,
    /// Check every block separately, in the threads that own the streams.
    pub link: bool,
    /// Compute the checksum of the whole file at the source.
    pub source: bool,
    /// Compute the checksum of the whole file at the sink.
    pub sink: bool,
    /// Send the running whole-file checksum with every block.
    pub running: bool,
    /// Report the checksum.
    pub print: bool,
    pub expect: Option<Vec<u8>>,
    pub report_path: Option<PathBuf>,
}

impl Checks {
    fn parse(dash_e: bool, spec: Option<&[u8]>, order: bool) -> Res<Option<Checks>> {
        let mut checks = Checks {
            kind: Kind::Md5, link: true, source: false, sink: false, running: false,
            print: false, expect: None, report_path: None,
        };
        let Some(spec) = spec else { return Ok(dash_e.then_some(checks)) };
        let (at_source, spec) = match spec.strip_prefix(b"%") {
            Some(rest) => (true, rest),
            None => (false, spec),
        };
        if spec.is_empty() {
            return fail(1, "Config", "Checksum type not specified.");
        }
        let (name, argument) = match spec.iter().position(|&c| c == b'=') {
            Some(at) => (&spec[..at], Some(&spec[at + 1..])),
            None => (spec, None),
        };
        let Some(kind) = Kind::parse(name) else {
            return fail(1, "Config", format_args!("Invalid checksum type - {}", show(name)));
        };
        checks.kind = kind;
        let Some(argument) = argument else { return Ok(Some(checks)) };
        if argument.first().is_some_and(u8::is_ascii_hexdigit) {
            checks.expect = unhex(argument).filter(|value| value.len() == kind.size());
            if checks.expect.is_none() {
                return fail(1, "Config", format_args!(
                    "Invalid {} checksum value - {}", kind.name(), show(argument)
                ));
            }
        } else {
            checks.print = true;
            checks.report_path = (!argument.is_empty()).then(|| PathBuf::from(OsStr::from_bytes(argument)));
        }
        if !dash_e {
            checks.link = false;
            checks.source = at_source;
            checks.sink = !at_source;
        } else if order || !at_source {
            checks.link = false;
            checks.source = true;
            checks.sink = true;
            checks.running = true;
        } else {
            checks.source = true;
        }
        Ok(Some(checks))
    }

    /// The source sends its checksum at end of file for the sink to report.
    pub fn send(&self) -> bool {
        self.print && !self.sink
    }
}

/// Copying a file that is still being written, from `-R`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Realtime {
    pub check_seconds: u64,
    pub idle_limit: u64,
    pub lock_file: Option<PathBuf>,
    pub block_by_streams: bool,
    pub hide: bool,
    pub temporary: bool,
    pub verify: bool,
}

impl Realtime {
    fn parse(spec: &[u8]) -> Res<Realtime> {
        let mut realtime = Realtime {
            check_seconds: 3, idle_limit: 0, lock_file: None,
            block_by_streams: false, hide: false, temporary: false, verify: false,
        };
        for item in spec.split(|&c| c == b',').filter(|item| !item.is_empty()) {
            let seconds = || {
                item.get(1..).and_then(|rest| rest.strip_prefix(b"="))
                    .and_then(|value| integer(value, 10)).filter(|&value| value > 0).map(|value| value as u64)
            };
            let valid = match item[0] {
                b'c' => seconds().map(|value| realtime.check_seconds = value).is_some(),
                b'i' => seconds().map(|value| realtime.idle_limit = value).is_some(),
                b'b' => { realtime.block_by_streams = true; true }
                b'h' => { realtime.hide = true; true }
                b't' => { realtime.temporary = true; true }
                b'v' => { realtime.verify = true; true }
                b'/' | b'.' => { realtime.lock_file = Some(OsStr::from_bytes(item).into()); true }
                _ => false,
            };
            if !valid {
                return fail(1, "Config", format_args!("Invalid -R argument - {}", show(item)));
            }
        }
        Ok(realtime)
    }
}

/// A `[user@][host:]path` operand.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Operand {
    pub user: Option<Vec<u8>>,
    pub host: Option<Vec<u8>>,
    pub path: Vec<u8>,
}

impl Operand {
    pub fn parse(spec: &[u8]) -> Operand {
        // C:/ is a folder on Windows, not a host called C.
        if crate::plat::has_drive(spec) {
            return Operand { user: None, host: None, path: spec.to_vec() };
        }
        let (mut user, mut host, mut start, mut at) = (None, None, 0, 0);
        while at < spec.len() {
            match spec[at] {
                b'@' if user.is_none() => {
                    user = Some(spec[start..at].to_vec());
                    start = at + 1;
                }
                b'[' => {
                    if at == start {
                        if let Some(end) = spec[at..].iter().position(|&c| c == b']').map(|end| at + end) {
                            if spec.get(end + 1) == Some(&b':') {
                                host = Some(spec[start..=end].to_vec());
                                start = end + 2;
                            }
                        }
                    }
                    break;
                }
                b':' => {
                    host = Some(spec[start..at].to_vec());
                    start = at + 1;
                    break;
                }
                b'/' => break,
                _ => {}
            }
            at += 1;
        }
        let path = spec[start..].to_vec();
        Operand { user, host: host.filter(|host| !host.is_empty()), path }
    }

    pub fn is_relative(&self) -> bool {
        self.path.first() != Some(&b'/') && !crate::plat::has_drive(&self.path)
    }

    /// The part of the path that names the object in the target directory. A
    /// relative path keeps its directories.
    pub fn name(&self) -> &[u8] {
        if self.is_relative() {
            return &self.path;
        }
        let slash = self.path.iter().rposition(|&c| c == b'/').unwrap_or(0);
        &self.path[slash + 1..]
    }
}

/// Sent to each agent over ssh, so nobody on the network sees it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Offer {
    pub key: [u8; 32],
    /// The listening agent is known to speak protocol 2.
    pub peer_ready: bool,
    /// Fail rather than fall back to protocol 1.
    pub required: bool,
    pub most_streams: usize,
    /// The ways to connect that may be used. See `v2::route`.
    pub routes: u8,
    /// The route that worked last time between these hosts, or 0.
    pub preferred: u8,
    /// The listener takes streams that arrive before the control connection.
    pub early: bool,
}

/// Starts the token when an offer follows the arguments. To bbcp 17.12 it is
/// part of an ordinary token, and the offer is after the end of its input.
const OFFER_TOKEN: &str = "v2-";

impl Offer {
    pub fn encode(&self) -> Vec<u8> {
        format!(
            "v2 {} {} {} {} {} {} {}\n", crate::checksum::hex(&self.key), u8::from(self.peer_ready),
            u8::from(self.required), self.most_streams, self.routes, self.preferred, u8::from(self.early)
        ).into_bytes()
    }

    fn decode(line: &[u8]) -> Option<Offer> {
        let mut fields = line.trim_ascii().split(|&c| c == b' ');
        if fields.next()? != b"v2" {
            return None;
        }
        // Later versions can add fields.
        Some(Offer {
            key: unhex(fields.next()?)?.try_into().ok()?,
            peer_ready: fields.next()? == b"1",
            required: fields.next()? == b"1",
            most_streams: integer(fields.next()?, 10).filter(|count| (1..=MAX_STREAMS).contains(count))? as usize,
            // A control process without this cannot help with other routes.
            routes: fields.next().and_then(|routes| integer(routes, 10)).map_or(DIRECT, |routes| routes as u8 & ANY),
            preferred: fields.next().and_then(|route| integer(route, 10)).map_or(0, |route| route as u8 & ANY),
            early: fields.next() == Some(b"1"),
        })
    }
}

#[derive(Debug, Clone)]
pub struct Config {
    pub role: Role,
    pub append: bool,
    pub checkpoint_dir: Option<PathBuf>,
    pub make_target: bool,
    pub extra_buffers: i64,
    pub blocking: i64,
    pub buffer_size: i64,
    /// zlib level, or 0 for no compression.
    pub compression: i64,
    /// Base for relative source paths. Always ends with a slash.
    pub base: Option<Vec<u8>>,
    base_user: Option<Vec<u8>>,
    base_host: Option<Vec<u8>>,
    pub trace: bool,
    dash_e: bool,
    checks_spec: Option<Vec<u8>>,
    pub checks: Option<Checks>,
    pub force: bool,
    pub skip_space_check: bool,
    pub callback: Option<(String, u16)>,
    pub identity: Option<Vec<u8>>,
    list_file: Option<PathBuf>,
    pub keep: bool,
    pub truncate_only: bool,
    pub log_file: Option<PathBuf>,
    pub mode: u32,
    /// Mode for directories once their contents are in place.
    pub dir_mode: u32,
    /// Mode for directories while files are added to them.
    pub dir_create_mode: u32,
    pub target_is_dir: bool,
    pub no_dns: bool,
    pub pipe_in: bool,
    pub pipe_out: bool,
    pub order: bool,
    pub omit_existing: bool,
    pub omit_empty_dirs: bool,
    pub preserve: bool,
    pub preserve_times_only: bool,
    pub progress: u64,
    pub qos: u32,
    pub recurse: bool,
    realtime_spec: Option<Vec<u8>>,
    pub realtime: Option<Realtime>,
    pub streams: usize,
    pub source_command: Vec<u8>,
    pub sink_command: Vec<u8>,
    pub source_args: Vec<u8>,
    pub sink_args: Vec<u8>,
    pub time_limit: u64,
    pub verbose: bool,
    pub very_verbose: bool,
    pub direct_source: bool,
    pub direct_sink: bool,
    pub window: i64,
    pub max_window: i64,
    pub fixed_window: bool,
    pub rate_limit: i64,
    pub token: String,
    /// Protocol 1 or 2 if chosen with -X. Otherwise the best both ends have.
    pub protocol: Option<u8>,
    /// The ways to connect that the user allows.
    pub routes: u8,
    /// What an agent needs for protocol 2, if the control process offers it.
    pub offer: Option<Offer>,
    /// Upper limit for protocol 2, which finds the best number by itself.
    pub most_streams: usize,
    pub fsync: bool,
    pub fsync_dir: bool,
    pub reverse: bool,
    pub ports: Option<(u16, u16)>,
    pub ipv4: bool,
    pub source_ipv4: bool,
    pub sink_ipv4: bool,
    pub symlinks: Symlinks,
    pub readable_only: bool,
    pub sources: Vec<Operand>,
    pub target: Option<Operand>,
    mode_given: bool,
    config_depth: u32,
}

fn integer(text: &[u8], radix: u32) -> Option<i64> {
    i64::from_str_radix(std::str::from_utf8(text).ok()?, radix).ok()
}

fn bounded(what: &str, text: &[u8], radix: u32, least: i64, most: i64) -> Res<i64> {
    match integer(text, radix).filter(|value| (least..=most).contains(value)) {
        Some(value) => Ok(value),
        None => fail(1, "Config", format_args!("Invalid {what} - {}", show(text))),
    }
}

/// Parse a number with an optional one-letter multiplier.
fn scaled(what: &str, text: &[u8], units: &[(u8, i64)], least: i64, most: i64) -> Res<i64> {
    let unit = text.split_last().and_then(|(last, digits)| {
        units.iter().find(|(letter, _)| letter.eq_ignore_ascii_case(last)).map(|&(_, scale)| (digits, scale))
    });
    let (digits, scale) = unit.unwrap_or((text, 1));
    match integer(digits, 10).and_then(|value| value.checked_mul(scale)).filter(|v| (least..=most).contains(v)) {
        Some(value) => Ok(value),
        None => fail(1, "Config", format_args!("Invalid {what} - {}", show(text))),
    }
}

const SIZES: &[(u8, i64)] = &[(b'k', 1 << 10), (b'm', 1 << 20), (b'g', 1 << 30)];
const TIMES: &[(u8, i64)] = &[(b's', 1), (b'm', 60), (b'h', 3600)];

fn path(bytes: &[u8]) -> PathBuf {
    PathBuf::from(OsStr::from_bytes(bytes))
}

fn usage(code: i32) -> Fail {
    print!("{}", include_str!("usage.txt"));
    Fail(code)
}

impl Config {
    pub fn new(role: Role) -> Config {
        let umask = sys::umask();
        let mode = 0o644 & !umask;
        let ssh = b"ssh -x -a %4 %I -l %U %H bbcp".to_vec();
        Config {
            role, append: false, checkpoint_dir: None, make_target: false, extra_buffers: 0,
            blocking: 1, buffer_size: 0, compression: 0, base: None, base_user: None,
            base_host: None, trace: false, dash_e: false, checks_spec: None, checks: None,
            force: false, skip_space_check: false, callback: None, identity: None,
            list_file: None, keep: false, truncate_only: false, log_file: None, mode,
            dir_mode: 0, dir_create_mode: (mode | 0o111) & !umask, target_is_dir: false,
            no_dns: false, pipe_in: false, pipe_out: false, order: false,
            omit_existing: false, omit_empty_dirs: false, preserve: false,
            preserve_times_only: false, progress: 0, qos: 0, recurse: false,
            realtime_spec: None, realtime: None, streams: 4, source_command: ssh.clone(),
            sink_command: ssh, source_args: Vec::new(), sink_args: Vec::new(), time_limit: 0,
            verbose: false, very_verbose: false, direct_source: false, direct_sink: false,
            window: 131072, max_window: 0, fixed_window: false, rate_limit: 0,
            token: String::new(), protocol: None, routes: ANY, offer: None, most_streams: MAX_STREAMS as usize, fsync: false, fsync_dir: false, reverse: false, ports: None,
            ipv4: false, source_ipv4: false, sink_ipv4: false, symlinks: Symlinks::Ignore,
            readable_only: false, sources: Vec::new(), target: None, mode_given: false,
            config_depth: 0,
        }
    }

    /// Build the configuration for the command the user typed.
    pub fn from_command_line(args: &[Vec<u8>]) -> Res<Config> {
        let mut config = Config::new(Role::Control);
        match std::env::var_os("bbcp_CONFIGFN") {
            Some(file) => config.read_file(Path::new(&file))?,
            None => {
                let file = sys::home_dir().join(".bbcp.cf");
                if file.exists() {
                    config.read_file(&file)?;
                }
            }
        }
        if args.is_empty() {
            msg::say("Config", "Copy arguments not specified.");
            return Err(usage(1));
        }
        let mut options = Getopt::new(args, false);
        loop {
            match options.option() {
                Ok(Some((letter, value))) => config.apply(letter, value)?,
                Ok(None) => break,
                Err(text) => {
                    msg::line(format_args!("bbcp: {text}"));
                    return Err(usage(255));
                }
            }
        }
        config.resolve()?;
        config.take_operands(options.rest())?;
        let token = crate::checksum::hex(&sys::random_bytes::<16>()?);
        config.token = match config.only_protocol_1() {
            None => format!("{OFFER_TOKEN}{token}"),
            Some(reason) if config.protocol == Some(2) => {
                return fail(1, "Config", format_args!("-X 2 cannot be used with {reason}."));
            }
            Some(_) => token,
        };
        Ok(config)
    }

    /// Build an agent's configuration from the lines the control process sent.
    pub fn for_agent(role: Role, input: &mut impl BufRead) -> Res<Config> {
        let mut text = Vec::new();
        // The list ends with a null byte, and the stream stays open.
        if let Err(error) = input.read_until(0, &mut text) {
            return io_fail(&error, "Config", "reading arguments");
        }
        let mut lines = text.split(|&c| c == b'\n' || c == 0);
        let words: Vec<Vec<u8>> = lines.next().unwrap_or_default()
            .split(|&c| c == b' ').filter(|word| !word.is_empty()).map(<[u8]>::to_vec).collect();
        let mut config = Config::new(role);
        let mut options = Getopt::new(&words, true);
        loop {
            match options.option() {
                Ok(Some((letter, value))) => config.apply(letter, value)?,
                Ok(None) => break,
                Err(text) => return fail(1, "Config", text),
            }
        }
        if config.token.starts_with(OFFER_TOKEN) {
            let mut line = Vec::new();
            let offer = input.read_until(b'\n', &mut line).ok().and_then(|_| Offer::decode(&line));
            if offer.is_none() {
                return fail(1, "Config", "Invalid protocol offer.");
            }
            config.offer = offer;
        }
        config.resolve()?;
        config.sources = lines.take_while(|line| !line.is_empty()).map(Operand::parse).collect();
        if role == Role::Sink {
            if config.sources.len() > 1 {
                return fail(3, "Config", "Ambiguous sink data target.");
            }
            config.target = config.sources.pop();
            if config.target.is_none() {
                return fail(3, "Config", "Target file not specified.");
            }
        } else if config.sources.is_empty() {
            return fail(3, "Config", "Source file not specified.");
        }
        Ok(config)
    }

    /// Apply a configuration file. Each line holds one option and its value.
    fn read_file(&mut self, file: &Path) -> Res<()> {
        if self.config_depth == 3 {
            return fail(1, "Config", "Too many embedded configuration files.");
        }
        let mut text = Vec::new();
        if let Err(error) = std::fs::File::open(file).and_then(|mut input| input.read_to_end(&mut text)) {
            return io_fail(&error, "Config", format_args!("opening config file {}", file.display()));
        }
        self.config_depth += 1;
        for line in text.split(|&c| c == b'\n').map(<[u8]>::trim_ascii) {
            if line.is_empty() || line[0] == b'#' {
                continue;
            }
            let mut words = vec![line.to_vec()];
            if let Some(space) = line.iter().position(|&c| c == b' ' || c == b'\t') {
                words = vec![line[..space].to_vec(), line[space..].trim_ascii().to_vec()];
            }
            let mut options = Getopt::new(&words, true);
            loop {
                let applied = match options.option() {
                    Ok(Some((letter, value))) => self.apply(letter, value),
                    Ok(None) if options.rest().is_empty() => break,
                    Ok(None) => fail(1, "Config", format_args!("Invalid line - {}", show(line))),
                    Err(text) => fail(1, "Config", text),
                };
                if let Err(error) = applied {
                    if error.0 != 0 {
                        msg::say("Config", format_args!("Error occurred processing config file {}", file.display()));
                    }
                    return Err(error);
                }
            }
        }
        self.config_depth -= 1;
        Ok(())
    }

    fn apply(&mut self, letter: u8, value: Option<&[u8]>) -> Res<()> {
        let agent = self.role != Role::Control;
        let text = value.unwrap_or_default();
        match letter {
            b'a' => {
                self.append = true;
                self.order = true;
                self.checkpoint_dir = value.map(|dir| path(&if agent { restore_spaces(dir) } else { dir.to_vec() }));
            }
            b'A' => self.make_target = true,
            b'B' => self.buffer_size = scaled("block size", text, SIZES, 1024, MAX_SIZE)?,
            b'b' if text[0] == b'+' => self.extra_buffers = bounded("additional buff", text, 10, 1, 4096)?,
            b'b' => self.blocking = bounded("blocking factor", text, 10, 1, 1024)?,
            b'c' => self.compression = value.map_or(Ok(1), |level| bounded("compression level", level, 10, 0, 9))?,
            b'C' => self.read_file(&path(text))?,
            b'd' if agent => self.base = Some(restore_spaces(text)),
            b'd' => {
                let mut base = Operand::parse(text);
                if base.path.last() != Some(&b'/') {
                    base.path.push(b'/');
                }
                self.base = Some(base.path);
                self.base_user = base.user.filter(|user| !user.is_empty());
                self.base_host = base.host;
            }
            b'D' => self.trace = true,
            b'e' => self.dash_e = true,
            b'E' => self.checks_spec = Some(text.to_vec()),
            b'f' => self.force = true,
            b'F' => self.skip_space_check = true,
            b'g' | b'-' => {}
            b'h' => {
                print!("{}{}\nVersion: {VERSION}\n", include_str!("usage.txt"), include_str!("help.txt"));
                return Err(Fail(0));
            }
            b'H' => self.callback = Some(parse_callback(text)?),
            b'i' => self.identity = Some(text.to_vec()),
            b'I' => self.list_file = Some(path(text)),
            b'k' => {
                self.keep = true;
                self.order = true;
            }
            b'K' => self.truncate_only = true,
            b'l' => self.log_file = Some(path(text)),
            b'L' => {
                if self.role == Role::Control {
                    msg::say("Config", "NetLogger output is not supported; -L ignored.");
                }
            }
            b'm' => {
                let (dir, file) = match text.iter().position(|&c| c == b'/') {
                    Some(slash) => (Some(&text[..slash]), &text[slash + 1..]),
                    None => (None, text),
                };
                if let Some(dir) = dir {
                    self.dir_mode = bounded("dirmode", dir, 8, 1, 0o7777)? as u32;
                }
                if dir.is_none() || !file.is_empty() {
                    self.mode = bounded("mode", file, 8, 1, 0o7777)? as u32;
                }
                self.mode_given = true;
            }
            b'M' => self.target_is_dir = true,
            b'n' => self.no_dns = true,
            b'N' => {
                for option in text {
                    match option {
                        b'i' => self.pipe_in = true,
                        b'o' => self.pipe_out = true,
                        _ => return fail(1, "Config", format_args!("Invalid named pipe options - {}", show(text))),
                    }
                }
            }
            b'o' => self.order = true,
            b'O' => self.omit_existing = true,
            b'p' => self.preserve = true,
            b'P' => self.progress = bounded("seconds", text, 10, 1, i32::MAX.into())? as u64,
            b'q' => self.qos = bounded("qos", text, 10, 0, 255)? as u32,
            b'r' => self.recurse = true,
            b'R' => self.realtime_spec = Some(if agent { restore_spaces(text) } else { text.to_vec() }),
            b's' => {
                self.streams = bounded("streams", text, 10, 1, MAX_STREAMS)? as usize;
                self.most_streams = self.streams;
            }
            b'=' => match route::parse(text) {
                Some(routes) => self.routes = routes,
                None => return fail(1, "Config", format_args!("Invalid path - {}", show(text))),
            },
            b'X' => self.protocol = Some(bounded("protocol", text, 10, 1, 2)? as u8),
            b'S' | b'T' => {
                let (command, args) = if letter == b'S' {
                    (&mut self.source_command, &mut self.source_args)
                } else {
                    (&mut self.sink_command, &mut self.sink_args)
                };
                match text.strip_prefix(b"+") {
                    Some(extra) => *args = extra.to_vec(),
                    None => *command = text.to_vec(),
                }
            }
            b't' => self.time_limit = scaled("time limit", text, TIMES, 1, MAX_SIZE)? as u64,
            b'v' => self.verbose = true,
            b'V' => {
                self.verbose = true;
                self.very_verbose = true;
            }
            b'u' => {
                for option in text {
                    match option {
                        b's' => self.direct_source = true,
                        b't' => self.direct_sink = true,
                        _ => return fail(1, "Config", format_args!("Invalid unbuffered options - {}", show(text))),
                    }
                }
            }
            b'U' => {
                self.window = scaled("forced window size", text, SIZES, 8192, MAX_SIZE)?;
                self.max_window = self.window;
            }
            b'w' | b'W' => {
                let size = match text.strip_prefix(b"=") {
                    Some(size) => {
                        self.fixed_window = true;
                        size
                    }
                    None => text,
                };
                self.window = scaled("window size", size, SIZES, 8192, MAX_SIZE)?;
            }
            b'x' => self.rate_limit = scaled("transfer rate", text, SIZES, 1024, MAX_SIZE)?,
            b'y' => {
                self.fsync = true;
                self.fsync_dir = match text {
                    b"d" => false,
                    b"dd" => true,
                    _ => return fail(1, "Config", format_args!("Invalid sync option - {}", show(text))),
                };
            }
            b'Y' => self.token = show(text),
            b'z' => self.reverse = true,
            b'Z' => {
                let (first, last) = match text.iter().position(|&c| c == b':') {
                    Some(colon) => (&text[..colon], &text[colon + 1..]),
                    None => (text, text),
                };
                let first = bounded("port number", first, 10, 1, 65535)? as u16;
                let last = bounded("port number", last, 10, 1, 65535)? as u16;
                if first > last {
                    return fail(1, "Config", format_args!("Invalid port range - {}", show(text)));
                }
                self.ports = Some((first, last));
            }
            b'4' if agent || text.is_empty() => {
                self.ipv4 = true;
                self.source_ipv4 = true;
                self.sink_ipv4 = true;
            }
            b'4' => {
                for option in text {
                    match option {
                        b't' => self.sink_ipv4 = true,
                        b's' => self.source_ipv4 = true,
                        b'c' => self.ipv4 = true,
                        _ => return fail(1, "Config", format_args!("Invalid ipv4 options - {}", show(text))),
                    }
                }
            }
            b'~' => {
                self.preserve = true;
                self.preserve_times_only = true;
            }
            b'@' => {
                self.symlinks = match text {
                    b"follow" => Symlinks::Follow,
                    b"keep" | b"copy" => Symlinks::Keep,
                    b"ignore" => Symlinks::Ignore,
                    _ => return fail(1, "Config", format_args!("Invalid symlink option - {}", show(text))),
                };
            }
            b'$' => {
                println!("{}", include_str!("license.txt").trim_end());
                return Err(Fail(0));
            }
            b'#' => {
                println!("{VERSION}");
                return Err(Fail(0));
            }
            b'+' => self.readable_only = true,
            b'^' => self.omit_empty_dirs = true,
            // bbcp 17.12 accepts these two and does nothing with them.
            b'<' | b'>' => {}
            _ => return fail(1, "Config", format_args!("Unsupported option '-{}'", letter as char)),
        }
        Ok(())
    }

    /// Work out the settings that depend on more than one option.
    fn resolve(&mut self) -> Res<()> {
        msg::set_trace(self.trace);
        self.checks = Checks::parse(self.dash_e, self.checks_spec.as_deref(), self.order)?;
        if let Some(spec) = &self.realtime_spec {
            self.realtime = Some(Realtime::parse(spec)?);
        }
        let (expects, prints, sink_sum) = self.checks.as_ref()
            .map_or((false, false, false), |checks| (checks.expect.is_some(), checks.print, checks.sink));
        if sink_sum || self.compression > 0 {
            self.order = true;
        }
        let pipes = self.pipe_in || self.pipe_out;
        let conflicts = [
            (self.append && (expects || prints), "-a and -E ...= are mutually exclusive."),
            (pipes && self.append, "-N xx and -a are mutually exclusive."),
            (pipes && self.make_target, "-N xx and -A are mutually exclusive."),
            (pipes && self.base.is_some(), "-N xx and -d are mutually exclusive."),
            (self.pipe_out && self.force, "-N o  and -f are mutually exclusive."),
            (pipes && self.truncate_only, "-N xx and -K are mutually exclusive."),
            (self.pipe_out && self.mode_given, "-N o  and -m are mutually exclusive."),
            (self.pipe_out && self.preserve, "-N o  and -p are mutually exclusive."),
            (pipes && self.recurse, "-N xx and -r are mutually exclusive."),
            (pipes && self.realtime.is_some(), "-N xx and -R are mutually exclusive."),
            (pipes && (self.direct_source || self.direct_sink), "-N xx and -u are mutually exclusive."),
            (self.recurse && expects, "'-E ...=' and -r are mutually exclusive."),
            (self.keep && self.truncate_only && !self.pipe_out, "-k and -K are mutually exclusive."),
            (self.realtime.is_some() && self.direct_source, "-R and '-u s' are mutually exclusive."),
        ];
        let mut conflicting = false;
        for (conflict, text) in conflicts {
            if conflict {
                msg::say("Config", text);
                conflicting = true;
            }
        }
        if conflicting {
            return Err(Fail(1));
        }
        if !self.recurse {
            self.symlinks = Symlinks::Ignore;
        }
        if self.pipe_out {
            self.target_is_dir = false;
            self.keep = true;
            self.order = true;
            self.fsync = false;
            self.fsync_dir = false;
        }
        if self.realtime.is_some() {
            self.blocking = 1;
        }
        if self.role != Role::Control {
            if self.dir_mode == 0 {
                self.dir_mode = self.dir_create_mode;
            } else if self.dir_mode & 0o700 == 0o700 {
                self.dir_create_mode = self.dir_mode;
            }
        }
        if self.role == Role::Sink && self.append {
            if let Some(dir) = &self.checkpoint_dir {
                // Without it, nothing could be continued, and nobody would know.
                if let Err(error) = sys::make_private_dirs(dir) {
                    return io_fail(&error, "Config", format_args!("creating restart directory {}", dir.display()));
                }
            }
        }
        if self.role == Role::Sink && self.append && self.checkpoint_dir.is_none() {
            let dir = sys::home_dir().join(".bbcp");
            if let Err(error) = std::fs::create_dir(&dir) {
                if error.kind() != std::io::ErrorKind::AlreadyExists {
                    return io_fail(&error, "Config", format_args!("creating restart directory {}", dir.display()));
                }
            }
            self.checkpoint_dir = Some(dir);
        }
        Ok(())
    }

    fn take_operands(&mut self, operands: &[Vec<u8>]) -> Res<()> {
        let mut specs = Vec::new();
        if let Some(file) = &self.list_file {
            match std::fs::read(file) {
                Ok(text) => specs.extend(
                    text.split(|&c| c == b'\n').take_while(|line| !line.is_empty()).map(<[u8]>::to_vec)
                ),
                Err(error) => return io_fail(&error, "Config", format_args!("opening {}", file.display())),
            }
        }
        specs.extend_from_slice(operands);
        let mut parsed = Vec::new();
        for spec in &specs {
            let operand = Operand::parse(spec);
            if let (Some(user), None) = (&operand.user, &operand.host) {
                msg::say("Config", format_args!("Missing host name for user {}", show(user)));
                return Err(usage(1));
            }
            if operand.path.is_empty() {
                msg::say("Config", format_args!("Missing file name in '{}'", show(spec)));
                return Err(usage(1));
            }
            // The agents read one path per line.
            if operand.path.contains(&b'\n') {
                return fail(1, "Config", format_args!("File names cannot contain line breaks - {:?}", show(spec)));
            }
            parsed.push(operand);
        }
        self.target = parsed.pop();
        self.sources = parsed;
        if self.sources.is_empty() {
            msg::say("Config", if self.target.is_some() {
                "Copy target not specified."
            } else {
                "Copy source not specified."
            });
            return Err(usage(1));
        }
        if self.sources.len() > 1 {
            if self.pipe_in {
                return fail(3, "Config", "Only one source allowed with '-N i'.");
            }
            self.target_is_dir = !self.pipe_out;
        }
        if self.base.is_some() {
            for source in self.sources.iter_mut().filter(|source| source.is_relative()) {
                source.user = source.user.take().or_else(|| self.base_user.clone());
                source.host = source.host.take().or_else(|| self.base_host.clone());
                self.target_is_dir |= !self.pipe_out;
            }
        }
        Ok(())
    }

    /// The options both agents receive, in the form bbcp 17.12 sends them.
    pub fn agent_options(&self) -> Res<Vec<u8>> {
        let mut line = Vec::new();
        {
            let mut add = |letter: char, value: &[u8]| {
                line.extend(format!(" -{letter}").into_bytes());
                if !value.is_empty() {
                    line.push(b' ');
                    line.extend(hide_spaces(value));
                }
            };
            let mut flag = |on: bool, letter: char| if on { add(letter, b"") };
            flag(self.make_target, 'A');
            flag(self.trace, 'D');
            flag(self.dash_e, 'e');
            flag(self.force, 'f');
            flag(self.skip_space_check, 'F');
            flag(self.keep, 'k');
            flag(self.truncate_only, 'K');
            flag(self.target_is_dir, 'M');
            flag(self.no_dns, 'n');
            flag(self.order, 'o');
            flag(self.omit_existing, 'O');
            flag(self.preserve && !self.preserve_times_only, 'p');
            flag(self.preserve_times_only, '~');
            flag(self.recurse, 'r');
            flag(self.verbose, 'v');
            flag(self.very_verbose, 'V');
            flag(self.reverse, 'z');
            flag(self.readable_only, '+');
            flag(self.omit_empty_dirs, '^');

            let mut number = |value: i64, letter: char| {
                if value != 0 { add(letter, value.to_string().as_bytes()) }
            };
            number(if self.blocking > 1 { self.blocking } else { 0 }, 'b');
            number(self.buffer_size, 'B');
            number(self.compression, 'c');
            number(self.progress as i64, 'P');
            number(self.qos.into(), 'q');
            number(self.streams as i64, 's');
            number(self.time_limit as i64, 't');
            number(self.max_window, 'U');
            number(self.rate_limit, 'x');
            if self.extra_buffers > 0 {
                add('b', format!("+{}", self.extra_buffers).as_bytes());
            }
            if self.max_window == 0 {
                add('W', format!("{}{}", if self.fixed_window { "=" } else { "" }, self.window).as_bytes());
            }
            if self.append {
                add('a', self.checkpoint_dir.as_ref().map_or(b"", |dir| dir.as_os_str().as_bytes()));
            }
            if let Some(base) = &self.base {
                add('d', base);
            }
            if let Some(spec) = &self.checks_spec {
                // Only this process writes the report, so do not send its path.
                let reports = self.checks.as_ref().is_some_and(|checks| checks.report_path.is_some());
                let end = spec.iter().position(|&c| c == b'=').filter(|_| reports);
                add('E', &spec[..end.map_or(spec.len(), |equals| equals + 1)]);
            }
            if !self.pipe_in && !self.pipe_out {
                let dir = if self.dir_mode != 0 { format!("{:o}/", self.dir_mode) } else { String::new() };
                add('m', format!("{dir}{:o}", self.mode).as_bytes());
            } else {
                let ends = [(self.pipe_in, b'i'), (self.pipe_out, b'o')];
                add('N', &ends.iter().filter(|end| end.0).map(|end| end.1).collect::<Vec<_>>());
            }
            if let Some(spec) = &self.realtime_spec {
                add('R', spec);
            }
            if self.direct_source || self.direct_sink {
                let ends = [(self.direct_sink, b't'), (self.direct_source, b's')];
                add('u', &ends.iter().filter(|end| end.0).map(|end| end.1).collect::<Vec<_>>());
            }
            if self.fsync {
                add('y', if self.fsync_dir { b"dd" } else { b"d" });
            }
            if let Some((first, last)) = self.ports {
                add('Z', format!("{first}:{last}").as_bytes());
            }
            match self.symlinks {
                Symlinks::Ignore => {}
                Symlinks::Follow => add('@', b"follow"),
                Symlinks::Keep => add('@', b"keep"),
            }
            add('Y', self.token.as_bytes());
        }
        if line.len() > LONGEST_OPTION_LINE {
            return fail(1, "Config", "The options are too long to send to the source and target.");
        }
        Ok(line)
    }

    /// Why this copy needs protocol 1, if it does.
    pub fn only_protocol_1(&self) -> Option<&'static str> {
        let sums = self.checks.as_ref().is_some_and(|checks| checks.source || checks.sink);
        let discards = self.target.as_ref().is_some_and(|target| target.path.starts_with(b"/dev/null"));
        if self.protocol == Some(1) {
            Some("-X 1")
        } else if self.realtime.is_some() {
            Some("-R")
        } else if self.direct_source || self.direct_sink {
            Some("-u")
        } else if sums && (self.pipe_in || self.pipe_out || discards) {
            Some("-E type= unless both ends are files")
        } else {
            None
        }
    }

    /// Whether this agent accepts connections. Normally the sink does, and
    /// with -z the source.
    pub fn listens(&self) -> bool {
        self.reverse == (self.role == Role::Source)
    }

    /// Whether the size of the copy can be checked against the source.
    pub fn size_is_known(&self) -> bool {
        self.realtime.is_none() && !self.pipe_in && !self.pipe_out
    }
}

fn parse_callback(text: &[u8]) -> Res<(String, u16)> {
    let invalid = || fail(1, "Config", format_args!("callback host invalid - {}", show(text)));
    let Some(colon) = text.iter().rposition(|&c| c == b':') else { return invalid() };
    let Ok(port) = show(&text[colon + 1..]).parse() else { return invalid() };
    if colon == 0 {
        return invalid();
    }
    Ok((show(&text[..colon]), port))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(args: &[&str]) -> Res<Config> {
        // Keep the developer's own configuration file out of the tests.
        std::env::set_var("bbcp_CONFIGFN", "/dev/null");
        Config::from_command_line(&args.iter().map(|arg| arg.as_bytes().to_vec()).collect::<Vec<_>>())
    }

    fn agent(config: &Config, role: Role) -> Config {
        let mut text = config.agent_options().unwrap();
        text.extend(b" -H host:5031\n/data/file\n\0");
        text.extend(Offer { key: [7; 32], peer_ready: true, required: false, most_streams: 9, routes: 6, preferred: 2, early: true }.encode());
        Config::for_agent(role, &mut text.as_slice()).unwrap()
    }

    #[test]
    fn operands() {
        let check = |spec: &str, user: Option<&str>, host: Option<&str>, path: &str, name: &str| {
            let operand = Operand::parse(spec.as_bytes());
            assert_eq!(operand.user.as_deref(), user.map(str::as_bytes), "{spec}");
            assert_eq!(operand.host.as_deref(), host.map(str::as_bytes), "{spec}");
            assert_eq!(operand.path, path.as_bytes(), "{spec}");
            assert_eq!(operand.name(), name.as_bytes(), "{spec}");
        };
        check("/a/b", None, None, "/a/b", "b");
        check("a/b", None, None, "a/b", "a/b");
        check("me@host:/a/b@c:d", Some("me"), Some("host"), "/a/b@c:d", "b@c:d");
        check("host:b", None, Some("host"), "b", "b");
        check("me@[::1]:/a", Some("me"), Some("[::1]"), "/a", "a");
        check("./a:b", None, None, "./a:b", "./a:b");
    }

    #[test]
    fn options_survive_the_trip_to_the_agents() {
        let config = parse(&[
            "-P", "2", "-s", "32", "-w", "4m", "-v", "-c", "1", "-E", "c32c", "-z", "-r", "-p",
            "-b", "4", "-b", "+9", "-x", "10m", "-t", "2m", "-m", "750/640", "-@", "keep", "-y", "dd",
            "-Z", "6000:6010", "-^", "-d", "host:/my dir", "a", "b", "/dst",
        ]).unwrap();
        assert_eq!(config.sources[1].host.as_deref(), Some(b"host".as_slice()));
        assert_eq!(config.target.as_ref().unwrap().host, None);
        let sink = agent(&config, Role::Sink);
        assert_eq!((sink.progress, sink.streams, sink.window), (2, 32, 4 << 20));
        assert!(sink.verbose && sink.reverse && sink.recurse && sink.preserve && sink.order);
        assert!(sink.target_is_dir && sink.omit_empty_dirs && sink.fsync_dir);
        assert_eq!((sink.blocking, sink.extra_buffers, sink.compression), (4, 9, 1));
        assert_eq!((sink.rate_limit, sink.time_limit), (10 << 20, 120));
        assert_eq!((sink.mode, sink.dir_mode, sink.dir_create_mode), (0o640, 0o750, 0o750));
        assert_eq!(sink.symlinks, Symlinks::Keep);
        assert_eq!(sink.ports, Some((6000, 6010)));
        assert_eq!(sink.base.as_deref(), Some(b"/my dir/".as_slice()));
        assert_eq!(sink.callback, Some(("host".into(), 5031)));
        assert_eq!(sink.token, config.token);
        assert_eq!(sink.offer, Some(Offer { key: [7; 32], peer_ready: true, required: false, most_streams: 9, routes: 6, preferred: 2, early: true }));
        assert_eq!(sink.checks, config.checks);
        assert_eq!(sink.target.unwrap().path, b"/data/file");
    }

    #[test]
    fn offers_of_other_versions() {
        let key = "07".repeat(32);
        // Before routes, and before the preferred route.
        let old = Offer::decode(format!("v2 {key} 1 0 9\n").as_bytes()).unwrap();
        assert_eq!((old.routes, old.preferred), (crate::v2::route::DIRECT, 0));
        let old = Offer::decode(format!("v2 {key} 1 0 9 7\n").as_bytes()).unwrap();
        assert_eq!((old.routes, old.preferred), (7, 0));
        // A later version can add fields.
        assert!(!old.early);
        let new = Offer::decode(format!("v2 {key} 1 0 9 7 4 1 something\n").as_bytes()).unwrap();
        assert_eq!((new.routes, new.preferred, new.early), (7, 4, true));
    }

    #[test]
    fn checksum_modes() {
        let modes = |args: &[&str]| {
            let config = parse(&[args, &["a", "b"]].concat()).unwrap();
            for role in [Role::Source, Role::Sink] {
                let mut sent = agent(&config, role).checks.unwrap();
                sent.report_path = config.checks.as_ref().unwrap().report_path.clone();
                assert_eq!(Some(sent), config.checks);
            }
            let checks = config.checks.unwrap();
            (checks.link, checks.source, checks.sink, checks.running, checks.print, checks.send())
        };
        assert_eq!(modes(&["-e"]), (true, false, false, false, false, false));
        assert_eq!(modes(&["-E", "c32c"]), (true, false, false, false, false, false));
        assert_eq!(modes(&["-E", "md5="]), (false, false, true, false, true, false));
        assert_eq!(modes(&["-E", "md5=/tmp/my sums"]), (false, false, true, false, true, false));
        assert_eq!(modes(&["-E", "%md5="]), (false, true, false, false, true, true));
        assert_eq!(modes(&["-e", "-E", "md5="]), (false, true, true, true, true, false));
        assert_eq!(modes(&["-e", "-E", "%md5="]), (true, true, false, false, true, true));
        assert_eq!(modes(&["-E", "a32=00112233"]), (false, false, true, false, false, false));
    }

    #[test]
    fn invalid_options_are_refused() {
        for args in [
            &["-s", "65", "a", "b"][..], &["-E", "sha1", "a", "b"], &["-E", "md5=00", "a", "b"],
            &["-w", "1k", "a", "b"], &["-m", "9", "a", "b"], &["-Z", "9:8", "a", "b"],
            &["-a", "-E", "md5=", "a", "b"], &["-N", "i", "-r", "a", "b"], &["-k", "-K", "a", "b"],
            &["-N", "io", "a", "b", "c"], &["-R", "q", "a", "b"], &["a"], &[], &["me@a", "b"], &["host:", "b"],
        ] {
            assert!(parse(args).is_err(), "{args:?}");
        }
    }

    #[test]
    fn realtime_options() {
        let config = parse(&["-R", "c=1,i=9,t,v,/tmp/lock", "a", "b"]).unwrap();
        let realtime = agent(&config, Role::Source).realtime.unwrap();
        assert_eq!((realtime.check_seconds, realtime.idle_limit), (1, 9));
        assert!(realtime.temporary && realtime.verify && !realtime.hide);
        assert_eq!(realtime.lock_file, Some("/tmp/lock".into()));
    }
}
