//! A manual smoke check for the Docker layer: run it on a real machine to see what the
//! app would see, with no GUI involved yet. `cargo run --bin mwmbl-client-docker-check`.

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

use mwmbl_client::docker::{self, DockerStatus};
use mwmbl_client::project::{self, ProjectSource};
use mwmbl_client::runner::RealRunner;

fn main() -> anyhow::Result<()> {
    let runner = RealRunner;

    match docker::detect(&runner)? {
        DockerStatus::CliMissing => {
            println!("docker: not found on PATH");
            return Ok(());
        }
        DockerStatus::DaemonUnreachable(reason) => {
            println!("docker: installed, but the daemon isn't reachable: {reason:?}");
            return Ok(());
        }
        DockerStatus::Ready { context } => {
            println!("docker: ready, context `{context}`");
        }
    }

    match project::discover(&runner)? {
        ProjectSource::NotFound => {
            println!("mwmbl-crawler: no container found (this would be a fresh install)");
        }
        ProjectSource::Adopted(project) => {
            println!(
                "mwmbl-crawler: adopting compose project at {}",
                project.working_dir.display()
            );
            for service in mwmbl_client::compose::status(&runner, &project)? {
                println!(
                    "  {}: {} ({})",
                    service.service,
                    service.state,
                    if service.health.is_empty() {
                        "no healthcheck"
                    } else {
                        service.health.as_str()
                    }
                );
            }
        }
    }

    Ok(())
}
