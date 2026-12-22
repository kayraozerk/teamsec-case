//! The streaming loop (plan §6.1, §3.7).
//!
//! One record at a time: read -> structural F-rules -> parse every mapped cell -> in-row
//! rules -> write the normalized record (only if it has no ERROR). Memory = one record +
//! counters + bounded samples; nothing grows with the row count (no all-keys HashSet).
//!
//! Exit semantics are decided by the caller: any ERROR-severity hit -> exit 2.

use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use csv::{ErrorKind, StringRecord};

use crate::contract::{apply_extra_aliases, Contract, FieldDef, Severity};
use crate::field::{parse_cell, Ctx, Value};
use crate::guard::{Failure, FailureKind, LineGuard};
use crate::normalize::normalize_key;
use crate::report::Report;
use crate::validate::RowRules;

const BOM: &[u8] = b"\xEF\xBB\xBF";
/// NEDEN 1 MiB buffers: fewer syscalls on a 200 MiB file, still a fixed amount of memory.
const BUF: usize = 1 << 20;
/// NEDEN: a record can never be larger than the biggest accepted file (F002, 256 MiB);
/// anything above is a typo in the flag/TOML, not a limit.
const MAX_RECORD_CAP: usize = 268_435_456;

pub struct Options {
    pub contract: PathBuf,
    pub loan_type: String,
    pub kind: String,
    pub input: PathBuf,
    pub output: PathBuf,
    pub report: PathBuf,
    pub extra_aliases: Option<PathBuf>,
    pub max_samples_per_rule: Option<usize>,
    pub max_record_bytes: Option<usize>,
}

/// Runs one file. Ok(exit code 0|2); Err = contract/IO/runtime problem (exit 3).
pub fn run(opts: &Options) -> Result<i32> {
    let contract = Contract::load(&opts.contract)?;
    let mut fields = contract.fields_for(&opts.loan_type, &opts.kind)?.to_vec();
    if let Some(path) = &opts.extra_aliases {
        let json = std::fs::read_to_string(path)
            .with_context(|| format!("cannot read {}", path.display()))?;
        apply_extra_aliases(&contract, &mut fields, &json)?;
    }
    // CLI flag > fields.toml F013.max_record_bytes > 64 KiB
    let max_record = match (
        opts.max_record_bytes,
        contract.int_param("F013", "max_record_bytes"),
    ) {
        (Some(v), _) => v,
        (None, Some(v)) => usize::try_from(v).unwrap_or(0), // negative -> 0 -> rejected below
        (None, None) => 65_536,
    };
    if max_record == 0 || max_record > MAX_RECORD_CAP {
        bail!("max record bytes must be 1..={MAX_RECORD_CAP}, got {max_record}");
    }
    let mut report = Report::new(&contract, opts.max_samples_per_rule);

    let file = File::open(&opts.input)
        .with_context(|| format!("cannot open input {}", opts.input.display()))?;
    let mut input = BufReader::with_capacity(BUF, file);
    if input.fill_buf()?.starts_with(BOM) {
        input.consume(BOM.len());
        report.bump(&contract, "F004", 0, "", "BOM");
    }
    let guarded = LineGuard::new(input, max_record);
    let mut reader = csv::ReaderBuilder::new()
        .delimiter(b';')
        .has_headers(false)
        // NEDEN flexible: a short/long row must reach our F008 check, not abort the read.
        .flexible(true)
        .buffer_capacity(BUF)
        .from_reader(guarded);

    let out = File::create(&opts.output)
        .with_context(|| format!("cannot create output {}", opts.output.display()))?;
    // NEDEN comma + LF + standard quoting: exactly what PostgreSQL
    // `COPY ... FROM STDIN WITH (FORMAT csv, HEADER true)` reads; an unquoted empty field
    // is NULL there, and we never emit an empty string (empty cells are NULL by contract).
    let mut writer = csv::WriterBuilder::new()
        .terminator(csv::Terminator::Any(b'\n'))
        .from_writer(BufWriter::with_capacity(BUF, out));

    let mut job = Job {
        contract: &contract,
        ctx: Ctx::new(&contract),
        fields: &fields,
        rules: RowRules::new(&fields, &contract)?,
        report: &mut report,
    };
    job.process(&mut reader, &mut writer)?;
    writer.flush()?;
    report.write(&opts.report)?;
    Ok(if report.error_count > 0 { 2 } else { 0 })
}

