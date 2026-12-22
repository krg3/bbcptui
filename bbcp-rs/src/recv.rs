//! The sink side of one file:
//! one thread per stream -> (decompress) -> (checksum) -> write.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use crate::plat::{self, OsStrExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::mpsc::{channel, RecvTimeoutError};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use flate2::{Decompress, FlushDecompress, Status};

use crate::checksum::{hex, Hasher, Sum};
use crate::config::{Checks, Config};
use crate::debug;
use crate::flow::{Block, Pool, Queue, Reader, Stop, ALIGNMENT};
use crate::fsys::{Fs, Info};
use crate::link;
use crate::msg::{self, fail, io_fail, say, Fail, Res};
use crate::program::Program;
use crate::session::Session;
use crate::sys;

pub struct Incoming<'a> {
    pub path: &'a Path,
    pub fs: Fs,
    /// The target is an existing named pipe rather than a program.
    pub fifo: bool,
    /// Where an interrupted copy resumes.
    pub start: i64,
    pub size: i64,
}

pub struct RecvPools {
    wire: Pool,
    /// Decompressed blocks.
    plain: Pool,
}

impl RecvPools {
    pub fn new(session: &Session) -> RecvPools {
        RecvPools { wire: Pool::new(session.block_size), plain: Pool::new(session.block_size) }
    }
}

pub enum Output {
    Discard,
    File(File),
    Stream(Option<Box<dyn Write + Send>>, Option<Program>),
}

struct Writer<'a> {
    output: Output,
    name: &'a Path,
    /// Transfers must be aligned. Only the last block may be padded.
    aligned: bool,
    padded: bool,
    size: i64,
}

pub fn open(config: &Config, item: &Incoming, path: &Path) -> Res<Output> {
    match item.fs {
        Fs::Null => return Ok(Output::Discard),
        Fs::Pipe if !item.fifo => {
            let mut program = Program::start(path.as_os_str().as_bytes(), true)?;
            let input = program.child.stdin.take().expect("stdin is piped");
            return Ok(Output::Stream(Some(Box::new(input)), Some(program)));
        }
        _ => {}
    }
    let mut options = OpenOptions::new();
    options.write(true);
    if item.fs == Fs::Pipe {
        return match options.open(path) {
            Ok(file) => Ok(Output::Stream(Some(Box::new(file)), None)),
            Err(error) => io_fail(&error, "RecvFile", format_args!("opening {}", path.display())),
        };
    }
    if config.force {
        if !config.truncate_only {
            let _ = fs::remove_file(path);
        }
        options.create(true).truncate(true);
    } else if config.append {
        options.create(item.start == 0);
    } else {
        options.create_new(true);
    }
    // The file stays write-only until it is complete, unless others are meant
    // to follow it as it grows. Then the set-uid bit marks it as incomplete.
    let shown = config.realtime.as_ref().is_some_and(|realtime| !realtime.hide);
    plat::create_mode(&mut options, if shown { config.mode | 0o4200 } else { 0o200 });
    match options.open(path) {
        Ok(file) => Ok(Output::File(file)),
        Err(error) => io_fail(&error, "RecvFile", format_args!("opening {}", path.display())),
    }
}

/// Flush a finished file to disk if `-y` asks for it.
pub fn sync(config: &Config, name: &Path, file: &File) -> io::Result<()> {
    if config.fsync {
        file.sync_all()?;
    }
    if config.fsync_dir {
        let dir = name.parent().filter(|dir| !dir.as_os_str().is_empty()).unwrap_or(Path::new("."));
        File::open(dir)?.sync_all()?;
    }
    Ok(())
}

impl Output {
    /// Write to a pipe or program. Other outputs ignore this.
    pub fn write_stream(&mut self, data: &[u8], name: &Path) -> Res<()> {
        let Output::Stream(stream, program) = self else { return Ok(()) };
        let Err(error) = stream.as_mut().expect("open until finish").write_all(data) else { return Ok(()) };
        if let (Some(program), io::ErrorKind::BrokenPipe) = (program, error.kind()) {
            // The program's own exit code says more than EPIPE does.
            program.finish()?;
            return fail(1, "Write", format_args!("{} stopped reading early", name.display()));
        }
        io_fail(&error, "Write", format_args!("writing {}", name.display()))
    }

