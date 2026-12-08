use mwmbl_core::indexer::{Document, DocumentState};
use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Debug)]
pub struct SendResult {
    url: String,
    title: String,
    extract: String,
    score: Option<f32>,
    term: Option<String>,
    state: Option<DocumentState>,
    last_crawled: Option<i64>,
}

impl SendResult {
    pub fn new(doc: &Document) -> Self {
        Self {
            url: doc.url().to_owned(),
            title: doc.title().to_owned(),
            extract: doc.extract().to_owned(),
            score: doc.score(),
            term: doc.term().cloned(),
            state: doc.state().cloned(),
            last_crawled: doc.last_crawled(),
        }
    }
}

#[derive(Serialize, Deserialize, Debug)]
pub struct SendResults {
    results: Vec<SendResult>,
    crawler_version: Option<String>,
    device_name: Option<String>,
    include_new_items: Option<bool>,
}

impl SendResults {
    pub fn new(
        results: Vec<SendResult>,
        crawler_version: Option<String>,
        device_name: Option<String>,
        include_new_items: Option<bool>,
    ) -> Self {
        Self {
            results,
            crawler_version,
            device_name,
            include_new_items,
        }
    }
}

#[cfg(test)]
mod tests {
    use mwmbl_core::indexer::{Document, DocumentState};
    use serde_json::Value;

    use super::{SendResult, SendResults};

    // The server's side of this is test/test_rust_crawler_contract.py, which checks the
    // same file against the API's schema.
    const REQUEST: &str = include_str!("../fixtures/results_request.json");

    #[test]
    fn results_are_sent_in_the_shape_the_server_takes() {
        let document = Document::new(
            "Rust ownership explained".to_owned(),
            "https://example.com/rust".to_owned(),
            "How ownership and borrowing work in Rust.".to_owned(),
            Some(1.5),
            Some("rust".to_owned()),
            Some(DocumentState::FromUser),
            Some(vec![3]),
            Some(1_795_000_000),
            None,
        );
        let results = SendResults::new(
            vec![SendResult::new(&document)],
            Some("2.0.0".to_owned()),
            Some("blue-heron".to_owned()),
            Some(true),
        );

        let sent = serde_json::to_value(&results).unwrap();
        let expected: Value = serde_json::from_str(REQUEST).unwrap();
        assert_eq!(sent, expected);
    }
}
