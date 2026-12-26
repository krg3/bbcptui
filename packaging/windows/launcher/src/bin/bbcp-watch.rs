#![windows_subsystem = "windows"]
//! Watched folders, as Task Scheduler starts them.

fn main() -> std::process::ExitCode {
    bbcptui_launcher::run("bbcptui_app.watch", true, &[])
}
