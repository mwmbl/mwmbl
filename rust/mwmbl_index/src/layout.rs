//! Experimental layouts of the index, for measuring how the layout changes the reads each
//! query makes (#717). Production builds only [`Layout::Fields`], the schema in
//! [`crate::schema`].

use std::path::Path;

use anyhow::Context;
use mwmbl_core::index::prepare_url_for_tokenizing;
use tantivy::schema::{
    FAST, Field, INDEXED, IndexRecordOption, JsonObjectOptions, STORED, STRING, Schema,
    TextFieldIndexing, TextOptions,
};
use tantivy::{Index, TantivyDocument};

use crate::copies::StoredCopy;
use crate::schema::{IndexFields, create_index, register_tokenizer, to_document, url_domains};
use crate::tokenizer::TOKENIZER_NAME;

/// How the searched text is laid out.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, clap::ValueEnum)]
pub enum Layout {
    /// Production's: the title, URL tokens and extract are each a searched field.
    #[default]
    Fields,
    /// Experimental: one searched field, `text`, holds the title, the URL's tokens and the
    /// extract, so a query term has one posting list and one field norm per document rather
    /// than three. The title and extract are only stored.
    Combined,
}

/// Makes the document for a URL in a layout.
pub enum DocumentBuilder {
    Fields(IndexFields),
    Combined(CombinedFields),
}

/// The fields of the combined layout.
#[derive(Clone, Copy)]
pub struct CombinedFields {
    url: Field,
    domains: Field,
    title: Field,
    extract: Field,
    text: Field,
    last_crawled: Field,
    source: Field,
    user_ids: Field,
}

impl Layout {
    /// A new, empty index in `directory`, which must exist and be empty.
    ///
    /// # Errors
    ///
    /// Fails if the directory doesn't exist or already holds an index.
    pub fn create_index(self, directory: &Path) -> anyhow::Result<Index> {
        match self {
            Layout::Fields => create_index(directory),
            Layout::Combined => {
                let index = Index::create_in_dir(directory, combined_schema())
                    .with_context(|| format!("Could not create {}", directory.display()))?;
                register_tokenizer(&index);
                Ok(index)
            }
        }
    }

    /// The builder of documents for `schema`, which must be this layout's.
    ///
    /// # Errors
    ///
    /// Fails if `schema` lacks one of the layout's fields.
    pub fn document_builder(self, schema: &Schema) -> anyhow::Result<DocumentBuilder> {
        Ok(match self {
            Layout::Fields => DocumentBuilder::Fields(IndexFields::from_schema(schema)?),
            Layout::Combined => DocumentBuilder::Combined(CombinedFields {
                url: schema.get_field("url")?,
                domains: schema.get_field("domains")?,
                title: schema.get_field("title")?,
                extract: schema.get_field("extract")?,
                text: schema.get_field("text")?,
                last_crawled: schema.get_field("last_crawled")?,
                source: schema.get_field("source")?,
                user_ids: schema.get_field("user_ids")?,
            }),
        })
    }
}

impl DocumentBuilder {
    /// The document for `url`.
    ///
    /// # Errors
    ///
    /// Fails as [`to_document`] does.
    pub fn document(&self, url: &str, copy: &StoredCopy) -> anyhow::Result<TantivyDocument> {
        let fields = match self {
            DocumentBuilder::Fields(fields) => return to_document(*fields, url, copy),
            DocumentBuilder::Combined(fields) => fields,
        };
        let mut document = TantivyDocument::new();
        document.add_text(fields.url, url);
        for domain in url_domains(url)? {
            document.add_text(fields.domains, domain);
        }
        document.add_text(fields.title, &copy.title);
        document.add_text(fields.extract, &copy.extract);
        document.add_text(fields.text, &copy.title);
        document.add_text(fields.text, prepare_url_for_tokenizing(url));
        document.add_text(fields.text, &copy.extract);
        if let Some(last_crawled) = copy.last_crawled {
            document.add_i64(fields.last_crawled, last_crawled);
        }
        if let Some(source) = copy.source {
            document.add_i64(fields.source, source);
        }
        for &user_id in &copy.user_ids {
            document.add_i64(fields.user_ids, i64::from(user_id));
        }
        Ok(document)
    }
}

/// Production's schema with the three searched fields replaced by `text`. Written out
/// rather than derived from `build_schema`, so that changing one can't change the other.
fn combined_schema() -> Schema {
    let indexing = TextFieldIndexing::default()
        .set_tokenizer(TOKENIZER_NAME)
        .set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let attrs = JsonObjectOptions::default()
        .set_stored()
        .set_fast("raw")
        .set_indexing_options(TextFieldIndexing::default().set_tokenizer("raw"));

    let mut builder = Schema::builder();
    builder.add_text_field("url", STRING | STORED);
    builder.add_text_field("domains", STRING | FAST);
    builder.add_text_field("title", STORED);
    builder.add_text_field("extract", STORED);
    builder.add_text_field(
        "text",
        TextOptions::default().set_indexing_options(indexing),
    );
    builder.add_i64_field("last_crawled", FAST | STORED);
    builder.add_i64_field("source", INDEXED | STORED);
    builder.add_i64_field("user_ids", STORED);
    builder.add_json_field("attrs", attrs);
    builder.build()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::schema::build_schema;

    #[test]
    fn the_combined_schema_differs_only_in_its_searched_fields() {
        let names = |schema: &Schema| -> Vec<String> {
            schema
                .fields()
                .map(|(_, entry)| entry.name().to_owned())
                .collect()
        };
        let production = names(&build_schema());
        let combined = names(&combined_schema());

        let production_only: Vec<&String> = production
            .iter()
            .filter(|name| !combined.contains(name))
            .collect();
        let combined_only: Vec<&String> = combined
            .iter()
            .filter(|name| !production.contains(name))
            .collect();
        assert_eq!(production_only, ["url_tokens"]);
        assert_eq!(combined_only, ["text"]);
    }
}
