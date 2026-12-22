//! Byte-level pre-scanner in front of the csv reader (plan §3.7, F008/F011/F013).
//!
//! It follows CSV quoting itself, so it knows where each RECORD ends (a newline inside a
//! quoted field does not end it) and can stop reading:
//!   * F013: a record (header included) grows past the byte limit -> stop BEFORE the csv
//!     reader buffers it. NEDEN: the csv crate grows its record buffer to fit any record,
//!     so an 8 MiB quoted multi-line record would otherwise be loaded whole.
//!   * F008: malformed quoting (`"LOAN_1"junk`, a quote inside an unquoted field, an
//!     unclosed quote at EOF). NEDEN: the csv crate silently accepts these (`LOAN_1junk`);
//!     a garbled row is a row-structure error, so F008 is reused instead of a new id.
//!
//! It also counts blank lines (F011), which the csv reader skips without telling us.
//! On a failure it hands the csv reader every byte BEFORE the bad position, then returns
//! an error: all earlier records are processed normally, the bad record never is.

use std::io::{self, Read};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailureKind {
    TooLong,
    Malformed,
}

/// Why the guard stopped and in which record (0 = header, n = n-th data record).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Failure {
    pub kind: FailureKind,
    pub row: u64,
}

impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{:?} at record {}", self.kind, self.row)
    }
}

impl std::error::Error for Failure {}

pub struct LineGuard<R> {
    inner: R,
    limit: usize,
    /// bytes of the current record (line terminators outside quotes excluded)
    record_bytes: usize,
    /// current record has any content (a line with only `\r` is blank)
    record_nonempty: bool,
    /// completed non-blank records = index of the current record (0 = header)
    records: u64,
    blank_lines: u64,
    field_start: bool,
    in_quotes: bool,
    after_quote: bool,
    /// previous byte was a `\r` outside quotes; only `\n` may follow it
    pending_cr: bool,
    failure: Option<Failure>,
}

impl<R> LineGuard<R> {
    /// `limit` = most bytes one record may have (terminator excluded).
    pub fn new(inner: R, limit: usize) -> LineGuard<R> {
        LineGuard {
            inner,
            limit,
            record_bytes: 0,
            record_nonempty: false,
            records: 0,
            blank_lines: 0,
            field_start: true,
            in_quotes: false,
            after_quote: false,
            pending_cr: false,
            failure: None,
        }
    }

    pub fn failure(&self) -> Option<Failure> {
        self.failure
    }

    /// Blank lines seen so far (all of them once the reader hit EOF).
    pub fn blank_lines(&self) -> u64 {
        self.blank_lines
    }

    fn fail(&self, kind: FailureKind) -> Failure {
        Failure {
            kind,
            row: self.records,
        }
    }

    fn step(&mut self, b: u8) -> Result<(), Failure> {
        // NEDEN: a bare CR (classic Mac line ending) is not a supported terminator. The csv
        // crate would accept it as one while this guard would not, so the two would disagree
        // about record boundaries (and the byte cap). Reject the file as malformed instead.
        if std::mem::take(&mut self.pending_cr) && b != b'\n' {
            return Err(self.fail(FailureKind::Malformed));
        }
        if b == b'\n' && !self.in_quotes {
            if self.record_nonempty {
                self.records += 1;
            } else {
                self.blank_lines += 1;
            }
            self.record_bytes = 0;
            self.record_nonempty = false;
            self.field_start = true;
            self.after_quote = false;
            return Ok(());
        }
        if b == b'\r' && !self.in_quotes {
            self.pending_cr = true;
            return Ok(()); // part of a CRLF terminator, not record content
        }
        self.record_nonempty = true;
        self.record_bytes += 1;
        if self.record_bytes > self.limit {
            return Err(self.fail(FailureKind::TooLong));
        }
        match (self.in_quotes, self.after_quote, b) {
            // inside quotes only a quote can end the field; `;` and newlines are data
            (true, _, b'"') => {
                self.in_quotes = false;
                self.after_quote = true;
            }
            (true, _, _) => {}
            // `""` inside a quoted field is an escaped quote
            (false, true, b'"') => {
                self.in_quotes = true;
                self.after_quote = false;
            }
            // after a closing quote only a delimiter (or the terminator, handled above)
            (false, true, b';') => {
                self.after_quote = false;
                self.field_start = true;
            }
            (false, true, _) => return Err(self.fail(FailureKind::Malformed)),
            // a quote may only open a field
            (false, false, b'"') if self.field_start => {
                self.in_quotes = true;
                self.field_start = false;
            }
            (false, false, b'"') => return Err(self.fail(FailureKind::Malformed)),
            (false, false, b';') => self.field_start = true,
            (false, false, _) => self.field_start = false,
        }
        Ok(())
    }
}

impl<R: Read> Read for LineGuard<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if let Some(f) = self.failure {
            return Err(io::Error::other(f));
        }
        let n = self.inner.read(buf)?;
        if n == 0 && self.in_quotes {
            let f = self.fail(FailureKind::Malformed); // unclosed quote at EOF
            self.failure = Some(f);
            return Err(io::Error::other(f));
        }
        for (i, &b) in buf[..n].iter().enumerate() {
            if let Err(f) = self.step(b) {
                self.failure = Some(f);
                // NEDEN Ok(i) first: the csv reader still gets the earlier records.
                return if i == 0 {
                    Err(io::Error::other(f))
                } else {
                    Ok(i)
                };
            }
        }
        Ok(n)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scan(data: &str, limit: usize) -> (Option<Failure>, u64, Vec<u8>) {
        let mut g = LineGuard::new(data.as_bytes(), limit);
        let mut out = Vec::new();
        let _ = g.read_to_end(&mut out);
        (g.failure(), g.blank_lines(), out)
    }

    #[test]
    fn long_record_stops_at_its_row() {
        let data = format!("h;h\r\nab;c\r\n{}\r\n", "x".repeat(20));
        let (f, _, out) = scan(&data, 10);
        let f = f.unwrap();
        assert_eq!((f.kind, f.row), (FailureKind::TooLong, 2));
        assert!(out.len() < data.len());
    }

    #[test]
    fn quoted_newlines_count_toward_the_record() {
        let data = format!("h\n\"{}\n{}\"\n", "a".repeat(6), "b".repeat(6));
        assert_eq!(scan(&data, 10).0.unwrap().kind, FailureKind::TooLong);
        assert_eq!(scan(&data, 20).0, None);
    }

    #[test]
    fn malformed_quoting_is_detected() {
        for data in [
            "h;h\n\"LOAN_1\"junk;x\n",
            "h;h\nab\"c;x\n",
            "h;h\n\"open;x\n",
        ] {
            let f = scan(data, 100).0.unwrap();
            assert_eq!((f.kind, f.row), (FailureKind::Malformed, 1), "{data:?}");
        }
        assert_eq!(scan("h;h\n\"a\"\"b\";\"c;d\"\n", 100).0, None);
    }

    #[test]
    fn counts_blank_lines_including_trailing() {
        let (f, blanks, _) = scan("h\r\n1\r\n\r\n2\r\n\r\n\r\n", 100);
        assert_eq!((f, blanks), (None, 3));
    }
}
