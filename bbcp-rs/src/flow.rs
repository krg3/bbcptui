//! Plumbing between the threads that move one file: buffers, bounded queues,
//! and a shared stop flag.

use std::alloc::{alloc_zeroed, dealloc, handle_alloc_error, Layout};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::net::{Shutdown, TcpStream};
use std::ops::{Deref, DerefMut};
use std::ptr::NonNull;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Condvar, Mutex};
use std::time::Duration;

use crate::checksum::Sum;
use crate::msg::{fail, Fail, Res};

pub const ALIGNMENT: usize = 4096;

/// How long a waiting thread can take to notice that the copy has stopped.
const RECHECK: Duration = Duration::from_millis(50);

/// Memory aligned for direct I/O.
pub struct Buffer {
    start: NonNull<u8>,
    layout: Layout,
}

// SAFETY: a Buffer is the only owner of its allocation.
unsafe impl Send for Buffer {}

impl Buffer {
    fn new(size: usize) -> Buffer {
        let layout = Layout::from_size_align(size.max(1), ALIGNMENT).expect("buffer size is bounded by -B and -w");
        // SAFETY: the layout has a non-zero size.
        let start = unsafe { alloc_zeroed(layout) };
        let Some(start) = NonNull::new(start) else { handle_alloc_error(layout) };
        Buffer { start, layout }
    }
}

impl Deref for Buffer {
    type Target = [u8];
    fn deref(&self) -> &[u8] {
        // SAFETY: the allocation is initialized and has exactly this size.
        unsafe { std::slice::from_raw_parts(self.start.as_ptr(), self.layout.size()) }
    }
}

impl DerefMut for Buffer {
    fn deref_mut(&mut self) -> &mut [u8] {
        // SAFETY: as above, and the borrow is exclusive.
        unsafe { std::slice::from_raw_parts_mut(self.start.as_ptr(), self.layout.size()) }
    }
}

impl Drop for Buffer {
    fn drop(&mut self) {
        // SAFETY: allocated in `new` with the same layout.
        unsafe { dealloc(self.start.as_ptr(), self.layout) }
    }
}

/// Buffers of one size, reused across files. The queues limit how many exist.
pub struct Pool {
    size: usize,
    free: Mutex<Vec<Buffer>>,
}

impl Pool {
    pub fn new(size: usize) -> Pool {
        Pool { size, free: Mutex::new(Vec::new()) }
    }

    pub fn size(&self) -> usize {
        self.size
    }

    pub fn take(&self) -> Buffer {
        let reused = self.free.lock().unwrap().pop();
        reused.unwrap_or_else(|| Buffer::new(self.size))
    }

    pub fn give(&self, buffer: Buffer) {
        self.free.lock().unwrap().push(buffer);
    }

    /// Buffers allocated and now idle, for the `-V` report.
    pub fn idle(&self) -> usize {
        self.free.lock().unwrap().len()
    }
}

pub struct Block {
    pub buffer: Buffer,
    pub length: usize,
    pub offset: i64,
    /// Running checksum of the file up to the end of this block.
    pub sum: Sum,
}

impl Block {
    pub fn new(buffer: Buffer, length: usize, offset: i64) -> Block {
        Block { buffer, length, offset, sum: [0; 16] }
    }

    pub fn data(&self) -> &[u8] {
        &self.buffer[..self.length]
    }
}

/// Ends every thread working on a file after the first failure.
pub struct Stop<'a> {
    stopped: AtomicBool,
    first: Mutex<Option<Fail>>,
    links: &'a [TcpStream],
}

