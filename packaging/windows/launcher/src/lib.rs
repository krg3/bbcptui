//! The programs of the Windows version are Python modules. These small
//! executables start them with the Python in the `python` folder next to them,
//! so that they have an icon, can be given to Task Scheduler, and can stand in
//! for ssh when bbcp runs it.

use std::path::PathBuf;
use std::process::{Command, ExitCode};

/// Run `python -I -m module` with the arguments of this program.
pub fn run(module: &str, window: bool, extra: &[&str]) -> ExitCode {
    let here = std::env::current_exe().ok().and_then(|path| path.parent().map(PathBuf::from)).unwrap_or_default();
    // pythonw has no console, for the window and the background watcher.
    let python = here.join("python").join(if window { "pythonw.exe" } else { "python.exe" });
    let mut command = Command::new(&python);
    command.args(["-I", "-m", module]).args(extra).args(std::env::args_os().skip(1));
    if window {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    match command.status() {
        Ok(status) => ExitCode::from(status.code().unwrap_or(1).clamp(0, 255) as u8),
        Err(error) => {
            eprintln!("bbcptui: cannot start {}: {error}", python.display());
            ExitCode::from(255)
        }
    }
}
