//! loan-normalizer — WP01 placeholder.
//!
//! NEDEN ayrı CLI (PyO3 değil): process isolation (a panic/OOM cannot kill the worker),
//! separate RSS measurement, killable on timeout, and `cargo test` runs without Django.
//! See planlama K27. The real streaming pipeline lands in WP04/WP05.

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn version_line() -> String {
    format!("loan-normalizer {VERSION}")
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--version" || a == "-V") {
        println!("{}", version_line());
        return;
    }
    eprintln!("loan-normalizer: not implemented yet (WP04)");
    std::process::exit(3);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_line_has_crate_version() {
        assert_eq!(
            version_line(),
            format!("loan-normalizer {}", env!("CARGO_PKG_VERSION"))
        );
    }
}