    pub fn finish_stream(self) -> Res<()> {
        let Output::Stream(stream, program) = self else { return Ok(()) };
        drop(stream);
        program.map_or(Ok(()), |mut program| program.finish())
    }
}

impl Writer<'_> {
    fn write(&mut self, block: &mut Block) -> Res<()> {
        let result = match &mut self.output {
            Output::Discard => Ok(()),
            Output::Stream(..) => return self.output.write_stream(block.data(), self.name),
            Output::File(file) => {
                let align = ALIGNMENT as i64;
                let end = block.offset + block.length as i64;
                if self.aligned && (block.offset % align != 0 || (end % align != 0 && end != self.size)) {
                    self.aligned = false;
                    if let Err(error) = sys::set_direct(file, false) {
                        return io_fail(&error, "Write", format_args!("leaving direct output for {}", self.name.display()));
                    }
                }
                let mut length = block.length;
                if self.aligned {
                    length = length.next_multiple_of(ALIGNMENT);
                    block.buffer[block.length..length].fill(0);
                    self.padded |= length != block.length;
                }
                plat::write_all_at(file, &block.buffer[..length], block.offset as u64)
            }
        };
        result.or_else(|error| io_fail(&error, "Write", format_args!("writing {}", self.name.display())))
    }

    fn finish(self, config: &Config) -> Res<()> {
        match self.output {
            Output::Discard => Ok(()),
            output @ Output::Stream(..) => output.finish_stream(),
            Output::File(file) => {
                let result = if self.padded { file.set_len(self.size as u64) } else { Ok(()) };
                result
                    .and_then(|()| sync(config, self.name, &file))
                    .and_then(|()| sys::close(file))
                    .or_else(|error| io_fail(&error, "Write", format_args!("closing {}", self.name.display())))
            }
        }
    }
}

/// Counters for the progress and completion messages.
#[derive(Default)]
pub struct Counts {
    pub written: AtomicI64,
    pub packed: AtomicI64,
}

impl Counts {
    pub fn ratio(&self, compressed: bool) -> String {
        if !compressed {
            return String::new();
        }
        let packed = self.packed.load(Ordering::Relaxed);
        let written = self.written.load(Ordering::Relaxed);
        let ratio = if packed == 0 { 0.0 } else { written as f64 / packed as f64 };
        format!(" compressed {ratio:.1}")
    }
}

fn decompress(
    input: &Queue, offset: i64, pools: &RecvPools, output: &Queue, counts: &Counts,
) -> Res<(usize, usize)> {
    let mut input = Reader::new(input, true, 0);
    let mut stream = Decompress::new(true);
    let mut plain = pools.plain.take();
    let (mut used, mut offset) = (0, offset);
    let (mut started, mut ended) = (false, false);
    while let Some(block) = input.next()? {
        started = true;
        let mut at = 0;
        // Continue past the end of the input while the output is full, because
        // zlib may be holding more.
        let mut full = false;
        while !ended && (at < block.length || full) {
            let (read, written) = (stream.total_in(), stream.total_out());
            match stream.decompress(&block.data()[at..], &mut plain[used..], FlushDecompress::None) {
                Ok(status) => ended = status == Status::StreamEnd,
                Err(error) => return fail(libc::EILSEQ, "Zlib", format_args!("{error} performing expansion")),
            }
            at += (stream.total_in() - read) as usize;
            used += (stream.total_out() - written) as usize;
            full = used == plain.len();
            if full {
                let block = std::mem::replace(&mut plain, pools.plain.take());
                output.push(Block::new(block, used, offset))?;
                offset += used as i64;
                used = 0;
            }
        }
        counts.packed.fetch_add(block.length as i64, Ordering::Relaxed);
        pools.wire.give(block.buffer);
    }
    if started && !ended {
        return fail(libc::EILSEQ, "Zlib", "The compressed data ended early");
    }
    if used > 0 {
        output.push(Block::new(plain, used, offset))?;
    } else {
        pools.plain.give(plain);
    }
    Ok((input.reorders, input.most_held))
}

