//! Connecting the source and sink: login, window agreement, data streams.

use std::io::Write;
use std::net::TcpStream;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use crate::config::{Config, Role};
use crate::debug;
use crate::msg::{fail, io_fail, say, show, Res};
use crate::net::{connect, own_name, unbuffered_line, words, Control, Listener, Tuning};
use crate::sys::unacknowledged;
use crate::wire::VERSION;

/// bbcp compares this much of the version and warns about a difference.
const VERSION_PREFIX: usize = 11;
const LOGIN_TIMEOUT: Duration = Duration::from_secs(5);
const PAGE: i64 = 4096;
/// Ends the login reply of a listener that can take all connections at once.
/// bbcp 17.12 ignores extra words there.
const FAST_ACCEPT: &[u8] = b"fastaccept";
/// How many connections a bbcp 17.12 listener can have waiting. Its host
/// silently loses connections that arrive while the queue is full.
const OLD_BACKLOG: usize = 8;
const CONFIRM_TIMEOUT: Duration = Duration::from_secs(8);
const CONFIRM_TRIES: u32 = 4;

pub struct Session {
    pub control: Control,
    pub links: Vec<TcpStream>,
    pub block_size: usize,
    tuning: Tuning,
    host: String,
    very_verbose: bool,
}

/// Window and buffer sizes, adjusted until both ends agree.
struct Terms<'a> {
    config: &'a Config,
    tuning: Tuning,
    buffer: i64,
}

struct Offer {
    window: i64,
    autotune: bool,
    buffer: i64,
}

fn whole_pages(size: i64) -> i64 {
    (size / PAGE * PAGE).max(PAGE)
}

impl Terms<'_> {
    fn new(config: &Config) -> Terms<'_> {
        let tuning = Tuning::new(config);
        let buffer = if config.buffer_size > 0 {
            config.buffer_size
        } else if tuning.window > 418816 {
            524288
        } else {
            tuning.window + tuning.window / 4
        };
        Terms { config, tuning, buffer: whole_pages(buffer) }
    }

    fn is_source(&self) -> bool {
        self.config.role == Role::Source
    }

    fn fix_window(&mut self, window: i64) {
        self.tuning.window = window;
        self.tuning.autotune = false;
        if self.config.verbose {
            say("Login", format_args!("Source window size reduced to {window} bytes."));
        }
    }

    /// The source's blocks must fit in the sink's buffers.
    fn match_buffer(&mut self, peer: i64) {
        let differs = if self.is_source() { peer < self.buffer } else { peer > self.buffer };
        if differs {
            self.buffer = whole_pages(peer);
        }
    }

    /// Answer the window offered at login with the one the peer should use.
    fn answer(&mut self, offer: &Offer) -> i64 {
        self.match_buffer(offer.buffer);
        let own = self.tuning.window;
        let (source, sink) = if self.is_source() { (own, offer.window) } else { (offer.window, own) };
        if self.tuning.autotune && offer.autotune {
            if sink < source && self.config.verbose {
                say("Login", format_args!("Target autotuning may be misconfigured; max set to {sink} bytes."));
            }
            return offer.window;
        }
        if self.is_source() {
            if source > sink {
                self.fix_window(sink);
            }
            return sink;
        }
        source.min(sink)
    }

    /// Apply the peer's answer to our own offer.
    fn settle(&mut self, window: i64, buffer: i64) {
        if self.is_source() && window < self.tuning.window {
            self.fix_window(window);
        }
        self.match_buffer(buffer);
    }
}

fn size(text: Option<&&[u8]>) -> Option<i64> {
    std::str::from_utf8(text?).ok()?.parse().ok().filter(|size| (1..=1 << 31).contains(size))
}

fn check_version(config: &Config, peer: &str, version: &[u8]) {
    let prefix = |text: &'_ [u8]| text[..text.len().min(VERSION_PREFIX)].to_vec();
    let (theirs, ours) = (prefix(version), prefix(VERSION.as_bytes()));
    if theirs == ours {
        return;
    }
    let age = if theirs < ours { "an older" } else { "a newer" };
    say("Version", format_args!("Warning: {peer} is running {age} version of bbcp"));
    if config.very_verbose {
        say("Version", format_args!("{peer} running version {}", show(version)));
    }
}

