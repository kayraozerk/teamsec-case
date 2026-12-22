//! loan-normalizer CLI (plan §6.2).
//!
//! NEDEN a separate CLI (not PyO3): process isolation (a panic/OOM cannot kill the worker),
//! separate RSS measurement, killable on timeout, and `cargo test` runs without Django.
//! See planlama K27.
//!
//! Exit codes: 0 success (warnings allowed) · 2 at least one data ERROR (report written)
//! · 3 bad contract / IO / runtime error (message on stderr).

use std::path::PathBuf;
use std::process::ExitCode;

use clap::{Parser, ValueEnum};
use loan_normalizer::pipeline::{run, Options};

#[derive(Debug, Clone, Copy, ValueEnum)]
enum LoanType {
    #[value(name = "RETAIL")]
    Retail,
    #[value(name = "COMMERCIAL")]
    Commercial,
}

#[derive(Debug, Clone, Copy, ValueEnum)]
enum Kind {
    Credit,
    Payment,
}

#[derive(Debug, Parser)]
#[command(
    name = "loan-normalizer",
    version,
    about = "Normalize and validate a loan CSV"
)]
struct Cli {
    /// fields.toml
    #[arg(long)]
    contract: PathBuf,
    #[arg(long, value_enum)]
    loan_type: LoanType,
    #[arg(long, value_enum)]
    kind: Kind,
    /// `;`-separated input CSV (UTF-8, optional BOM, CRLF or LF)
    #[arg(long)]
    input: PathBuf,
    /// normalized CSV for PostgreSQL COPY (comma, LF)
    #[arg(long)]
    output: PathBuf,
    /// report JSON
    #[arg(long)]
    report: PathBuf,
    /// JSON {field: {alias: code}} (e.g. from the optional LLM step)
    #[arg(long)]
    extra_aliases: Option<PathBuf>,
    #[arg(long)]
    max_samples_per_rule: Option<usize>,
    #[arg(long)]
    max_record_bytes: Option<usize>,
}

fn main() -> ExitCode {
    // NEDEN try_parse: clap exits with 2 on a usage error, but 2 means "data ERROR" to the
    // Python side. A bad command line is a runtime problem -> 3.
    let cli = match Cli::try_parse() {
        Ok(cli) => cli,
        Err(e) => {
            let code = if e.use_stderr() { 3 } else { 0 }; // --help / --version -> 0
            let _ = e.print();
            return ExitCode::from(code);
        }
    };
    let opts = Options {
        contract: cli.contract,
        loan_type: match cli.loan_type {
            LoanType::Retail => "RETAIL",
            LoanType::Commercial => "COMMERCIAL",
        }
        .to_string(),
        kind: match cli.kind {
            Kind::Credit => "credit",
            Kind::Payment => "payment",
        }
        .to_string(),
        input: cli.input,
        output: cli.output,
        report: cli.report,
        extra_aliases: cli.extra_aliases,
        max_samples_per_rule: cli.max_samples_per_rule,
        max_record_bytes: cli.max_record_bytes,
    };
    match run(&opts) {
        Ok(code) => ExitCode::from(code as u8),
        Err(e) => {
            eprintln!("loan-normalizer: {e:#}");
            ExitCode::from(3)
        }
    }
}