impl<'a> Stop<'a> {
    pub fn new(links: &'a [TcpStream]) -> Stop<'a> {
        Stop { stopped: AtomicBool::new(false), first: Mutex::new(None), links }
    }

    /// Record a failure. Closing the links wakes threads that are blocked on
    /// them here and at the other end. Any failure ends the whole session.
    pub fn trip(&self, failure: Fail) {
        self.first.lock().unwrap().get_or_insert(failure);
        if !self.stopped.swap(true, Ordering::SeqCst) {
            for link in self.links {
                let _ = link.shutdown(Shutdown::Both);
            }
        }
    }

    pub fn is_set(&self) -> bool {
        self.stopped.load(Ordering::SeqCst)
    }

    pub fn check(&self) -> Res<()> {
        // The reason was reported by the thread that called `trip`.
        if self.is_set() { Err(Fail(libc::ECANCELED)) } else { Ok(()) }
    }

    /// Run one stage of the copy and stop the others if it fails.
    pub fn guard(&self, stage: impl FnOnce() -> Res<()>) {
        if let Err(failure) = stage() {
            self.trip(failure);
        }
    }

    pub fn result(&self) -> Res<()> {
        match *self.first.lock().unwrap() {
            Some(failure) => Err(failure),
            None => Ok(()),
        }
    }
}

struct Pending {
    blocks: VecDeque<Block>,
    producers: usize,
}

/// A bounded queue that closes when all its producers have finished.
pub struct Queue<'a> {
    pending: Mutex<Pending>,
    filled: Condvar,
    drained: Condvar,
    limit: usize,
    stop: &'a Stop<'a>,
}

impl<'a> Queue<'a> {
    pub fn new(limit: usize, producers: usize, stop: &'a Stop<'a>) -> Queue<'a> {
        Queue {
            pending: Mutex::new(Pending { blocks: VecDeque::new(), producers }),
            filled: Condvar::new(),
            drained: Condvar::new(),
            limit,
            stop,
        }
    }

    pub fn push(&self, block: Block) -> Res<()> {
        let mut pending = self.pending.lock().unwrap();
        while pending.blocks.len() >= self.limit {
            self.stop.check()?;
            pending = self.drained.wait_timeout(pending, RECHECK).unwrap().0;
        }
        self.stop.check()?;
        pending.blocks.push_back(block);
        drop(pending);
        self.filled.notify_one();
        Ok(())
    }

    /// Take the next block, or `None` once the queue is closed and empty.
    pub fn pop(&self) -> Res<Option<Block>> {
        let mut pending = self.pending.lock().unwrap();
        loop {
            self.stop.check()?;
            if let Some(block) = pending.blocks.pop_front() {
                drop(pending);
                self.drained.notify_one();
                return Ok(Some(block));
            }
            if pending.producers == 0 {
                return Ok(None);
            }
            pending = self.filled.wait_timeout(pending, RECHECK).unwrap().0;
        }
    }

    /// Mark one producer as finished.
    pub fn close(&self) {
        self.pending.lock().unwrap().producers -= 1;
        self.filled.notify_all();
    }
}

/// Limits how far fast links can run ahead of a slow one, because a sink that
/// writes in order has to hold everything after the missing block.
pub struct Window<'a> {
    turns: Mutex<(u64, BTreeSet<u64>)>,
    finished: Condvar,
    size: u64,
    stop: &'a Stop<'a>,
}

impl<'a> Window<'a> {
    pub fn new(size: u64, stop: &'a Stop<'a>) -> Window<'a> {
        Window { turns: Mutex::new((0, BTreeSet::new())), finished: Condvar::new(), size, stop }
    }

    pub fn enter(&self) -> Res<u64> {
        let mut turns = self.turns.lock().unwrap();
        while turns.1.first().is_some_and(|oldest| turns.0 - oldest >= self.size) {
            self.stop.check()?;
            turns = self.finished.wait_timeout(turns, RECHECK).unwrap().0;
        }
        let turn = turns.0;
        turns.0 += 1;
        turns.1.insert(turn);
        Ok(turn)
    }

    pub fn leave(&self, turn: u64) {
        self.turns.lock().unwrap().1.remove(&turn);
        self.finished.notify_all();
    }
}

/// Takes blocks from a queue, in file order if asked.
pub struct Reader<'a> {
    queue: &'a Queue<'a>,
    in_order: bool,
    next: i64,
    held: BTreeMap<i64, Block>,
    pub reorders: usize,
    pub most_held: usize,
}