impl Session {
    pub fn open(config: &Config) -> Res<Session> {
        let mut terms = Terms::new(config);
        if config.listens() {
            let listener = Listener::bind(config, &terms.tuning)?;
            listener.announce(config);
            let streams = accept_all(config, &mut terms, &listener, None)?;
            Session::start(config, terms, streams)
        } else {
            let streams = connect_all(config, &mut terms)?;
            Session::start(config, terms, streams)
        }
    }

    /// Continue with a listener whose first connection has arrived.
    pub fn accept(config: &Config, mut listener: Listener, first: TcpStream) -> Res<Session> {
        let mut terms = Terms::new(config);
        listener.set_tuning(&terms.tuning);
        let streams = accept_all(config, &mut terms, &listener, Some(first))?;
        Session::start(config, terms, streams)
    }

    fn start(config: &Config, terms: Terms, (control, links): (Control, Vec<TcpStream>)) -> Res<Session> {
        // bbcp has always subtracted a header and rounded to whole pages.
        let block = match config.role {
            Role::Source => match (terms.buffer - 32) / PAGE * PAGE {
                0 => terms.buffer - 32,
                size => size,
            },
            _ => terms.buffer,
        };
        debug!("{} streams, {block} byte blocks", links.len());
        let session = Session {
            control, links, block_size: block as usize, tuning: terms.tuning,
            host: if config.very_verbose { own_name(config.no_dns, config.ipv4) } else { String::new() },
            very_verbose: config.very_verbose,
        };
        session.report(false);
        Ok(session)
    }

    fn report(&self, last: bool) {
        if self.very_verbose && (!last || self.tuning.autotune) {
            self.tuning.report(&self.host, &self.links[0], last);
        }
    }

    pub fn finish(&self) {
        self.report(true);
        if self.very_verbose {
            let (system, user) = crate::sys::cpu_seconds();
            let end = if crate::msg::who() == "SRC" { "Source" } else { "Target" };
            crate::msg::line(format_args!("{end} cpu={:.3} (sys={system:.3} usr={user:.3}).", system + user));
        }
    }
}

fn accept_all(
    config: &Config, terms: &mut Terms, listener: &Listener, mut first: Option<TcpStream>,
) -> Res<(Control, Vec<TcpStream>)> {
    let mut control: Option<Control> = None;
    let mut links = Vec::new();
    while links.len() < config.streams {
        let accepted = first.take().map_or_else(|| listener.accept(), Ok);
        let Ok(mut stream) = accepted else {
            return fail(2, "Accept", format_args!(
                "Unable to allocate more than {} of {} data streams.", links.len(), config.streams
            ));
        };
        let _ = stream.set_read_timeout(Some(LOGIN_TIMEOUT));
        let line = unbuffered_line(&mut stream).unwrap_or_default();
        let _ = stream.set_read_timeout(None);
        let fields = words(&line);
        // The control stream logs in first.
        let expected: &[u8] = if control.is_some() { b"data" } else { b"ctlr" };
        let valid = fields.len() >= 3 && fields[0] == b"login" && fields[1] == expected
            && !config.token.is_empty() && fields[2] == config.token.as_bytes();
        if !valid {
            // This could be a port scan, so keep waiting for the real peer.
            let peer = stream.peer_addr().map_or_else(|_| "unknown".into(), |peer| peer.to_string());
            say("Process_Login", format_args!("Invalid login from {peer}"));
            continue;
        }
        if control.is_some() {
            links.push(stream);
            continue;
        }
        let login = Control::new(stream)?;
        let field = |name: &[u8]| fields.iter().position(|field| *field == name).and_then(|at| fields.get(at + 1));
        check_version(config, &login.peer, field(b"ver:").copied().unwrap_or(b"02.01.12.00.0"));
        let window = match field(b"wsz:") {
            None => terms.tuning.window,
            Some(text) => {
                let Some(window) = size(Some(text)) else {
                    return fail(2, "Login", format_args!("Invalid window size - {}", show(text)));
                };
                let buffer = size(field(b"dsz:").or_else(|| field(b"bsz:"))).unwrap_or(window);
                terms.answer(&Offer { window, autotune: text.starts_with(b"+"), buffer })
            }
        };
        login.send(format!("204 loginok wsz: {window} {} {}\n", terms.buffer, show(FAST_ACCEPT)).as_bytes())?;
        control = Some(login);
    }
    match control {
        Some(control) => Ok((control, links)),
        None => fail(2, "Accept", "No control stream."),
    }
}

