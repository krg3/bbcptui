//! Diagnostics and the error type shared by every module.

use std::fmt::Display;
use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;

/// An error that has already been reported. Holds the process exit code.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Fail(pub i32);

pub type Res<T> = Result<T, Fail>;

static TRACE: AtomicBool = AtomicBool::new(false);
static WHO: OnceLock<&'static str> = OnceLock::new();

pub fn set_who(who: &'static str) {
    let _ = WHO.set(who);
}

pub fn set_trace(on: bool) {
    TRACE.store(on, Ordering::Relaxed);
}

pub fn tracing() -> bool {
    TRACE.load(Ordering::Relaxed)
}

pub fn who() -> &'static str {
    WHO.get().copied().unwrap_or("CTL")
}

/// Write one complete line so that messages from both hosts do not interleave.
pub fn line(text: impl Display) {
    let _ = io::stderr().write_all(format!("{text}\n").as_bytes());
}

pub fn say(section: &str, text: impl Display) {
    if tracing() {
        line(format_args!("bbcp_{}.{section}: {text}", who()));
    } else {
        line(format_args!("bbcp: {text}"));
    }
}

pub fn fail<T>(code: i32, section: &str, text: impl Display) -> Res<T> {
    say(section, text);
    Err(Fail(code))
}

/// Report an I/O error and use its errno as the exit code, as bbcp does.
pub fn io_fail<T>(error: &io::Error, section: &str, action: impl Display) -> Res<T> {
    fail(errno(error), section, format_args!("{} {action}", describe(error)))
}

pub fn errno(error: &io::Error) -> i32 {
    error.raw_os_error().filter(|code| (1..256).contains(code)).unwrap_or(1)
}

pub fn describe(error: &io::Error) -> String {
    let text = error.to_string();
    match text.find(" (os error ") {
        Some(end) => text[..end].to_string(),
        None => text,
    }
}

/// Render a path or protocol field for a message.
pub fn show(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

#[macro_export]
macro_rules! debug {
    ($($arg:tt)*) => {
        if $crate::msg::tracing() {
            $crate::msg::line(format_args!(
                "bbcp_{} {}: {}", $crate::msg::who(), std::process::id(), format_args!($($arg)*)
            ));
        }
    };
}

/// Scale a byte rate the way bbcp prints it, such as `12.3 MB/s`.
pub fn rate(bytes: f64, seconds: f64) -> String {
    let mut value = if seconds > 0.0 { bytes / seconds } else { 0.0 };
    let mut unit = "";
    for next in ["K", "M", "G", "T", "P", "E"] {
        if value < 1024.0 {
            break;
        }
        value /= 1024.0;
        unit = next;
    }
    format!("{value:.1} {unit}B/s")
}

/// Local time as `YYMMDD HH:MM:SS`.
#[cfg(windows)]
pub fn timestamp() -> String {
    let (year, month, day, hour, minute, second) = crate::sys::local_time();
    format!("{:02}{month:02}{day:02} {hour:02}:{minute:02}:{second:02}", year % 100)
}

/// Local time as `YYMMDD HH:MM:SS`.
#[cfg(unix)]
pub fn timestamp() -> String {
    // SAFETY: time and localtime_r only write to the locals passed to them.
    let tm = unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut tm);
        tm
    };
    format!(
        "{:02}{:02}{:02} {:02}:{:02}:{:02}",
        tm.tm_year % 100, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rates_use_binary_units() {
        assert_eq!(rate(512.0, 1.0), "512.0 B/s");
        assert_eq!(rate(3.0 * 1024.0 * 1024.0, 2.0), "1.5 MB/s");
        assert_eq!(rate(5.0, 0.0), "0.0 B/s");
    }

    #[test]
    fn os_errors_drop_the_rust_suffix() {
        let error = io::Error::from_raw_os_error(libc::ENOENT);
        assert_eq!(describe(&error), "No such file or directory");
        assert_eq!(errno(&error), libc::ENOENT);
    }
}
