//! bbcp's option syntax, which differs from POSIX getopt in two ways: a value
//! is always the next word (`-s 4`, never `-s4`), and values cannot start
//! with a dash.

#[derive(Clone, Copy, PartialEq)]
enum Value {
    None,
    Optional,
    Required,
}

/// Option letters in bbcp's notation: `:` needs a value, `.` may have one.
const OPTIONS: &[u8] = b"-a.AB:b:C:c.d:DeE:fFghi:I:kKl:L:m:nN:oOp\
    P:q:rR.s:S:t:T:u:U:vVw:W:x:X:y:zZ:4.~@:$#+^<>=:";
/// Options that only appear between bbcp processes or in a configuration file.
const AGENT_OPTIONS: &[u8] = b"MH:Y:";

/// Long name, shortest accepted prefix, and the equivalent letter. Later
/// entries win when a prefix is ambiguous.
const LONG: &[(&str, usize, u8)] = &[
    ("append", 1, b'a'), ("buffers", 1, b'b'), ("buffsz", 6, b'B'), ("compress", 1, b'c'),
    ("config", 6, b'C'), ("dirbase", 3, b'd'), ("debug", 5, b'D'), ("checksum", 5, b'E'),
    ("force", 1, b'f'), ("nofschk", 4, b'F'), ("gross", 1, b'g'), ("help", 1, b'h'),
    ("idfile", 1, b'i'), ("infiles", 2, b'I'), ("ipv4", 4, b'4'), ("keep", 1, b'k'),
    ("license", 7, b'$'), ("links", 4, b'@'), ("logfile", 1, b'l'), ("mkdir", 3, b'A'),
    ("mode", 1, b'm'), ("nodns", 1, b'n'), ("pipe", 4, b'N'), ("order", 1, b'o'),
    ("omit", 4, b'O'), ("omit-ed", 7, b'^'), ("omit-ie", 7, b'<'), ("omit-oe", 7, b'>'),
    ("omit-dups", 9, b'O'), ("omit-emptydirs", 11, b'^'), ("omit-inerrs", 11, b'<'),
    ("omit-outerrs", 12, b'>'), ("preserve", 1, b'p'), ("progress", 4, b'P'), ("protocol", 5, b'X'),
    ("ptime", 2, b'~'), ("qos", 3, b'q'), ("readable", 4, b'+'), ("realtime", 4, b'R'),
    ("recursive", 1, b'r'), ("streams", 1, b's'), ("symlinks", 7, b'@'),
    ("timelimit", 1, b't'), ("verbose", 1, b'v'), ("vverbose", 2, b'V'),
    ("version", 7, b'#'), ("unbuffered", 1, b'u'), ("windowsz", 1, b'w'),
    ("xfrrate", 1, b'x'), ("sync", 4, b'y'), ("reverse", 3, b'z'), ("port", 4, b'Z'), ("path", 4, b'='),
];

pub struct Getopt<'a> {
    words: &'a [Vec<u8>],
    next: usize,
    /// Letters left in a group such as `-rv`.
    group: &'a [u8],
    agent: bool,
}

type Found<'a> = Option<(u8, Option<&'a [u8]>)>;

impl<'a> Getopt<'a> {
    pub fn new(words: &'a [Vec<u8>], agent: bool) -> Self {
        Getopt { words, next: 0, group: &[], agent }
    }

    /// The words after the options.
    pub fn rest(&self) -> &'a [Vec<u8>] {
        &self.words[self.next..]
    }

    fn value_kind(&self, letter: u8) -> Option<Value> {
        let find = |options: &[u8]| {
            let at = options.iter().position(|&c| c == letter && c != b':' && c != b'.')?;
            Some(match options.get(at + 1) {
                Some(b':') => Value::Required,
                Some(b'.') => Value::Optional,
                _ => Value::None,
            })
        };
        find(OPTIONS).or_else(|| if self.agent { find(AGENT_OPTIONS) } else { None })
    }

    /// Return the next option and its value, `None` at the end, or a message.
    pub fn option(&mut self) -> Result<Found<'a>, String> {
        if self.group.is_empty() {
            match self.words.get(self.next) {
                Some(word) if word.first() == Some(&b'-') => self.group = &word[1..],
                _ => return Ok(None),
            }
            self.next += 1;
            if self.group.is_empty() {
                return Err("Option letter missing after '-'.".into());
            }
        }
        let (letter, shown);
        if self.group.len() > 2 && self.group[0] == b'-' {
            let name = std::mem::take(&mut self.group);
            shown = String::from_utf8_lossy(name).into_owned();
            letter = LONG.iter().rev()
                .find(|(long, least, _)| name.len() > *least && long.as_bytes().starts_with(&name[1..]))
                .map(|&(_, _, letter)| letter)
                .ok_or_else(|| format!("Invalid option, '-{shown}'."))?;
        } else {
            letter = self.group[0];
            shown = (letter as char).to_string();
            self.group = &self.group[1..];
        }
        let kind = self.value_kind(letter).ok_or_else(|| format!("Invalid option, '-{shown}'."))?;
        if kind == Value::None {
            return Ok(Some((letter, None)));
        }
        let value = self.words.get(self.next)
            .map(Vec::as_slice)
            .filter(|word| !word.is_empty() && word[0] != b'-');
        if value.is_some() {
            self.next += 1;
        } else if kind == Value::Required {
            return Err(format!("Value not specified for '-{shown}'."));
        }
        Ok(Some((letter, value)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(text: &str, agent: bool) -> Result<(String, Vec<String>), String> {
        let words: Vec<Vec<u8>> = text.split(' ').map(|word| word.as_bytes().to_vec()).collect();
        let mut options = Getopt::new(&words, agent);
        let mut found = String::new();
        while let Some((letter, value)) = options.option()? {
            found.push(letter as char);
            if let Some(value) = value {
                found += &format!("({})", String::from_utf8_lossy(value));
            }
        }
        let rest = options.rest().iter().map(|word| String::from_utf8_lossy(word).into_owned()).collect();
        Ok((found, rest))
    }

    #[test]
    fn short_options() {
        let (found, rest) = parse("-rv -s 8 -P 2 src dst", false).unwrap();
        assert_eq!((found.as_str(), rest.len()), ("rvs(8)P(2)", 2));
        assert_eq!(parse("-vP 2 a", false).unwrap().0, "vP(2)");
    }

    #[test]
    fn optional_values() {
        assert_eq!(parse("-c -v a b", false).unwrap().0, "cv");
        assert_eq!(parse("-c 3 a b", false).unwrap().0, "c(3)");
        assert_eq!(parse("-c -- a b", false).unwrap(), ("c-".into(), vec!["a".into(), "b".into()]));
    }

    #[test]
    fn long_options() {
        assert_eq!(parse("--recursive --streams 4 --omit --omit-emptydirs a", false).unwrap().0, "rs(4)O^");
        assert_eq!(parse("--vverbose --verb --version", false).unwrap().0, "Vv#");
        assert!(parse("--bogus", false).is_err());
    }

    #[test]
    fn errors() {
        assert_eq!(parse("-s", false).unwrap_err(), "Value not specified for '-s'.");
        assert_eq!(parse("-s -v", false).unwrap_err(), "Value not specified for '-s'.");
        assert!(parse("-", false).is_err());
        assert!(parse("-H host:1", false).is_err());
        assert_eq!(parse("-H host:1 -M", true).unwrap().0, "H(host:1)M");
    }
}
