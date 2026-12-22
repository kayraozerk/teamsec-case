//! loan-normalizer library: the binary (`main.rs`) and the integration tests
//! (`tests/vectors.rs`) share these modules.
//!
//! Flow: contract.rs (fields.toml) -> pipeline.rs (streaming loop) -> field.rs (one cell:
//! normalize.rs / rate.rs) -> validate.rs (in-row rules) -> report.rs (bounded JSON).

pub mod contract;
pub mod field;
pub mod guard;
pub mod normalize;
pub mod pipeline;
pub mod rate;
pub mod report;
pub mod validate;