fn connect_all(config: &Config, terms: &mut Terms) -> Res<(Control, Vec<TcpStream>)> {
    let mut control = Control::new(connect(config, &terms.tuning, 3)?)?;
    let plus = if terms.tuning.autotune { "+" } else { "" };
    control.send(format!(
        "login ctlr {} wsz: {plus}{} ver: {VERSION} dsz: {}\n", config.token, terms.tuning.window, terms.buffer
    ).as_bytes())?;
    let line = control.line()?.unwrap_or_default();
    let fields = words(&line);
    let agreed = match fields[..] {
        [_, b"loginok", b"wsz:", window, ..] => size(Some(&window)),
        _ => None,
    };
    let Some(window) = agreed else {
        return fail(2, "Request_Login", "Invalid login ack sequence.");
    };
    terms.settle(window, size(fields.get(4)).unwrap_or(window));

    let tuning = &terms.tuning;
    let at_once = if fields.contains(&FAST_ACCEPT) { config.streams } else { OLD_BACKLOG };
    let started = AtomicUsize::new(0);
    let links: Vec<Res<TcpStream>> = std::thread::scope(|scope| {
        let connecting: Vec<_> = (0..at_once.min(config.streams)).map(|_| scope.spawn(|| {
            let mut links = Vec::new();
            while started.fetch_add(1, Ordering::SeqCst) < config.streams {
                links.push(connect_data(config, tuning));
            }
            links
        })).collect();
        connecting.into_iter().flat_map(|thread| thread.join().unwrap()).collect()
    });
    let links: Vec<TcpStream> = links.into_iter().flatten().collect();
    if links.len() < config.streams {
        return fail(2, "Connect", format_args!(
            "Unable to allocate more than {} of {} data streams.", links.len(), config.streams
        ));
    }
    Ok((control, links))
}

/// Open one data stream and make sure the listener's host has it. A connection
/// lost from a full queue looks open here, but nothing sent on it arrives.
fn connect_data(config: &Config, tuning: &Tuning) -> Res<TcpStream> {
    for _ in 0..CONFIRM_TRIES {
        let mut stream = connect(config, tuning, 0)?;
        if let Err(error) = stream.write_all(format!("login data {}\n", config.token).as_bytes()) {
            return io_fail(&error, "Request_Login", "requesting data path.");
        }
        let deadline = Instant::now() + CONFIRM_TIMEOUT;
        while Instant::now() < deadline {
            match unacknowledged(&stream) {
                Ok(0) => return Ok(stream),
                Ok(_) => std::thread::sleep(Duration::from_millis(2)),
                Err(error) => return io_fail(&error, "Request_Login", "checking a data stream"),
            }
        }
        debug!("a data stream was lost; connecting again");
    }
    fail(libc::ETIMEDOUT, "Request_Login", "The other side does not answer on a data stream.")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn terms(config: &Config, window: i64, autotune: bool) -> Terms<'_> {
        let mut terms = Terms::new(config);
        terms.tuning.window = window;
        terms.tuning.autotune = autotune;
        terms.buffer = whole_pages(window + window / 4);
        terms
    }

    #[test]
    fn the_smaller_window_wins() {
        let (source, sink) = (Config::new(Role::Source), Config::new(Role::Sink));
        let (mut from, mut to) = (terms(&source, 400000, false), terms(&sink, 100000, false));
        let window = to.answer(&Offer { window: 400000, autotune: false, buffer: from.buffer });
        from.settle(window, to.buffer);
        assert_eq!((window, from.tuning.window), (100000, 100000));
        assert!(from.buffer <= to.buffer);

        // The same with -z, where the source answers.
        let (mut from, mut to) = (terms(&source, 400000, false), terms(&sink, 100000, false));
        let window = from.answer(&Offer { window: 100000, autotune: false, buffer: to.buffer });
        to.settle(window, from.buffer);
        assert_eq!((window, from.tuning.window), (100000, 100000));
        assert!(from.buffer <= to.buffer);
    }

    #[test]
    fn autotuning_survives_when_both_ends_have_it() {
        let (source, sink) = (Config::new(Role::Source), Config::new(Role::Sink));
        let (mut from, mut to) = (terms(&source, 400000, true), terms(&sink, 100000, true));
        let window = to.answer(&Offer { window: 400000, autotune: true, buffer: from.buffer });
        from.settle(window, to.buffer);
        assert_eq!(window, 400000);
        assert!(from.tuning.autotune && from.buffer <= to.buffer);
    }
}
