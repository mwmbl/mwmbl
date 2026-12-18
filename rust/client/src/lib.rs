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

//! The standalone client app that will run a volunteer's crawler directly, instead of
//! through Docker (see issue #815).
//!
//! This first slice is just the process-supervision core: spawning `crawler_rs`,
//! checking whether it's still running, stopping it, and reading its health file. No
//! window, no settings UI and no update checking yet - those are follow-ups.

pub mod health;
pub mod process;
