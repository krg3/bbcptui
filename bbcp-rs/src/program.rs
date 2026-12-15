//! Programs used as the source or target with `-N`.

use std::ffi::OsStr;
use std::io;
use std::os::fd::AsFd;
use std::os::unix::ffi::OsStrExt;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};

use crate::msg::{fail, io_fail, say, show, Res};
use crate::sys;

/// Process id of the running program, or 0.
static RUNNING: AtomicU32 = AtomicU32::new(0);

/// Stop the program when this process has to exit without unwinding.
pub fn stop_running() {
    match RUNNING.swap(0, Ordering::SeqCst) {
        0 => {}
        pid => sys::terminate(pid),
    }
}

pub struct Program {
    pub child: Child,
    name: String,
}

/// `BBCP_ALLOWPP` lists the programs a host lets bbcp run. Empty or 0 means none.
fn allowed(name: &[u8], list: Option<&OsStr>) -> Result<(), String> {
    let Some(list) = list.map(OsStr::as_bytes) else { return Ok(()) };
    if list.is_empty() || list == b"0" {
        return Err("program pipes are not allowed".into());
    }
    if list.split(|&c| c == b' ').any(|entry| entry == name) {
        return Ok(());
    }
    Err(format!("{} is not allowed as a program pipe", show(name)))
}

impl Program {
    /// Start a command line. Words are separated by spaces and there is no quoting.
    pub fn start(command: &[u8], reads_copy: bool) -> Res<Program> {
        let mut words = command.split(|&c| c == b' ').filter(|word| !word.is_empty()).map(OsStr::from_bytes);
        let Some(program) = words.next() else { return fail(libc::EINVAL, "Pipe", "Program not specified.") };
        if let Err(reason) = allowed(program.as_bytes(), std::env::var_os("BBCP_ALLOWPP").as_deref()) {
            return fail(libc::EPERM, "Pipe", reason);
        }
        let mut command = Command::new(program);
        command.args(words);
        if reads_copy {
            // Standard output carries the replies to the control process.
            let errors = io::stderr().as_fd().try_clone_to_owned();
            command.stdin(Stdio::piped()).stdout(errors.map_or_else(|_| Stdio::null(), Stdio::from));
        } else {
            command.stdin(Stdio::null()).stdout(Stdio::piped());
        }
        let name = show(program.as_bytes());
        match command.spawn() {
            Ok(child) => {
                RUNNING.store(child.id(), Ordering::SeqCst);
                Ok(Program { child, name })
            }
            Err(error) => io_fail(&error, "Pipe", format_args!("running {name}")),
        }
    }

    /// Wait for the program. Its failure is a failure of the copy.
    pub fn finish(&mut self) -> Res<()> {
        let status = self.child.wait();
        RUNNING.store(0, Ordering::SeqCst);
        match status {
            Ok(status) if status.success() => Ok(()),
            Ok(status) => fail(status.code().filter(|code| *code > 0).unwrap_or(1), "Pipe",
                format_args!("{} failed with {status}", self.name)),
            Err(error) => io_fail(&error, "Pipe", format_args!("waiting for {}", self.name)),
        }
    }
}

impl Drop for Program {
    fn drop(&mut self) {
        // Reached with a live child only when the copy failed first.
        drop(self.child.stdin.take());
        drop(self.child.stdout.take());
        RUNNING.store(0, Ordering::SeqCst);
        if let Ok(None) = self.child.try_wait() {
            if self.child.kill().is_ok() {
                let _ = self.child.wait();
            } else {
                say("Pipe", format_args!("Unable to stop {}", self.name));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_allow_list_is_enforced() {
        let check = |name: &str, list: Option<&str>| allowed(name.as_bytes(), list.map(OsStr::new)).is_ok();
        assert!(check("tar", None));
        assert!(check("tar", Some("cat tar")));
        assert!(!check("sh", Some("cat tar")));
        assert!(!check("tar", Some("")) && !check("tar", Some("0")));
    }
}