fn checksum(checks: &Checks, running: bool, name: &Path, input: &mut Reader, output: &Queue) -> Res<Sum> {
    let mut hasher = Hasher::new(checks.kind);
    let size = checks.kind.size();
    while let Some(block) = input.next()? {
        hasher.update(block.data());
        if running && hasher.running()[..size] != block.sum[..size] {
            return fail(libc::EILSEQ, "Write", format_args!(
                "{} xfr checksum error at offset {}", name.display(), block.offset
            ));
        }
        output.push(block)?;
    }
    let sum = hasher.finish();
    let found = &sum[..size];
    if let Some(expect) = checks.expect.as_ref().filter(|expect| expect.as_slice() != found) {
        return fail(libc::EILSEQ, "Write", format_args!(
            "{} target checksum {} does not match {}", name.display(), hex(expect), hex(found)
        ));
    }
    Ok(sum)
}

/// Print a progress line every few seconds until `finished` is dropped.
/// `already` is what an earlier try left of the `expected` bytes: it counts
/// for how far the copy is, not for its speed.
pub fn report_progress(config: &Config, expected: i64, already: u64, counts: &Counts, finished: &std::sync::mpsc::Receiver<()>) {
    let start = Instant::now();
    let (mut last_time, mut last_bytes) = (start, 0);
    let interval = Duration::from_secs(config.progress);
    while finished.recv_timeout(interval) == Err(RecvTimeoutError::Timeout) {
        let (now, bytes) = (Instant::now(), counts.written.load(Ordering::Relaxed));
        let percent = if config.size_is_known() && expected > 0 {
            format!("{}%", (i128::from(already) + i128::from(bytes)) * 100 / i128::from(expected))
        } else {
            "not".into()
        };
        let average = msg::rate(bytes as f64, (now - start).as_secs_f64());
        let speed = if config.verbose {
            let recent = msg::rate((bytes - last_bytes) as f64, (now - last_time).as_secs_f64());
            format!("{recent}, avg {average}")
        } else {
            average
        };
        (last_time, last_bytes) = (now, bytes);
        msg::line(format_args!(
            "bbcp: {}  {percent} done; {speed}{}", msg::timestamp(), counts.ratio(config.compression > 0)
        ));
    }
}

/// Receive a file. The source must already have accepted the request for it.
pub fn recv_file(config: &Config, session: &Session, pools: &RecvPools, item: &Incoming) -> Res<()> {
    let clock = Instant::now();
    if config.very_verbose || config.progress > 0 {
        if config.append {
            say("RecvFile", format_args!("Appending to {} at offset {}", item.path.display(), item.start));
        } else {
            say("RecvFile", format_args!("Creating {}", item.path.display()));
        }
    }
    let temporary = config.realtime.as_ref().is_some_and(|realtime| realtime.temporary) && item.fs == Fs::Unix;
    let path: PathBuf = if temporary {
        let mut name = item.path.as_os_str().to_owned();
        name.push("_tmp");
        name.into()
    } else {
        item.path.into()
    };
    // Nothing was created if this fails, so there is nothing to clean up.
    let output = open(config, item, &path)?;
    let stop = Stop::new(&session.links);
    let result = transfer(config, session, pools, item, &path, output, &stop, clock);
    let result = result.and_then(|()| {
        if item.fs == Fs::Unix && config.size_is_known() {
            check_size(item, &path)?;
        }
        if temporary {
            if let Err(error) = fs::rename(&path, item.path) {
                return io_fail(&error, "RecvFile", format_args!("renaming {}", path.display()));
            }
        }
        Ok(())
    });
    if result.is_err() && !config.keep && !config.truncate_only {
        let _ = item.fs.remove(&path);
    }
    result
}

fn check_size(item: &Incoming, path: &Path) -> Res<()> {
    let size = match fs::metadata(path) {
        Ok(data) => Info::new(&data).size,
        Err(error) => return io_fail(&error, "RecvFile", format_args!("finding {}", path.display())),
    };
    if size == item.size {
        return Ok(());
    }
    let amount = if size < item.size { "Not all" } else { "Too much" };
    fail(29, "RecvFile", format_args!("{amount} data was transferred for {}", path.display()))
}

