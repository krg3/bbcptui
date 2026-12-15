//! The source side of one file:
//! read -> (checksum) -> (compress) -> one thread per stream.

use std::fs::File;
use std::io::{self, IoSliceMut, Read, Seek, SeekFrom};
use std::sync::mpsc::{channel, RecvTimeoutError};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use flate2::{Compress, Compression, FlushCompress, Status};

use crate::checksum::{hex, Hasher};
use crate::config::{Checks, Config, Realtime};
use crate::debug;
use crate::flow::{Block, Pool, Queue, Stop, Window, ALIGNMENT};
use crate::fsys::{os_path, Fs};
use crate::link::{self, Ending};
use crate::msg::{fail, io_fail, say, Res};
use crate::program::Program;
use crate::session::Session;
use crate::sys;

pub struct Outgoing<'a> {
    pub path: &'a [u8],
    pub fs: Fs,
    pub kind: u8,
    /// Where an interrupted copy resumes.
    pub start: i64,
}

pub struct SendPools {
    /// Blocks as read, when they are compressed before sending.
    plain: Pool,
    wire: Pool,
}

impl SendPools {
    pub fn new(session: &Session) -> SendPools {
        SendPools { plain: Pool::new(session.block_size), wire: Pool::new(session.block_size) }
    }
}

struct Input<'a> {
    reader: Box<dyn Read + Send>,
    /// Set for a regular file, which has a known size.
    file: Option<File>,
    program: Option<Program>,
    tail: Option<Tail<'a>>,
    name: String,
}

