use std::io::Cursor;

use mwmbl_index::copies::StoredCopy;
use mwmbl_index::retrieve::{Output, RetrievalParams, Retriever, retrieve_queries};
use mwmbl_index::schema::{IndexFields, create_index, open_index, open_index_for_random_reads};
use mwmbl_index::server::{IncomingCopy, IndexServer};
use serde_json::{Value, json};
use tantivy::Term;
use tantivy::collector::TopDocs;
use tantivy::query::BooleanQuery;
use tempfile::TempDir;

/// An index of `pages`, each a URL with its title and extract.
fn index_of(pages: &[(&str, &str, &str)]) -> anyhow::Result<(TempDir, Retriever)> {
    let directory = TempDir::new()?;
    let server = IndexServer::new(&create_index(directory.path())?, 1, 20_000_000)?;
    let incoming = pages
        .iter()
        .map(|&(url, title, extract)| IncomingCopy {
            url: url.to_owned(),
            copy: StoredCopy {
                title: title.to_owned(),
                extract: extract.to_owned(),
                user_ids: vec![1],
                last_crawled: Some(100),
                source: None,
            },
        })
        .collect();
    server.index(incoming, None)?;
    server.commit()?;
    drop(server);
    let retriever = Retriever::new(&open_index(directory.path())?)?;
    Ok((directory, retriever))
}

fn urls(
    retriever: &Retriever,
    query: &str,
    params: RetrievalParams,
) -> anyhow::Result<Vec<String>> {
    let documents = retriever.retrieve(&[query.to_owned()], 10, &params)?;
    Ok(documents.into_iter().map(|document| document.url).collect())
}

#[test]
fn the_defaults_score_as_plain_bm25_over_the_fields() -> anyhow::Result<()> {
    let (directory, retriever) = index_of(&[
        ("https://rust.org/", "Rust", "A language"),
        ("https://lang.com/rust", "Languages", "Rust and Go, rust"),
        ("https://go.dev/", "Go", "Another language"),
    ])?;
    let index = open_index(directory.path())?;
    let fields = IndexFields::from_schema(&index.schema())?;
    let plain_terms = [fields.title, fields.url_tokens, fields.extract]
        .into_iter()
        .flat_map(|field| ["rust", "language"].map(|token| Term::from_field_text(field, token)))
        .collect();
    let plain = BooleanQuery::new_multiterms_query(plain_terms);
    let searcher = index.reader()?.searcher();
    let mut expected: Vec<f32> = searcher
        .search(&plain, &TopDocs::with_limit(10).order_by_score())?
        .into_iter()
        .map(|(score, _)| score)
        .collect();

    let documents = retriever.retrieve(
        &["rust language".to_owned()],
        10,
        &RetrievalParams::default(),
    )?;

    let mut scores: Vec<f32> = documents.iter().map(|document| document.score).collect();
    expected.sort_by(f32::total_cmp);
    scores.sort_by(f32::total_cmp);
    assert_eq!(scores, expected);
    Ok(())
}

#[test]
fn field_boosts_weigh_and_exclude_fields() -> anyhow::Result<()> {
    let (_directory, retriever) = index_of(&[
        ("https://a.com/", "Apple", "Fruit"),
        ("https://b.com/", "Fruit", "Apple"),
    ])?;
    let titles_first = RetrievalParams {
        title_boost: 5.0,
        ..RetrievalParams::default()
    };
    let extracts_first = RetrievalParams {
        extract_boost: 5.0,
        ..RetrievalParams::default()
    };
    let titles_only = RetrievalParams {
        url_boost: 0.0,
        extract_boost: 0.0,
        ..RetrievalParams::default()
    };

    assert_eq!(
        urls(&retriever, "apple", titles_first)?,
        ["https://a.com/", "https://b.com/"]
    );
    assert_eq!(
        urls(&retriever, "apple", extracts_first)?,
        ["https://b.com/", "https://a.com/"]
    );
    assert_eq!(urls(&retriever, "apple", titles_only)?, ["https://a.com/"]);
    Ok(())
}

