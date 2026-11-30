//! A tantivy tokenizer that splits text exactly as `mwmbl_core::tokenizer::tokenize` does, so
//! the index, the crawler and the queries all agree on what a token is.

use mwmbl_core::index::prepare_url_for_tokenizing;
use mwmbl_core::tokenizer::tokenize;
use tantivy::tokenizer::{RemoveLongFilter, TextAnalyzer, Token, TokenStream, Tokenizer};

/// The name the tokenizer is registered under, which the schema's text fields refer to.
pub const TOKENIZER_NAME: &str = "mwmbl";

/// The name the URL tokenizer is registered under.
pub const URL_TOKENIZER_NAME: &str = "mwmbl_url";

/// Longer tokens are nearly all hashes, ids and base64, which nobody searches for and which
/// bloat the term dictionary. Long enough for most of a URL slug.
const MAX_TOKEN_BYTES: usize = 64;

/// Splits text with `mwmbl_core::tokenizer::tokenize`.
#[derive(Clone, Default)]
pub struct MwmblTokenizer;

/// The tokens of one text. `tokenize` gives no offsets, and nothing reads them: the text
/// fields are searched, not highlighted.
pub struct MwmblTokenStream {
    tokens: std::vec::IntoIter<String>,
    token: Token,
}

impl Tokenizer for MwmblTokenizer {
    type TokenStream<'a> = MwmblTokenStream;

    fn token_stream<'a>(&'a mut self, text: &'a str) -> MwmblTokenStream {
        MwmblTokenStream::new(tokenize(text))
    }
}

impl MwmblTokenStream {
    fn new(tokens: Vec<String>) -> MwmblTokenStream {
        MwmblTokenStream {
            tokens: tokens.into_iter(),
            token: Token::default(),
        }
    }
}

/// Splits a URL as the crawler's index does: `prepare_url_for_tokenizing`, then `tokenize`.
/// Done by the tokenizer rather than when building a document, so that the bulk load and
/// live upserts can't prepare URLs differently.
#[derive(Clone, Default)]
pub struct MwmblUrlTokenizer;

impl Tokenizer for MwmblUrlTokenizer {
    type TokenStream<'a> = MwmblTokenStream;

    fn token_stream<'a>(&'a mut self, url: &'a str) -> MwmblTokenStream {
        MwmblTokenStream::new(tokenize(&prepare_url_for_tokenizing(url)))
    }
}

impl TokenStream for MwmblTokenStream {
    fn advance(&mut self) -> bool {
        let Some(text) = self.tokens.next() else {
            return false;
        };
        // Token::default() starts at usize::MAX so that the first token wraps to 0.
        self.token.position = self.token.position.wrapping_add(1);
        self.token.text = text;
        true
    }

    fn token(&self) -> &Token {
        &self.token
    }

    fn token_mut(&mut self) -> &mut Token {
        &mut self.token
    }
}

/// The analyzer to register as [`TOKENIZER_NAME`], and to tokenize queries with.
#[must_use]
pub fn mwmbl_analyzer() -> TextAnalyzer {
    TextAnalyzer::builder(MwmblTokenizer)
        .filter(RemoveLongFilter::limit(MAX_TOKEN_BYTES))
        .build()
}

/// The analyzer to register as [`URL_TOKENIZER_NAME`], and to tokenize URLs with.
#[must_use]
pub fn mwmbl_url_analyzer() -> TextAnalyzer {
    TextAnalyzer::builder(MwmblUrlTokenizer)
        .filter(RemoveLongFilter::limit(MAX_TOKEN_BYTES))
        .build()
}
