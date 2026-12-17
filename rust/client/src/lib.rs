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

//! The headless Docker layer behind the mwmbl client app.
//!
//! Everything here is a library: it owns no window and no event loop, so the egui front
//! end (and tests) can drive it through [`runner::CommandRunner`] instead of a real
//! `docker` binary.

pub mod compose;
pub mod container;
pub mod docker;
pub mod embedded;
pub mod env_file;
pub mod project;
pub mod runner;

#[cfg(test)]
pub mod fake_runner;