#[test]
fn a_phrase_boost_favours_adjacent_query_tokens() -> anyhow::Result<()> {
    let (_directory, retriever) = index_of(&[
        ("https://a.com/", "York and New things", ""),
        ("https://b.com/", "New York things and", ""),
    ])?;
    let phrases = RetrievalParams {
        phrase_boost: 1.0,
        ..RetrievalParams::default()
    };

    let plain = retriever.retrieve(&["new york".to_owned()], 10, &RetrievalParams::default())?;
    let ordered = urls(&retriever, "new york", phrases)?;

    let plain_scores: Vec<f32> = plain.iter().map(|document| document.score).collect();
    assert!(
        plain_scores.first() == plain_scores.last(),
        "the same words score the same without phrases: {plain_scores:?}"
    );
    assert_eq!(ordered, ["https://b.com/", "https://a.com/"]);
    Ok(())
}

#[test]
fn negative_weights_are_refused() -> anyhow::Result<()> {
    let (_directory, retriever) = index_of(&[("https://a.com/", "Apple", "")])?;
    let negative = RetrievalParams {
        url_boost: -1.0,
        ..RetrievalParams::default()
    };
    let not_a_number = RetrievalParams {
        phrase_boost: f32::NAN,
        ..RetrievalParams::default()
    };

    assert!(urls(&retriever, "apple", negative).is_err());
    assert!(urls(&retriever, "apple", not_a_number).is_err());
    Ok(())
}

#[test]
fn retrieve_queries_writes_a_line_per_query_in_order() -> anyhow::Result<()> {
    let (_directory, retriever) = index_of(&[
        ("https://a.com/", "Apple", "Fruit"),
        ("https://b.com/", "Banana", "Fruit"),
    ])?;
    let input = [
        json!({"query": "banana", "terms": ["banana"]}),
        json!({"query": "none", "terms": ["cherry"]}),
        json!({"query": "apple", "terms": ["apple"]}),
    ]
    .map(|line| line.to_string())
    .join("\n");
    let mut full = Vec::new();
    let mut urls_only = Vec::new();
    let mut scores = Vec::new();

    let params = RetrievalParams::default();
    for (output, mode) in [
        (&mut full, Output::Documents),
        (&mut urls_only, Output::Urls),
        (&mut scores, Output::Scores),
    ] {
        retrieve_queries(&retriever, Cursor::new(&input), output, 5, &params, mode)?;
    }

    let full: Vec<Value> = serde_json::Deserializer::from_slice(&full)
        .into_iter()
        .collect::<Result<_, _>>()?;
    let queries: Vec<&Value> = full.iter().map(|line| &line["query"]).collect();
    assert_eq!(queries, [&json!("banana"), &json!("none"), &json!("apple")]);
    assert_eq!(full[0]["results"][0]["title"], json!("Banana"));
    assert_eq!(full[1]["results"], json!([]));
    let first_url_only: Value = serde_json::from_slice(
        urls_only
            .split(|&byte| byte == b'\n')
            .next()
            .unwrap_or_default(),
    )?;
    let fields: Vec<&String> = first_url_only["results"][0]
        .as_object()
        .map(|result| result.keys().collect())
        .unwrap_or_default();
    assert_eq!(fields, ["score", "url"]);
    let first_scores: Value = serde_json::from_slice(
        scores
            .split(|&byte| byte == b'\n')
            .next()
            .unwrap_or_default(),
    )?;
    assert_eq!(first_scores["results"].as_array().map(Vec::len), Some(1));
    assert!(first_scores["results"][0].is_f64());
    Ok(())
}

#[test]
fn a_line_that_is_not_a_query_fails() -> anyhow::Result<()> {
    let (_directory, retriever) = index_of(&[("https://a.com/", "Apple", "")])?;
    let mut output = Vec::new();

    let result = retrieve_queries(
        &retriever,
        Cursor::new("{\"query\": \"apple\"}\n"),
        &mut output,
        5,
        &RetrievalParams::default(),
        Output::Documents,
    );

    assert!(result.is_err());
    Ok(())
}

#[test]
fn an_index_mapped_for_random_reads_retrieves_the_same() -> anyhow::Result<()> {
    let (directory, retriever) = index_of(&[
        ("https://a.com/", "Apple", "Fruit"),
        ("https://b.com/", "Banana", "Apple bread"),
    ])?;
    let random = Retriever::new(&open_index_for_random_reads(directory.path())?)?;

    let expected = urls(&retriever, "apple", RetrievalParams::default())?;
    let actual = urls(&random, "apple", RetrievalParams::default())?;

    assert_eq!(actual, expected);
    assert_eq!(actual.len(), 2);
    Ok(())
}
