use std::io::Cursor;

use anyhow::Context;

use mwmbl_core::constants::METADATA_CONSTANT;
use mwmbl_core::index::{pack_page, prepare_url_for_tokenizing};
use mwmbl_core::tokenizer::tokenize;
use mwmbl_index::copies::{StoredCopy, merge_copies};
use mwmbl_index::dump::{CatSummary, Checksum, cat_index, verify_dump};
use mwmbl_index::layout::Layout;
use mwmbl_index::load::{LoadOptions, load};
use mwmbl_index::schema::{IndexFields, open_index};
use mwmbl_index::tokenizer::{mwmbl_analyzer, mwmbl_url_analyzer};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tantivy::collector::{Count, TopDocs};
use tantivy::query::TermQuery;
use tantivy::schema::{IndexRecordOption, Value as _};
use tantivy::{TantivyDocument, Term};

const PAGE_SIZE: usize = 4096;

fn index_bytes(pages: &[Vec<u8>]) -> anyhow::Result<Vec<u8>> {
    let metadata = json!({"version": 1, "page_size": PAGE_SIZE, "num_pages": pages.len(),
        "item_factory": "Document"});
    let mut bytes = METADATA_CONSTANT.to_vec();
    bytes.extend(serde_json::to_vec(&metadata)?);
    bytes.resize(4096, 0);
    for page in pages {
        bytes.extend(page);
    }
    Ok(bytes)
}

fn page(documents: &[Value]) -> anyhow::Result<Vec<u8>> {
    Ok(pack_page(PAGE_SIZE, documents)?.0)
}

fn copy(title: &str, user_ids: &[i32], last_crawled: Option<i64>) -> StoredCopy {
    StoredCopy {
        title: title.to_owned(),
        extract: format!("{title} extract"),
        user_ids: user_ids.to_vec(),
        last_crawled,
        source: None,
    }
}

#[test]
fn cat_prints_each_copy_and_skips_what_wont_read() -> anyhow::Result<()> {
    let bytes = index_bytes(&[
        page(&[
            // An old tuple whose state isn't a number, as Python's fix-up allows.
            json!([
                "Apple",
                "https://apple.com/",
                "Phones",
                0.5,
                "apple",
                false,
                [3],
                100
            ]),
            json!({"title": "Bee", "url": "https://bee.org/", "extract": "", "source": 1}),
        ])?,
        vec![0xff; PAGE_SIZE],
        page(&[
            json!(["Tab", "https://tab.org/\tx", ""]),
            json!([7, "https://number-title.org/", ""]),
            json!({"title": "W", "url": "https://w.org/", "extract": "", "term": "widget:w",
                "source": 4}),
        ])?,
    ])?;
    let mut output = Vec::new();

    let summary = cat_index(Cursor::new(&bytes), &mut output, None)?;

    let mut lines: Vec<&str> = std::str::from_utf8(&output)?.lines().collect();
    lines.sort_unstable();
    assert_eq!(
        lines,
        [
            r#"https://apple.com/	{"title":"Apple","extract":"Phones","user_ids":[3],"last_crawled":100}"#,
            r#"https://bee.org/	{"title":"Bee","extract":"","source":1}"#,
        ]
    );
    assert_eq!(
        (summary.pages, summary.copies, summary.unreadable_pages),
        (3, 2, 1)
    );
    assert_eq!(summary.skipped_copies, 3);
    let expected = Checksum {
        size: bytes.len() as u64,
        sha256: format!("{:x}", Sha256::digest(&bytes)),
    };
    assert_eq!(summary.checksum, Some(expected));
    Ok(())
}