struct Job<'a> {
    contract: &'a Contract,
    ctx: Ctx<'a>,
    fields: &'a [FieldDef],
    rules: RowRules,
    report: &'a mut Report,
}

/// What one `read_record` produced.
enum Read1 {
    Record,
    Eof,
    BadUtf8,
    /// the guard stopped reading (F013 too long / F008 malformed quoting)
    Guard(Failure),
}

impl Job<'_> {
    fn bump(&mut self, rule: &'static str, row: u64, field: &str, value: &str) -> Severity {
        self.report.bump(self.contract, rule, row, field, value)
    }

    fn read<R: Read>(
        reader: &mut csv::Reader<LineGuard<R>>,
        rec: &mut StringRecord,
    ) -> Result<Read1> {
        match reader.read_record(rec) {
            Ok(true) => Ok(Read1::Record),
            Ok(false) => Ok(Read1::Eof),
            // NEDEN: the csv reader has consumed the bad record and can go on to the next.
            Err(e) if matches!(e.kind(), ErrorKind::Utf8 { .. }) => Ok(Read1::BadUtf8),
            Err(_) if reader.get_ref().failure().is_some() => {
                Ok(reader.get_ref().failure().map_or(Read1::Eof, Read1::Guard))
            }
            Err(e) => match e.into_kind() {
                ErrorKind::Io(io) => Err(io.into()),
                other => Err(csv::Error::from(std::io::Error::other(format!("{other:?}"))).into()),
            },
        }
    }

    fn process<R: Read, W: Write>(
        &mut self,
        reader: &mut csv::Reader<LineGuard<R>>,
        writer: &mut csv::Writer<W>,
    ) -> Result<()> {
        let mut rec = StringRecord::new();
        // ---- header ------------------------------------------------------------------
        match Self::read(reader, &mut rec)? {
            Read1::Record => {}
            Read1::Eof => {
                self.bump("F001", 0, "", "empty file");
                return Ok(());
            }
            Read1::BadUtf8 => {
                self.bump("F003", 0, "", "header is not UTF-8");
                return Ok(());
            }
            Read1::Guard(f) => {
                self.guard_failure(f);
                return Ok(());
            }
        }
        let names: Vec<String> = rec.iter().map(|h| h.trim().to_string()).collect();
        let Some(positions) = self.map_header(&names) else {
            return Ok(()); // F005/F006: cannot map columns, nothing else is meaningful
        };
        let mut header: Vec<&str> = self.fields.iter().map(|f| f.column.as_str()).collect();
        header.push("source_row");
        writer.write_record(&header)?;

        // ---- data rows -----------------------------------------------------------------
        let mut prev_line = reader.position().line();
        let mut row: u64 = 0; // source_row: 1-based data record number, header excluded
        let mut out = String::new();
        let mut blanks_seen: u64 = 0;
        let mut stopped = false;
        loop {
            match Self::read(reader, &mut rec)? {
                Read1::Record => {}
                Read1::Eof => break,
                Read1::BadUtf8 => {
                    row += 1;
                    self.report.rows_read += 1;
                    prev_line = reader.position().line();
                    self.bump("F003", row, "", "invalid UTF-8");
                    continue;
                }
                Read1::Guard(f) => {
                    // NEDEN stop: the guard aborted mid-record; we cannot resync safely.
                    self.guard_failure(f);
                    stopped = true;
                    break;
                }
            }
            // The csv reader skips blank lines silently; recover them from line numbers.
            // NEDEN: each record advances the line counter by 1 + its quoted newlines.
            let now = reader.position().line();
            let inner: u64 = rec.iter().map(|f| f.matches('\n').count() as u64).sum();
            for _ in 0..now.saturating_sub(prev_line).saturating_sub(1 + inner) {
                self.bump("F011", row + 1, "", "blank line");
                blanks_seen += 1;
            }
            prev_line = now;
            row += 1;
            if rec.iter().all(|f| f.trim().is_empty()) {
                self.bump("F011", row, "", "empty row");
                continue;
            }
            self.report.rows_read += 1;
            if self.row_structure_bad(&rec, &names, row) {
                continue;
            }
            if self.normalize_row(&rec, &positions, row, &mut out, writer)? {
                self.report.rows_written += 1;
            }
        }
        // Trailing blank lines: only the guard saw them (the csv reader just hit EOF).
        let trailing = reader.get_ref().blank_lines().saturating_sub(blanks_seen);
        for _ in 0..if stopped { 0 } else { trailing } {
            self.bump("F011", row + 1, "", "blank line");
        }
        if self.report.rows_read == 0 && !stopped {
            self.bump("F001", 0, "", "header only");
        }
        Ok(())
    }

    /// Header -> position of every contract field. None after F005/F006.
    fn map_header(&mut self, names: &[String]) -> Option<Vec<usize>> {
        let mut fatal = false;
        for (i, n) in names.iter().enumerate() {
            if names[..i].contains(n) {
                self.bump("F006", 0, n, n);
                fatal = true;
            }
        }
        let mut positions = Vec::with_capacity(self.fields.len());
        for f in self.fields {
            match names.iter().position(|n| *n == f.name) {
                Some(p) => positions.push(p),
                None => {
                    // NEDEN every contract column: a RETAIL file sent as COMMERCIAL lands here.
                    self.bump("F005", 0, &f.name, "missing column");
                    fatal = true;
                }
            }
        }
        for n in names {
            if !self.fields.iter().any(|f| f.name == *n) {
                self.bump("F012", 0, n, "extra column ignored");
            }
        }
        if fatal {
            return None;
        }
        if positions.windows(2).any(|w| w[0] > w[1]) {
            self.bump("F007", 0, "", "columns mapped by name");
        }
        Some(positions)
    }

    fn guard_failure(&mut self, f: Failure) {
        match f.kind {
            FailureKind::TooLong => self.bump("F013", f.row, "", "record longer than the limit"),
            FailureKind::Malformed => self.bump("F008", f.row, "", "malformed quoting"),
        };
    }

    /// F008 (width) and F009 (repeated header). True = skip row. F013 is the guard's job.
    /// NEDEN skip whatever the severity: a structurally broken row has no reliable cells.
    fn row_structure_bad(&mut self, rec: &StringRecord, names: &[String], row: u64) -> bool {
        if rec.len() != names.len() {
            let v = format!("{} fields, header has {}", rec.len(), names.len());
            self.bump("F008", row, "", &v);
            return true;
        }
        if rec
            .iter()
            .map(str::trim)
            .eq(names.iter().map(String::as_str))
        {
            self.bump("F009", row, "", "header repeated");
            return true;
        }
        false
    }

    /// Parse + validate one record; write it unless an ERROR fired. Returns "written".
    fn normalize_row<W: Write>(
        &mut self,
        rec: &StringRecord,
        positions: &[usize],
        row: u64,
        out: &mut String,
        writer: &mut csv::Writer<W>,
    ) -> Result<bool> {
        let mut has_error = false;
        let mut values: Vec<Option<Value>> = Vec::with_capacity(self.fields.len());
        let mut fallbacks: Vec<Option<&'static str>> = vec![None; self.fields.len()];
        let fields = self.fields; // NEDEN copy the &'a slice: values must not borrow `self`
        for (i, def) in fields.iter().enumerate() {
            let raw = &rec[positions[i]]; // in range: F008 checked rec.len() == header width
            let cell = parse_cell(def, raw, &self.ctx);
            // NEDEN every hit goes through the runtime severity: promoting e.g. N013 or a
            // WARNING bound to ERROR in fields.toml must stop the row, without recompiling.
            let hits = [cell.trimmed.then_some("N001"), cell.note, cell.bound];
            for rule in hits.into_iter().flatten() {
                has_error |= self.bump(rule, row, &def.name, raw) == Severity::Error;
            }
            match cell.value {
                Ok(v) => values.push(v),
                Err(e) => {
                    if e.rule == "N009" {
                        self.report.unmapped(&def.name, normalize_key(raw));
                    }
                    has_error |= self.bump(e.rule, row, &def.name, raw) == Severity::Error;
                    fallbacks[i] = e.fallback;
                    values.push(None);
                }
            }
        }
        for (rule, field, value) in self.rules.check(&values) {
            has_error |= self.bump(rule, row, field, &value) == Severity::Error;
        }
        if has_error {
            return Ok(false);
        }
        for (v, fb) in values.iter().zip(&fallbacks) {
            out.clear();
            match (v, fb) {
                (Some(v), _) => v.write_to(out),
                (None, Some(fb)) => out.push_str(fb),
                (None, None) => {} // NULL
            }
            writer.write_field(out.as_bytes())?;
        }
        writer.write_field(row.to_string())?;
        writer.write_record(std::iter::empty::<&[u8]>())?;
        Ok(true)
    }
}
