use mwmbl_index::copies::StoredCopy;
use mwmbl_index::retrieve::{MAX_RETRIEVED, RetrievalParams};
use mwmbl_index::schema::{create_index, open_index};
use mwmbl_index::server::{IncomingCopy, IndexServer, IndexedUrl};
use tempfile::TempDir;

const HEAP_BYTES: usize = 20_000_000;

fn server() -> anyhow::Result<(TempDir, IndexServer)> {
    let directory = TempDir::new()?;
    let index = create_index(directory.path())?;
    let server = IndexServer::new(&index, 1, HEAP_BYTES)?;
    Ok((directory, server))
}

fn copy(title: &str, user_id: i32, last_crawled: i64) -> StoredCopy {
    StoredCopy {
        title: title.to_owned(),
        extract: format!("{title} extract"),
        user_ids: vec![user_id],
        last_crawled: Some(last_crawled),
        source: None,
    }
}

fn incoming(url: &str, copy: StoredCopy) -> IncomingCopy {
    IncomingCopy {
        url: url.to_owned(),
        copy,
    }
}

fn urls(server: &IndexServer, terms: &[&str]) -> anyhow::Result<Vec<String>> {
    let terms: Vec<String> = terms.iter().map(|&term| term.to_owned()).collect();
    let documents = server.retrieve(&terms, 10, &RetrievalParams::default())?;
    Ok(documents.into_iter().map(|document| document.url).collect())
}

#[test]
fn writes_are_searchable_after_a_commit() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    server.index(
        vec![incoming("https://apple.com/", copy("Apple phones", 1, 100))],
        None,
    )?;
    assert!(urls(&server, &["apple"])?.is_empty());

    server.commit()?;

    assert_eq!(urls(&server, &["apple"])?, ["https://apple.com/"]);
    assert_eq!(urls(&server, &["com"])?, ["https://apple.com/"]);
    Ok(())
}

#[test]
fn copies_merge_with_the_stored_one_before_and_after_a_commit() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    let url = "https://apple.com/";
    let first = server.index(vec![incoming(url, copy("Apple old", 1, 100))], None)?;
    assert_eq!(
        first,
        [IndexedUrl {
            url: url.to_owned(),
            previous: None
        }]
    );

    let second = server.index(vec![incoming(url, copy("Apple new", 2, 200))], None)?;
    server.commit()?;
    let third = server.index(vec![incoming(url, copy("Apple stale", 3, 50))], None)?;
    server.commit()?;

    let previous: Vec<_> = [second, third]
        .into_iter()
        .flatten()
        .map(|indexed| indexed.previous.map(|copy| (copy.title, copy.user_ids)))
        .collect();
    assert_eq!(
        previous,
        [
            Some(("Apple old".to_owned(), vec![1])),
            Some(("Apple new".to_owned(), vec![1, 2])),
        ]
    );
    let documents = server.retrieve(&["apple".to_owned()], 10, &RetrievalParams::default())?;
    let titles: Vec<&str> = documents.iter().map(|doc| doc.title.as_str()).collect();
    assert_eq!(titles, ["Apple new"], "one document, the latest crawl's");
    Ok(())
}

#[test]
fn a_copy_from_the_future_does_not_win() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    let url = "https://apple.com/";
    server.index(
        vec![
            incoming(url, copy("Apple real", 1, 100)),
            incoming(url, copy("Apple future", 2, i64::MAX)),
        ],
        None,
    )?;
    server.commit()?;

    let documents = server.retrieve(&["apple".to_owned()], 10, &RetrievalParams::default())?;
    let titles: Vec<&str> = documents.iter().map(|doc| doc.title.as_str()).collect();
    assert_eq!(titles, ["Apple real"]);
    Ok(())
}

#[test]
fn purge_deletes_urls_and_domains_committed_or_not() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    let fruit = |url: &str| incoming(url, copy("Fruit", 1, 100));
    server.index(
        vec![
            fruit("https://apple.com/"),
            fruit("https://shop.banana.com/"),
        ],
        None,
    )?;
    server.commit()?;
    server.index(
        vec![
            fruit("https://cherry.com/"),
            fruit("https://banana.com/new"),
            fruit("https://date.com/"),
        ],
        None,
    )?;

    server.purge(
        &["https://apple.com/".to_owned()],
        &["banana.com".to_owned()],
    )?;
    server.purge(&["https://date.com/".to_owned()], &[])?;
    server.commit()?;

    assert_eq!(urls(&server, &["fruit"])?, ["https://cherry.com/"]);
    let readded = server.index(vec![fruit("https://banana.com/new")], None)?;
    assert!(readded.iter().all(|indexed| indexed.previous.is_none()));
    Ok(())
}

#[test]
fn a_write_after_a_domain_purge_does_not_merge_with_the_purged_copy() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    let url = "https://shop.banana.com/";
    server.index(vec![incoming(url, copy("Banana", 1, 100))], None)?;
    server.commit()?;

    server.purge(&[], &["banana.com".to_owned()])?;
    let indexed = server.index(vec![incoming(url, copy("Banana again", 2, 200))], None)?;
    server.commit()?;

    assert!(indexed.iter().all(|indexed| indexed.previous.is_none()));
    assert_eq!(urls(&server, &["banana"])?, [url]);
    Ok(())
}

#[test]
fn documents_matching_more_terms_rank_first() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    server.index(
        vec![
            incoming("https://a.com/", copy("rust", 1, 100)),
            incoming("https://b.com/", copy("rust programming", 1, 100)),
            incoming("https://c.com/", copy("python", 1, 100)),
        ],
        None,
    )?;
    server.commit()?;

    assert_eq!(
        urls(&server, &["rust", "programming"])?,
        ["https://b.com/", "https://a.com/"]
    );
    assert!(urls(&server, &[])?.is_empty());
    Ok(())
}

#[test]
fn the_latest_results_time_is_committed_with_the_writes() -> anyhow::Result<()> {
    let (directory, server) = server()?;
    let apple = || vec![incoming("https://apple.com/", copy("Apple", 1, 100))];
    server.index(apple(), Some(200))?;
    server.index(apple(), Some(100))?;
    assert_eq!(server.committed_results_time()?, None);

    server.commit()?;
    drop(server);

    let reopened = IndexServer::new(&open_index(directory.path())?, 1, HEAP_BYTES)?;
    assert_eq!(reopened.committed_results_time()?, Some(200));
    Ok(())
}

#[test]
fn retrieve_tokenizes_terms_and_bounds_the_limit() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    server.index(
        vec![incoming("https://apple.com/", copy("Apple", 1, 100))],
        None,
    )?;
    server.commit()?;

    assert_eq!(urls(&server, &["APPLE,"])?, ["https://apple.com/"]);
    assert!(
        server
            .retrieve(&["apple".to_owned()], 0, &RetrievalParams::default())
            .is_err()
    );
    assert!(
        server
            .retrieve(
                &["apple".to_owned()],
                MAX_RETRIEVED + 1,
                &RetrievalParams::default(),
            )
            .is_err()
    );
    Ok(())
}

#[test]
fn purging_an_ip_address_covers_uncommitted_writes() -> anyhow::Result<()> {
    let (_directory, server) = server()?;
    server.index(vec![incoming("http://[::1]/", copy("Local", 1, 100))], None)?;

    server.purge(&[], &["::1".to_owned()])?;
    let indexed = server.index(
        vec![incoming("http://[::1]/", copy("Local again", 2, 200))],
        None,
    )?;

    assert!(indexed.iter().all(|indexed| indexed.previous.is_none()));
    Ok(())
}
