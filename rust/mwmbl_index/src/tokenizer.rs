//! A tantivy tokenizer that splits text exactly as `mwmbl_core::tokenizer::tokenize` does, so
//! the index, the crawler and the queries all agree on what a token is.

use mwmbl_core::tokenizer::tokenize;
use tantivy::tokenizer::{RemoveLongFilter, TextAnalyzer, Token, TokenStream, Tokenizer};

/// The name the tokenizer is registered under, which the schema's text fields refer to.
pub const TOKENIZER_NAME: &str = "mwmbl";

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
        MwmblTokenStream {
            tokens: tokenize(text).into_iter(),
            token: Token::default(),
        }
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
