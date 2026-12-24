//! Copies from the command line, like scp. It runs in the console it was started from.

fn main() -> std::process::ExitCode {
    bbcptui_launcher::run("bbcptui_app.cli", false, &[])
}