#[test]
fn cat_replaces_lone_surrogates() -> anyhow::Result<()> {
    // A pair, an escaped backslash, a lone low, a lone high after an escaped backslash, a high
    // before a pair, and a high at the very end.
    let extract = r"\ud83d\ude00 \\ud800 \udc00 \\\ud800 \ud83d\ud83d\ude00 \ud83d";
    let json = format!(r#"[["Smile", "https://smile.org/", "{extract}"]]"#);
    let mut raw_page = zstd::bulk::compress(json.as_bytes(), 3)?;
    raw_page.resize(PAGE_SIZE, 0);
    let mut output = Vec::new();

    let summary = cat_index(Cursor::new(index_bytes(&[raw_page])?), &mut output, None)?;

    let line = String::from_utf8(output)?;
    let (_, copy) = line.trim_end().split_once('\t').context("No tab")?;
    let copy: StoredCopy = serde_json::from_str(copy)?;
    assert_eq!(summary.unreadable_pages, 0);
    let expected = "\u{1f600} \\ud800 \u{fffd} \\\u{fffd} \u{fffd}\u{1f600} \u{fffd}";
    assert_eq!(copy.extract, expected);
    Ok(())
}

#[test]
fn cat_gives_no_checksum_for_a_slice() -> anyhow::Result<()> {
    let empty = page(&[])?;
    let bytes = index_bytes(&[empty.clone(), empty])?;

    let summary = cat_index(Cursor::new(&bytes), Vec::new(), Some(1))?;

    assert_eq!((summary.pages, summary.checksum), (1, None));
    Ok(())
}

#[test]
fn cat_fails_on_a_truncated_index() -> anyhow::Result<()> {
    let empty = page(&[])?;
    let bytes = index_bytes(&[empty.clone(), empty])?;
    let truncated = bytes.get(..bytes.len() - 1).context("Empty")?;

    assert!(cat_index(Cursor::new(truncated), Vec::new(), None).is_err());
    Ok(())
}

#[test]
fn verify_dump_checks_the_manifest_and_the_copies_loaded() -> anyhow::Result<()> {
    let directory = tempfile::tempdir()?;
    let summary_path = directory.path().join("summary.json");
    let manifest_path = directory.path().join("manifest.json");
    let summary = CatSummary {
        copies: 2,
        checksum: Some(Checksum {
            size: 10,
            sha256: "ab".to_owned(),
        }),
        ..CatSummary::default()
    };
    std::fs::write(&summary_path, serde_json::to_vec(&summary)?)?;
    let manifest = json!({"size": 10, "sha256": "ab", "num_pages": 1});
    std::fs::write(&manifest_path, manifest.to_string())?;

    verify_dump(&manifest_path, &summary_path, 2)?;
    assert!(verify_dump(&manifest_path, &summary_path, 1).is_err());
    let other = json!({"size": 10, "sha256": "cd"});
    std::fs::write(&manifest_path, other.to_string())?;
    assert!(verify_dump(&manifest_path, &summary_path, 2).is_err());
    Ok(())
}

#[test]
fn merge_keeps_the_latest_copy_with_its_author_last() -> anyhow::Result<()> {
    let mut sourced = copy("Old", &[1, 2], Some(10));
    sourced.source = Some(4);
    let copies = vec![
        copy("New", &[5], Some(30)),
        sourced,
        copy("None", &[2], None),
    ];

    let merged = merge_copies(copies).context("No copies")?;

    assert_eq!(merged.title, "New");
    assert_eq!(merged.user_ids, [2, 5]);
    // The source is the kept copy's own: an older Staan or widget copy doesn't label it.
    assert_eq!((merged.last_crawled, merged.source), (Some(30), None));
    assert!(merge_copies(Vec::new()).is_none());
    Ok(())
}

#[test]
fn tokenizer_matches_the_core_tokenizer() -> anyhow::Result<()> {
    let text = "Rust (programming language), C++ and https://example.com/a_b";
    let long_token = "x".repeat(65);
    let mut analyzer = mwmbl_analyzer();
    let mut tokens = Vec::new();
    let input = format!("{text} {long_token}");
    let mut stream = analyzer.token_stream(&input);
    while let Some(token) = stream.next() {
        tokens.push((token.position, token.text.clone()));
    }

    let expected: Vec<(usize, String)> = tokenize(text).into_iter().enumerate().collect();
    assert_eq!(tokens, expected);
    Ok(())
}

#[test]
fn url_tokenizer_matches_the_core_url_preparation() -> anyhow::Result<()> {
    let url = "https://en.wikipedia.org/wiki/Rust_(programming_language)?action=edit";
    let mut analyzer = mwmbl_url_analyzer();
    let mut tokens = Vec::new();
    let mut stream = analyzer.token_stream(url);
    while let Some(token) = stream.next() {
        tokens.push(token.text.clone());
    }

    assert_eq!(tokens, tokenize(&prepare_url_for_tokenizing(url)));
    Ok(())
}

fn line(url: &str, copy: &StoredCopy) -> anyhow::Result<String> {
    Ok(format!("{url}\t{}\n", serde_json::to_string(copy)?))
}

fn options() -> LoadOptions {
    LoadOptions {
        num_threads: 1,
        heap_bytes: 50_000_000,
        layout: Layout::Fields,
    }
}

#[test]
fn load_adds_one_document_per_url() -> anyhow::Result<()> {
    let input = [
        line("http://127.0.0.1/rust", &copy("Rust", &[], None))?,
        line("http://localhost/rust", &copy("Rust", &[], None))?,
        line("https://a.org/rust", &copy("Rust old", &[1], Some(1)))?,
        line("https://a.org/rust", &copy("Rust new", &[2], Some(2)))?,
        line(
            "https://a.org/rust",
            &copy("Rust future", &[3], Some(i64::MAX)),
        )?,
        line("https://a.org/rust2", &copy("Other", &[], None))?,
        line("https://x.b.org/", &copy("Python", &[], None))?,
        line("not a url", &copy("Rust", &[], None))?,
    ]
    .concat();
    let directory = tempfile::tempdir()?;
    let mut verified = false;

    let summary = load(Cursor::new(input), directory.path(), &options(), |_| {
        verified = true;
        Ok(())
    })?;

    assert!(verified);
    assert_eq!(
        (summary.copies, summary.urls, summary.skipped_urls),
        (8, 3, 3)
    );
    let index = open_index(directory.path())?;
    let fields = IndexFields::from_schema(&index.schema())?;
    let searcher = index.reader()?.searcher();
    let query = TermQuery::new(
        Term::from_field_text(fields.title, "rust"),
        IndexRecordOption::Basic,
    );
    let hits = searcher.search(&query, &TopDocs::with_limit(10).order_by_score())?;
    let [(_, address)] = hits.as_slice() else {
        anyhow::bail!("Expected one hit, got {hits:?}");
    };
    let document: TantivyDocument = searcher.doc(*address)?;
    let title = document.get_first(fields.title).and_then(|v| v.as_str());
    // The future copy's crawl time is dropped, so it can't win.
    assert_eq!(title, Some("Rust new"));
    let user_ids: Vec<i64> = document
        .get_all(fields.user_ids)
        .filter_map(|v| v.as_i64())
        .collect();
    assert_eq!(user_ids, [1, 2]);
    let domain = TermQuery::new(
        Term::from_field_text(fields.domains, "b.org"),
        IndexRecordOption::Basic,
    );
    assert_eq!(searcher.search(&domain, &Count)?, 1);
    let url_word = TermQuery::new(
        Term::from_field_text(fields.url_tokens, "rust2"),
        IndexRecordOption::Basic,
    );
    assert_eq!(searcher.search(&url_word, &Count)?, 1);
    Ok(())
}

#[test]
fn load_fails_on_unsorted_input_or_a_failed_check() -> anyhow::Result<()> {
    let unsorted = [
        line("https://b.org/", &copy("B", &[], None))?,
        line("https://a.org/", &copy("A", &[], None))?,
    ]
    .concat();
    let directory = tempfile::tempdir()?;
    let result = load(Cursor::new(unsorted), directory.path(), &options(), |_| {
        Ok(())
    });
    assert!(result.is_err());

    let sorted = line("https://a.org/", &copy("A", &[], None))?;
    let directory = tempfile::tempdir()?;
    let result = load(Cursor::new(sorted), directory.path(), &options(), |_| {
        anyhow::bail!("mismatch")
    });
    assert!(result.is_err());
    let index = open_index(directory.path())?;
    assert_eq!(index.reader()?.searcher().num_docs(), 0);
    Ok(())
}
