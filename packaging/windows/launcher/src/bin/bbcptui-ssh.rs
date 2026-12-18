//! What bbcp runs instead of ssh: see bbcptui_app/sshpipe.py.

fn main() -> std::process::ExitCode {
    bbcptui_launcher::run("bbcptui_app.sshpipe", false, &[])
}