impl<'a> Reader<'a> {
    pub fn new(queue: &'a Queue<'a>, in_order: bool, start: i64) -> Reader<'a> {
        Reader { queue, in_order, next: start, held: BTreeMap::new(), reorders: 0, most_held: 0 }
    }

    pub fn next(&mut self) -> Res<Option<Block>> {
        if !self.in_order {
            return self.queue.pop();
        }
        loop {
            if let Some(block) = self.held.remove(&self.next) {
                self.next += block.length as i64;
                return Ok(Some(block));
            }
            match self.queue.pop()? {
                Some(block) if block.offset < self.next || self.held.contains_key(&block.offset) => {
                    return fail(libc::ESPIPE, "Write", format_args!("Received data twice at offset {}", block.offset));
                }
                Some(block) => {
                    if block.offset != self.next {
                        self.reorders += 1;
                        self.most_held = self.most_held.max(self.held.len() + 1);
                    }
                    self.held.insert(block.offset, block);
                }
                None if self.held.is_empty() => return Ok(None),
                None => return fail(libc::ESPIPE, "Write", format_args!("Missing data at offset {}", self.next)),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn block(pool: &Pool, offset: i64) -> Block {
        Block::new(pool.take(), 10, offset)
    }

    #[test]
    fn buffers_are_aligned_and_reused() {
        let pool = Pool::new(10000);
        let mut buffer = pool.take();
        assert_eq!(buffer.as_ptr() as usize % ALIGNMENT, 0);
        buffer[9999] = 7;
        pool.give(buffer);
        assert_eq!(pool.take()[9999], 7);
        assert_eq!(pool.idle(), 0);
    }

    #[test]
    fn blocks_are_put_in_order() {
        let (pool, stop) = (Pool::new(10), Stop::new(&[]));
        let queue = Queue::new(9, 2, &stop);
        for offset in [20, 0, 30, 10] {
            queue.push(block(&pool, offset)).unwrap();
        }
        queue.close();
        queue.close();
        let mut reader = Reader::new(&queue, true, 0);
        let mut seen = Vec::new();
        while let Some(block) = reader.next().unwrap() {
            seen.push(block.offset);
        }
        assert_eq!(seen, [0, 10, 20, 30]);
        assert_eq!((reader.reorders, reader.most_held), (2, 2));
    }

    #[test]
    fn gaps_and_repeats_are_errors() {
        for offsets in [[0, 20], [0, 0]] {
            let (pool, stop) = (Pool::new(10), Stop::new(&[]));
            let queue = Queue::new(9, 1, &stop);
            for offset in offsets {
                queue.push(block(&pool, offset)).unwrap();
            }
            queue.close();
            let mut reader = Reader::new(&queue, true, 0);
            assert!(reader.next().is_ok());
            assert!(reader.next().is_err());
        }
    }

    #[test]
    fn stopping_wakes_waiting_threads() {
        let (pool, stop) = (Pool::new(10), Stop::new(&[]));
        let (full, empty) = (Queue::new(1, 1, &stop), Queue::new(1, 1, &stop));
        full.push(block(&pool, 0)).unwrap();
        let window = Window::new(1, &stop);
        window.enter().unwrap();
        std::thread::scope(|scope| {
            let waiting = [
                scope.spawn(|| full.push(block(&pool, 10)).is_err()),
                scope.spawn(|| empty.pop().is_err()),
                scope.spawn(|| window.enter().is_err()),
            ];
            stop.trip(Fail(5));
            stop.trip(Fail(6));
            assert!(waiting.into_iter().all(|thread| thread.join().unwrap()));
        });
        assert_eq!(stop.result(), Err(Fail(5)));
    }

    #[test]
    fn the_window_waits_for_the_oldest_turn() {
        let stop = Stop::new(&[]);
        let window = Window::new(2, &stop);
        let (first, second) = (window.enter().unwrap(), window.enter().unwrap());
        window.leave(second);
        std::thread::scope(|scope| {
            let next = scope.spawn(|| window.enter().unwrap());
            std::thread::sleep(Duration::from_millis(20));
            assert!(!next.is_finished());
            window.leave(first);
            assert_eq!(next.join().unwrap(), 2);
        });
    }
}