impl<'a> Input<'a> {
    fn open(config: &'a Config, item: &Outgoing, block_size: usize) -> Res<Input<'a>> {
        let name = crate::msg::show(item.path);
        let endless = |reader, program| Input { reader, file: None, program, tail: None, name: name.clone() };
        if item.fs == Fs::Null {
            return Ok(endless(Box::new(io::repeat(0)), None));
        }
        if item.fs == Fs::Pipe && item.kind != b'p' {
            let mut program = Program::start(item.path, false)?;
            let output = program.child.stdout.take().expect("stdout is piped");
            return Ok(endless(Box::new(output), Some(program)));
        }
        let mut file = match File::open(os_path(item.path)) {
            Ok(file) => file,
            Err(error) => return io_fail(&error, "SendFile", format_args!("opening {name}")),
        };
        if item.fs == Fs::Pipe {
            return Ok(endless(Box::new(file), None));
        }
        let aligned = item.start % ALIGNMENT as i64 == 0 && block_size % ALIGNMENT == 0;
        if config.direct_source && aligned {
            if let Err(error) = sys::set_direct(&file, true) {
                debug!("direct input refused: {error}");
            }
        }
        sys::advise_sequential(&file);
        let reader = file.seek(SeekFrom::Start(item.start as u64)).and_then(|_| file.try_clone());
        let reader = match reader {
            Ok(reader) => reader,
            Err(error) => return io_fail(&error, "SendFile", format_args!("setting read offset for {name}")),
        };
        let tail = match &config.realtime {
            Some(options) => Some(Tail::new(options, config.streams, &file)?),
            None => None,
        };
        Ok(Input { reader: Box::new(reader), file: Some(file), program: None, tail, name })
    }

    /// Bytes to send after `offset`, or `None` to read until end of file.
    fn remaining(&mut self, offset: i64, wanted: i64) -> Res<Option<i64>> {
        let Some(file) = &self.file else { return Ok(None) };
        if let Some(tail) = &mut self.tail {
            return tail.wait(file, offset, wanted, &self.name);
        }
        match file.metadata() {
            Ok(data) => Ok(Some(data.len() as i64 - offset)),
            Err(error) => io_fail(&error, "Read", format_args!("stat {}", self.name)),
        }
    }

    fn read_all(&mut self, config: &Config, start: i64, pool: &Pool, output: &Queue) -> Res<i64> {
        let mut pace = Pace::new(config.rate_limit);
        let mut offset = start;
        let wanted = pool.size() as i64 * config.blocking;
        // A file that is growing without -R is sent up to its size right now.
        let mut limit = self.remaining(offset, wanted)?;
        if limit.is_some_and(|left| left < 0) {
            return fail(libc::ESPIPE, "Read", format_args!("{} is shorter than the data already copied", self.name));
        }
        while limit != Some(0) {
            let count = match limit {
                Some(left) => config.blocking.min((left as u64).div_ceil(pool.size() as u64) as i64),
                None => config.blocking,
            };
            let mut buffers: Vec<_> = (0..count).map(|_| pool.take()).collect();
            let asked = buffers.len() * pool.size();
            let read = {
                let mut slices: Vec<_> = buffers.iter_mut().map(|buffer| IoSliceMut::new(buffer)).collect();
                match fill(&mut self.reader, &mut slices) {
                    Ok(read) => read,
                    Err(error) => return io_fail(&error, "Read", format_args!("reading {}", self.name)),
                }
            };
            let usable = limit.map_or(read, |left| read.min(left as usize));
            let mut left = usable;
            for buffer in buffers {
                let length = left.min(buffer.len());
                if length == 0 {
                    pool.give(buffer);
                    continue;
                }
                output.push(Block::new(buffer, length, offset))?;
                offset += length as i64;
                left -= length;
            }
            if self.tail.is_some() {
                limit = self.remaining(offset, wanted)?;
            } else {
                limit = limit.map(|left| left - usable as i64);
            }
            if read < asked {
                if limit.is_some_and(|left| left > 0) && self.tail.is_none() {
                    return fail(libc::EIO, "Read", format_args!("{} became shorter during the copy", self.name));
                }
                if self.file.is_none() {
                    break;
                }
            }
            thread::sleep(pace.delay(usable));
        }
        // A program's exit code is only known once its output ends.
        self.reader = Box::new(io::empty());
        if let Some(program) = &mut self.program {
            program.finish()?;
        }
        debug!("read {} bytes of {}", offset - start, self.name);
        Ok(offset)
    }
}

fn fill(reader: &mut impl Read, mut slices: &mut [IoSliceMut]) -> io::Result<usize> {
    let mut total = 0;
    while !slices.is_empty() {
        match reader.read_vectored(slices) {
            Ok(0) => break,
            Ok(read) => {
                total += read;
                IoSliceMut::advance_slices(&mut slices, read);
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    Ok(total)
}

/// Holds reading to the rate given with `-x`.
pub struct Pace {
    rate: f64,
    due: Instant,
}

impl Pace {
    pub fn new(rate: i64) -> Pace {
        Pace { rate: rate as f64, due: Instant::now() }
    }

    /// How long to sleep after reading this much.
    pub fn delay(&mut self, bytes: usize) -> Duration {
        if self.rate == 0.0 {
            return Duration::ZERO;
        }
        let now = Instant::now();
        // Time lost to a stall is not made up with a burst.
        self.due = self.due.max(now) + Duration::from_secs_f64(bytes as f64 / self.rate);
        self.due - now
    }
}

/// Follows a file that another process is writing.
struct Tail<'a> {
    options: &'a Realtime,
    lock: File,
    growing: bool,
    streams: i64,
    last_size: i64,
    idle_since: Instant,
}

impl<'a> Tail<'a> {
    fn new(options: &'a Realtime, streams: usize, file: &File) -> Res<Tail<'a>> {
        let lock = match &options.lock_file {
            Some(path) => File::open(path),
            None => file.try_clone(),
        };
        match lock {
            Ok(lock) => Ok(Tail {
                options, lock, growing: true, streams: streams as i64, last_size: -1, idle_since: Instant::now(),
            }),
            Err(error) => io_fail(&error, "RTCopy", "opening lock file"),
        }
    }

    /// Wait until `wanted` bytes can be read at `offset`, or until the writer
    /// releases its lock, which makes the current size final.
    fn wait(&mut self, file: &File, offset: i64, wanted: i64, name: &str) -> Res<Option<i64>> {
        let size = |file: &File| match file.metadata() {
            Ok(data) => Ok(data.len() as i64),
            Err(error) => io_fail(&error, "RTCopy", format_args!("stat {name}")),
        };
        let wanted = if self.options.block_by_streams { wanted * self.streams } else { wanted };
        while self.growing {
            let current = size(file)?;
            if current - offset >= wanted {
                return Ok(Some(i64::MAX));
            }
            match sys::try_read_lock(&self.lock) {
                Ok(true) => {
                    self.growing = false;
                    if self.options.verify && size(&self.lock)? == 0 {
                        return fail(libc::EPERM, "RTCopy", format_args!("The writer cancelled the copy of {name}"));
                    }
                    break;
                }
                Ok(false) => {}
                Err(error) => return io_fail(&error, "RTCopy", format_args!("locking {name}")),
            }
            if current != self.last_size {
                self.last_size = current;
                self.idle_since = Instant::now();
            } else if self.options.idle_limit > 0 && self.idle_since.elapsed().as_secs() >= self.options.idle_limit {
                return fail(libc::ETIMEDOUT, "RTCopy", format_args!("{name} stopped growing"));
            }
            thread::sleep(Duration::from_secs(self.options.check_seconds));
        }
        Ok(Some((size(file)? - offset).max(0)))
    }
}

fn checksum(checks: &Checks, start: i64, name: &str, input: &Queue, output: &Queue, ending: &Mutex<Ending>) -> Res<()> {
    let mut hasher = Hasher::new(checks.kind);
    while let Some(mut block) = input.pop()? {
        hasher.update(block.data());
        if checks.running {
            block.sum = hasher.running();
        }
        output.push(block)?;
    }
    let sum = hasher.finish();
    let found = &sum[..checks.kind.size()];
    if let Some(expect) = checks.expect.as_ref().filter(|expect| start == 0 && expect.as_slice() != found) {
        return fail(libc::EILSEQ, "Read", format_args!(
            "{name} source checksum {} does not match {}", hex(expect), hex(found)
        ));
    }
    if checks.send() {
        ending.lock().unwrap().sum = Some(sum);
    }
    Ok(())
}

fn compress(level: u32, input: &Queue, pools: &SendPools, output: &Queue) -> Res<i64> {
    let mut stream = Compress::new(Compression::new(level), true);
    let mut packed = pools.wire.take();
    let (mut used, mut offset) = (0, 0);
    let mut run = |data: &[u8], flush: FlushCompress| -> Res<()> {
        let mut at = 0;
        loop {
            let (read, written) = (stream.total_in(), stream.total_out());
            let status = match stream.compress(&data[at..], &mut packed[used..], flush) {
                Ok(status) => status,
                Err(error) => return fail(libc::EIO, "Zlib", format_args!("{error} performing compression")),
            };
            at += (stream.total_in() - read) as usize;
            used += (stream.total_out() - written) as usize;
            let last = status == Status::StreamEnd;
            if used == packed.len() || (last && used > 0) {
                let full = std::mem::replace(&mut packed, pools.wire.take());
                output.push(Block::new(full, used, offset))?;
                offset += used as i64;
                used = 0;
            }
            if last || (matches!(flush, FlushCompress::None) && at == data.len()) {
                return Ok(());
            }
        }
    };
    let mut empty = true;
    while let Some(block) = input.pop()? {
        empty = false;
        run(block.data(), FlushCompress::None)?;
        pools.plain.give(block.buffer);
    }
    // An empty file is sent as no data at all, without even a zlib header.
    if !empty {
        run(&[], FlushCompress::Finish)?;
    }
    Ok(offset)
}

pub fn send_file(config: &Config, session: &Session, pools: &SendPools, item: &Outgoing) -> Res<()> {
    let mut input = Input::open(config, item, session.block_size)?;
    let name = input.name.clone();
    let streams = session.links.len();
    let stop = Stop::new(&session.links);
    let depth = streams.max(config.blocking as usize) * 3;
    let checks = config.checks.as_ref();
    let hashing = checks.filter(|checks| checks.source);
    let packing = config.compression > 0;

    let wire = Queue::new(depth, 1, &stop);
    let to_pack = Queue::new(depth, 1, &stop);
    let to_hash = Queue::new(depth, 1, &stop);
    let ending = Mutex::new(Ending::default());
    let window = (config.order && streams > 1).then(|| Window::new(streams as u64 * 4, &stop));
    let link_check = checks.filter(|checks| checks.link).map(|checks| checks.kind);

    thread::scope(|scope| {
        let (finished, deadline) = channel::<()>();
        if config.time_limit > 0 {
            let (stop, limit) = (&stop, Duration::from_secs(config.time_limit));
            scope.spawn(move || if deadline.recv_timeout(limit) == Err(RecvTimeoutError::Timeout) {
                stop.guard(|| fail(libc::ETIMEDOUT, "Limit", "Time limit exceeded"));
            });
        }
        let mut sending = Vec::new();
        for stream in &session.links {
            sending.push(scope.spawn(|| stop.guard(|| {
                let pool = if packing { &pools.wire } else { &pools.plain };
                link::send(stream, &wire, pool, window.as_ref(), link_check, &ending, &stop)
            })));
        }
        if packing {
            scope.spawn(|| stop.guard(|| {
                let offset = compress(config.compression as u32, &to_pack, pools, &wire)?;
                ending.lock().unwrap().offset = offset;
                wire.close();
                Ok(())
            }));
        }
        let after_hash = if packing { &to_pack } else { &wire };
        if let Some(checks) = hashing {
            let (name, to_hash, ending, stop) = (&name, &to_hash, &ending, &stop);
            scope.spawn(move || stop.guard(|| {
                checksum(checks, item.start, name, to_hash, after_hash, ending)?;
                after_hash.close();
                Ok(())
            }));
        }
        let first = if hashing.is_some() { &to_hash } else { after_hash };
        stop.guard(|| {
            let offset = input.read_all(config, item.start, &pools.plain, first)?;
            ending.lock().unwrap().offset = offset;
            first.close();
            Ok(())
        });
        for thread in sending {
            let _ = thread.join();
        }
        drop(finished);
    });
    if let Err(failure) = stop.result() {
        say_if_tracing(&name, failure.0);
        return Err(failure);
    }
    Ok(())
}

fn say_if_tracing(name: &str, code: i32) {
    if crate::msg::tracing() {
        say("SendFile", format_args!("sending {name} ended with {code}"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pacing_holds_the_rate() {
        let start = Instant::now();
        let mut pace = Pace::new(1_000_000);
        for _ in 0..5 {
            thread::sleep(pace.delay(20_000));
        }
        assert!(start.elapsed() >= Duration::from_millis(99));
        assert_eq!(Pace::new(0).delay(usize::MAX), Duration::ZERO);
    }

    #[test]
    fn short_reads_are_joined() {
        let mut reader = io::Cursor::new(b"abc".to_vec()).chain(io::Cursor::new(b"defg".to_vec()));
        let (mut first, mut second) = ([0; 4], [0; 4]);
        let mut slices = [IoSliceMut::new(&mut first), IoSliceMut::new(&mut second)];
        assert_eq!(fill(&mut reader, &mut slices).unwrap(), 7);
        assert_eq!((&first, &second), (b"abcd", b"efg\0"));
    }
}
