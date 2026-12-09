use mwmbl_core::indexer::DocumentState;
use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Clone, Debug)]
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
    pub fn new(url: &str, title: &str, extract: &str, last_crawled: i64) -> Self {
        Self {
            url: url.to_owned(),
            title: title.to_owned(),
            extract: extract.to_owned(),
            score: None,
            term: None,
            state: None,
            last_crawled: Some(last_crawled),
        }
    }
}

#[derive(Serialize, Deserialize, Debug)]
pub struct SendResults {
    results: Vec<SendResult>,
    crawler_version: Option<String>,
    device_name: Option<String>,
    // The server returns the index's documents for the terms submitted, which the crawler
    // no longer sends since it stopped keeping an index of its own.
    include_new_items: bool,
}

impl SendResults {
    pub fn new(
        results: Vec<SendResult>,
        crawler_version: Option<String>,
        device_name: Option<String>,
    ) -> Self {
        Self {
            results,
            crawler_version,
            device_name,
            include_new_items: false,
        }
    }
}

#[derive(Serialize, Deserialize, Debug)]
pub struct PostResultsResponse {
    status: String,
    url: Option<String>,
}

#[cfg(test)]
mod tests {
    use serde_json::Value;

    use super::{PostResultsResponse, SendResult, SendResults};

    // The server's side of these is test/test_rust_crawler_contract.py, which checks the
    // same files against the API's schemas.
    const REQUEST: &str = include_str!("../fixtures/results_request.json");
    const RESPONSE: &str = include_str!("../fixtures/results_response.json");

    #[test]
    fn results_are_sent_in_the_shape_the_server_takes() {
        let results = SendResults::new(
            vec![SendResult::new(
                "https://example.com/rust",
                "Rust ownership explained",
                "How ownership and borrowing work in Rust.",
                1_795_000_000,
            )],
            Some("2.0.0".to_owned()),
            Some("blue-heron".to_owned()),
        );

        let sent = serde_json::to_value(&results).unwrap();
        let expected: Value = serde_json::from_str(REQUEST).unwrap();
        assert_eq!(sent, expected);
    }

    #[test]
    fn the_server_response_is_read() {
        let response: PostResultsResponse = serde_json::from_str(RESPONSE).unwrap();
        assert_eq!(response.status, "ok");
        assert_eq!(response.url, None);
    }
}
