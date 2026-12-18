#![windows_subsystem = "windows"]
//! The window.

fn main() -> std::process::ExitCode {
    bbcptui_launcher::run("bbcptui_app", true, &["--gui"])
}
