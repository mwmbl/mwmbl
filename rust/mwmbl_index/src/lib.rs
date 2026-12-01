#![cfg_attr(
    not(test),
    deny(
        clippy::exit,
        clippy::expect_used,
        clippy::indexing_slicing,
        clippy::unwrap_used,
        clippy::panic,
        clippy::string_slice,
        clippy::unimplemented,
        clippy::unreachable,
        clippy::todo,
        clippy::pedantic
    )
)]
//! The tantivy search index that replaces the `TinyIndex` pages, and the bulk load that builds
//! it from a dump of them. See issue #717.
pub mod copies;
pub mod dump;
pub mod fetch;
pub mod layout;
pub mod load;
pub mod retrieve;
pub mod schema;
pub mod server;
pub mod term_stats;
pub mod tokenizer;
