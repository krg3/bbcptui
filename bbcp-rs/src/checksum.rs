//! The checksums selectable with `-E`.

use md5::{Digest, Md5};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    A32,
    C32,
    C32z,
    C32c,
    Md5,
}

/// Checksum bytes in wire order, padded with zeros to the header field size.
pub type Sum = [u8; 16];

impl Kind {
    pub fn parse(name: &[u8]) -> Option<Kind> {
        Some(match name {
            b"a32" => Kind::A32,
            b"c32" => Kind::C32,
            b"c32z" => Kind::C32z,
            b"c32c" => Kind::C32c,
            b"md5" => Kind::Md5,
            _ => return None,
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Kind::A32 => "a32",
            Kind::C32 => "c32",
            Kind::C32z => "c32z",
            Kind::C32c => "c32c",
            Kind::Md5 => "md5",
        }
    }

    pub fn size(self) -> usize {
        if self == Kind::Md5 { 16 } else { 4 }
    }

    pub fn of(self, data: &[u8]) -> Sum {
        let mut hasher = Hasher::new(self);
        hasher.update(data);
        hasher.finish()
    }
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

pub fn unhex(text: &[u8]) -> Option<Vec<u8>> {
    if text.len() % 2 != 0 {
        return None;
    }
    text.chunks(2)
        .map(|pair| {
            let digit = |c: u8| (c as char).to_digit(16);
            Some((digit(pair[0])? * 16 + digit(pair[1])?) as u8)
        })
        .collect()
}

enum State {
    A32(simd_adler32::Adler32),
    C32 { crc: u32, length: u64 },
    C32z(crc32fast::Hasher),
    C32c(u32),
    Md5(Md5),
}

pub struct Hasher {
    state: State,
    /// Set by the first call to `running`.
    latched: bool,
}

impl Hasher {
    pub fn new(kind: Kind) -> Hasher {
        let state = match kind {
            Kind::A32 => State::A32(simd_adler32::Adler32::new()),
            Kind::C32 => State::C32 { crc: 0, length: 0 },
            Kind::C32z => State::C32z(crc32fast::Hasher::new()),
            Kind::C32c => State::C32c(0),
            Kind::Md5 => State::Md5(Md5::new()),
        };
        Hasher { state, latched: false }
    }

    pub fn update(&mut self, data: &[u8]) {
        match &mut self.state {
            State::A32(adler) => adler.write(data),
            State::C32 { crc, length } => {
                *crc = cksum(*crc, data);
                *length += data.len() as u64;
            }
            State::C32z(hasher) => hasher.update(data),
            State::C32c(crc) => *crc = crc32c::crc32c_append(*crc, data),
            State::Md5(hasher) => hasher.update(data),
        }
    }

    pub fn finish(&self) -> Sum {
        match &self.state {
            State::A32(adler) => short(adler.finish().to_be_bytes()),
            State::C32 { crc, length } => {
                // POSIX cksum appends the length, least significant byte first.
                let bytes = length.to_le_bytes();
                let used = bytes.iter().rposition(|&b| b != 0).map_or(0, |last| last + 1);
                short((!cksum(*crc, &bytes[..used])).to_be_bytes())
            }
            State::C32z(hasher) => short(hasher.clone().finalize().to_be_bytes()),
            State::C32c(crc) => short(crc.to_be_bytes()),
            State::Md5(hasher) => hasher.clone().finalize().into(),
        }
    }

    /// The running value sent with each block when `-e` is combined with `-E type=`.
    ///
    /// bbcp 17.12 finalizes c32 and c32c only on the first call. Later calls
    /// return the raw register in host order, so peers expect those bytes.
    pub fn running(&mut self) -> Sum {
        let raw = match &self.state {
            State::C32 { crc, .. } => Some(*crc),
            State::C32c(crc) => Some(!*crc),
            _ => None,
        };
        match raw {
            Some(register) if self.latched => short(register.to_le_bytes()),
            _ => {
                self.latched = true;
                self.finish()
            }
        }
    }
}

fn short(bytes: [u8; 4]) -> Sum {
    let mut sum = [0; 16];
    sum[..4].copy_from_slice(&bytes);
    sum
}

const CKSUM_TABLE: [u32; 256] = {
    let mut table = [0u32; 256];
    let mut index = 0;
    while index < 256 {
        let mut crc = (index as u32) << 24;
        let mut bit = 0;
        while bit < 8 {
            crc = if crc & 0x8000_0000 != 0 { (crc << 1) ^ 0x04c1_1db7 } else { crc << 1 };
            bit += 1;
        }
        table[index] = crc;
        index += 1;
    }
    table
};

fn cksum(crc: u32, data: &[u8]) -> u32 {
    data.iter().fold(crc, |crc, &byte| (crc << 8) ^ CKSUM_TABLE[((crc >> 24) as u8 ^ byte) as usize])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(kind: Kind, data: &[u8]) -> String {
        hex(&kind.of(data)[..kind.size()])
    }

    #[test]
    fn known_values() {
        let data = b"123456789";
        assert_eq!(text(Kind::A32, data), "091e01de");
        assert_eq!(text(Kind::C32, data), format!("{:08x}", 930766865u32));
        assert_eq!(text(Kind::C32z, data), "cbf43926");
        assert_eq!(text(Kind::C32c, data), "e3069283");
        assert_eq!(text(Kind::Md5, data), "25f9e794323b453885f5181f1b624d0b");
    }

    #[test]
    fn running_matches_the_original_latch() {
        let mut hasher = Hasher::new(Kind::C32c);
        hasher.update(b"12345");
        assert_eq!(hasher.running(), Kind::C32c.of(b"12345"));
        hasher.update(b"6789");
        assert_eq!(hasher.running()[..4], (!0xe306_9283u32).to_le_bytes());
        assert_eq!(hasher.finish(), Kind::C32c.of(b"123456789"));

        let mut hasher = Hasher::new(Kind::Md5);
        hasher.update(b"12345");
        hasher.running();
        hasher.update(b"6789");
        assert_eq!(hasher.running(), Kind::Md5.of(b"123456789"));
    }

    #[test]
    fn hex_round_trip() {
        assert_eq!(unhex(b"00fFa1"), Some(vec![0, 255, 161]));
        assert_eq!(unhex(b"0"), None);
        assert_eq!(unhex(b"zz"), None);
        assert_eq!(hex(&[0, 255, 161]), "00ffa1");
    }
}
