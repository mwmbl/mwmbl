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
//! So far: the process-supervision core (spawn `crawler_rs`, poll whether it's still
//! running, stop it, read its health file), the settings a volunteer configures
//! (persisted as `client.toml`), and `crawler_process` tying the two together into what
//! the eventual GUI drives. No window and no update checking yet - those are follow-ups.

pub mod binary;
pub mod crawler_process;
pub mod health;
pub mod paths;
pub mod process;
pub mod settings;

#[cfg(test)]
pub mod fake_process;