#[allow(clippy::too_many_arguments)]
fn transfer(
    config: &Config, session: &Session, pools: &RecvPools, item: &Incoming, path: &Path, output: Output,
    stop: &Stop, clock: Instant,
) -> Res<()> {
    let streams = session.links.len();
    let depth = streams * 3 + config.extra_buffers as usize;
    let checks = config.checks.as_ref();
    let hashing = checks.filter(|checks| checks.sink);
    let link_check = checks.filter(|checks| checks.link).map(|checks| checks.kind);
    let packed = config.compression > 0;

    let wire = Queue::new(depth, streams, stop);
    let unpacked = Queue::new(depth, 1, stop);
    let hashed = Queue::new(depth, 1, stop);
    let sent_sum = Mutex::new(None);
    let own_sum = Mutex::new(None);
    let order_stats = Mutex::new((0, 0));
    let counts = Counts::default();

    let mut writer = Writer { output, name: path, aligned: false, padded: false, size: item.size };
    if let (true, Output::File(file)) = (config.direct_sink, &writer.output) {
        match sys::set_direct(file, true) {
            Ok(aligned) => writer.aligned = aligned,
            Err(error) => debug!("direct output refused: {error}"),
        }
    }

    thread::scope(|scope| {
        let (finished, done) = channel::<()>();
        if config.progress > 0 {
            let counts = &counts;
            scope.spawn(move || report_progress(config, item.size, item.start.max(0) as u64, counts, &done));
        }
        for stream in &session.links {
            scope.spawn(|| stop.guard(|| link::receive(stream, &wire, &pools.wire, link_check, &sent_sum, stop)));
        }
        if packed {
            scope.spawn(|| stop.guard(|| {
                *order_stats.lock().unwrap() = decompress(&wire, item.start, pools, &unpacked, &counts)?;
                unpacked.close();
                Ok(())
            }));
        }
        let (plain, pool) = if packed { (&unpacked, &pools.plain) } else { (&wire, &pools.wire) };
        let in_order = config.order && !packed;
        if let Some(checks) = hashing {
            let (hashed, own_sum, order_stats) = (&hashed, &own_sum, &order_stats);
            scope.spawn(move || stop.guard(|| {
                let mut input = Reader::new(plain, in_order, item.start);
                // Running sums cover blocks as read, which compression replaces.
                let sum = checksum(checks, checks.running && !packed, path, &mut input, hashed)?;
                *own_sum.lock().unwrap() = Some(sum);
                if in_order {
                    *order_stats.lock().unwrap() = (input.reorders, input.most_held);
                }
                hashed.close();
                Ok(())
            }));
        }
        stop.guard(|| {
            let source = if hashing.is_some() { &hashed } else { plain };
            let mut input = Reader::new(source, in_order && hashing.is_none(), item.start);
            while let Some(mut block) = input.next()? {
                writer.write(&mut block)?;
                counts.written.fetch_add(block.length as i64, Ordering::Relaxed);
                pool.give(block.buffer);
            }
            if input.reorders > 0 {
                *order_stats.lock().unwrap() = (input.reorders, input.most_held);
            }
            writer.finish(config)
        });
        drop(finished);
    });
    stop.result()?;

    if let Some(checks) = checks.filter(|checks| checks.print) {
        let sum = if checks.send() { sent_sum.into_inner() } else { own_sum.into_inner() };
        if let Some(sum) = sum.unwrap() {
            let mut line = format!("200 cks: {} ", hex(&sum[..checks.kind.size()])).into_bytes();
            line.extend(item.path.as_os_str().as_bytes());
            line.push(b'\n');
            let mut out = io::stdout().lock();
            if out.write_all(&line).and_then(|()| out.flush()).is_err() {
                return Err(Fail(link::PEER_GONE));
            }
        }
    }
    if config.verbose {
        let bytes = counts.written.load(Ordering::Relaxed);
        msg::line(format_args!(
            "File {} created; {bytes} bytes at {}{}", item.path.display(),
            msg::rate(bytes as f64, clock.elapsed().as_secs_f64()), counts.ratio(packed)
        ));
    }
    if config.very_verbose {
        let (reorders, most) = order_stats.into_inner().unwrap();
        msg::line(format_args!(
            "{} buffers used with {reorders} reorders; peaking at {most}.",
            pools.wire.idle() + pools.plain.idle()
        ));
    }
    Ok(())
}
