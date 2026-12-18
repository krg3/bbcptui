//! bbcp: copy files over several TCP streams at once.
//!
//! A copy involves three processes. The one the user starts (`control`) runs
//! an agent on each host, over ssh if the host is remote. The `source` agent
//! reads the files and the `sink` agent writes them. Both speak the protocol
//! of bbcp 17.12, so either end can be the original C++ program.

mod checksum;
mod config;
mod control;
mod flow;
mod fsys;
mod getopt;
mod link;
mod msg;
mod net;
mod plat;
mod program;
mod recv;
mod relay;
mod send;
mod session;
mod sink;
mod source;
mod sys;
mod v2;
mod wire;

use std::io::{self, BufRead, BufReader, Read, Write};
use crate::plat::OsStringExt;
use std::process::exit;
use std::thread;
use std::time::Duration;

use config::{Config, Role};
use msg::{Fail, Res};

/// Exit code of an agent whose control process has gone away.
const ABANDONED: i32 = 8;

fn abandon() -> ! {
    program::stop_running();
    v2::sink::abandon();
    exit(ABANDONED)
}

/// Exit if the control process dies, so that no agent is left running.
fn watch_control(mut input: impl BufRead + Send + 'static) {
    thread::spawn(move || {
        let mut line = Vec::new();
        // The limit only matters if something else writes here.
        while !matches!((&mut input).take(4096).read_until(b'\n', &mut line), Ok(0) | Err(_)) {
            v2::route::told(&line);
            line.clear();
        }
        abandon();
    });
    let parent = sys::parent_pid();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(5));
        if sys::parent_pid() != parent {
            abandon();
        }
    });
}

fn run_agent(role: Role) -> Res<()> {
    let mut input = BufReader::new(io::stdin());
    let config = Config::for_agent(role, &mut input)?;
    watch_control(input);
    if role == Role::Source { source::run(&config) } else { sink::run(&config) }
}

fn main() {
    let args: Vec<Vec<u8>> = std::env::args_os().skip(1).map(OsStringExt::into_vec).collect();
    let result = match args.first().map(Vec::as_slice) {
        Some(b"SRC") => {
            msg::set_who("SRC");
            run_agent(Role::Source)
        }
        Some(b"SNK") => {
            msg::set_who("SNK");
            run_agent(Role::Sink)
        }
        Some(b"RLY") => relay::run(args.get(1).map_or(&[], Vec::as_slice)),
        _ => Config::from_command_line(&args).and_then(|config| control::run(&config)),
    };
    let _ = io::stdout().flush();
    exit(result.map_or_else(|Fail(code)| code, |()| 0));
}
