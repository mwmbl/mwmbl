//! The operations of the index server, which holds the index's only writer.
//!
//! Tantivy has no upsert, so `index` reads a URL's stored copy, merges the incoming copies
//! into it and replaces the document. Searches see only what is committed, so the copies
//! written since the last commit are kept in memory, and a URL written twice between commits
//! merges with its first write rather than with the copy on disk.

use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard};
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, anyhow, bail};
use mwmbl_core::blacklist::domain_and_parents;
use serde::{Deserialize, Serialize};
use tantivy::collector::TopDocs;
use tantivy::query::{BooleanQuery, Occur, Query, TermQuery};
use tantivy::schema::{Field, IndexRecordOption, Value};
use tantivy::{Index, IndexReader, IndexWriter, ReloadPolicy, Searcher, TantivyDocument, Term};

use crate::copies::{StoredCopy, merge_copies};
use crate::schema::{IndexFields, set_merge_policy, to_document};

/// A crawled copy of a URL to be indexed.
#[derive(Deserialize, Debug, Clone)]
pub struct IncomingCopy {
    pub url: String,
    #[serde(flatten)]
    pub copy: StoredCopy,
}

/// What `index` did with one URL.
#[derive(Serialize, Debug, PartialEq, Eq)]
pub struct IndexedUrl {
    pub url: String,
    /// The copy the index held before, for comparing crawlers; `None` if the URL is new.
    pub previous: Option<StoredCopy>,
}

/// One document `retrieve` found.
#[derive(Serialize, Debug)]
pub struct RetrievedDocument {
    pub url: String,
    pub title: String,
    pub extract: String,
    pub score: f32,
    pub last_crawled: Option<i64>,
    pub source: Option<i64>,
}

/// The index, its writer and what has been written since the last commit.
pub struct IndexServer {
    fields: IndexFields,
    reader: IndexReader,
    state: Mutex<WriteState>,
}

struct WriteState {
    writer: IndexWriter,
    /// Each URL written since the last commit, with its copy; `None` if it was purged.
    pending: HashMap<String, Option<StoredCopy>>,
    /// The domains purged since the last commit, whose committed documents are still visible.
    purged_domains: Vec<String>,
    /// The last results object replayed into the index, saved with each commit.
    cursor: Option<String>,
    dirty: bool,
}

impl IndexServer {
    /// Takes the index's writer, which tantivy allows only one of.
    ///
    /// # Errors
    ///
    /// Fails if another writer holds the index, or if it can't be read.
    pub fn new(index: &Index, num_threads: usize, heap_bytes: usize) -> anyhow::Result<Self> {
        let fields = IndexFields::from_schema(&index.schema())?;
        let writer = index
            .writer_with_num_threads(num_threads, heap_bytes)
            .context("Could not take the index's writer")?;
        set_merge_policy(&writer);
        let reader = index
            .reader_builder()
            .reload_policy(ReloadPolicy::Manual)
            .try_into()?;
        let cursor = index.load_metas()?.payload;
        let state = WriteState {
            writer,
            pending: HashMap::new(),
            purged_domains: Vec::new(),
            cursor,
            dirty: false,
        };
        Ok(IndexServer {
            fields,
            reader,
            state: Mutex::new(state),
        })
    }

    /// Merges each copy into the URL's stored one and replaces its document. `cursor` names
    /// the results object the copies came from, and is saved with the next commit.
    ///
    /// URLs that don't parse are left out of the result.
    ///
    /// # Errors
    ///
    /// Fails if a stored document can't be read or tantivy can't write.
    pub fn index(
        &self,
        incoming: Vec<IncomingCopy>,
        cursor: Option<String>,
    ) -> anyhow::Result<Vec<IndexedUrl>> {
        let now = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())?;
        let mut copies_by_url: HashMap<String, Vec<StoredCopy>> = HashMap::new();
        for IncomingCopy { url, mut copy } in incoming {
            // The latest crawl's text wins, so a copy dated in the future would always win.
            if copy.last_crawled.is_some_and(|crawled| crawled > now) {
                copy.last_crawled = None;
            }
            copies_by_url.entry(url).or_default().push(copy);
        }

        let mut state = self.lock()?;
        let searcher = self.reader.searcher();
        let mut indexed = Vec::new();
        for (url, copies) in copies_by_url {
            let previous = match state.pending.get(&url) {
                Some(pending) => pending.clone(),
                None if is_on_any(&url, &state.purged_domains) => None,
                None => self.stored_copy(&searcher, &url)?,
            };
            let Some(merged) = merge_copies(previous.iter().cloned().chain(copies).collect())
            else {
                continue;
            };
            let document = match to_document(self.fields, &url, &merged) {
                Ok(document) => document,
                Err(error) => {
                    eprintln!("Skipping {url:?}: {error}");
                    continue;
                }
            };
            // Commits take the same lock, so none can fall between the delete and the add.
            state.writer.delete_term(self.url_term(&url));
            state.writer.add_document(document)?;
            state.pending.insert(url.clone(), Some(merged));
            indexed.push(IndexedUrl { url, previous });
        }
        if cursor.is_some() {
            state.cursor = cursor;
        }
        state.dirty = true;
        Ok(indexed)
    }

    /// Deletes `urls`, and every URL on each of `domains` or their subdomains.
    ///
    /// # Errors
    ///
    /// Fails if the lock is poisoned.
    pub fn purge(&self, urls: &[String], domains: &[String]) -> anyhow::Result<()> {
        let mut state = self.lock()?;
        for url in urls {
            state.writer.delete_term(self.url_term(url));
            state.pending.insert(url.clone(), None);
        }
        for domain in domains {
            state
                .writer
                .delete_term(Term::from_field_text(self.fields.domains, domain));
        }
        for (url, copy) in &mut state.pending {
            if is_on_any(url, domains) {
                *copy = None;
            }
        }
        state.purged_domains.extend_from_slice(domains);
        state.dirty = true;
        Ok(())
    }

    /// The `limit` committed documents with the highest BM25 score for any of `terms` in the
    /// title, URL or extract.
    ///
    /// # Errors
    ///
    /// Fails if tantivy can't search or a document can't be read.
    pub fn retrieve(
        &self,
        terms: &[String],
        limit: usize,
    ) -> anyhow::Result<Vec<RetrievedDocument>> {
        if terms.is_empty() {
            return Ok(Vec::new());
        }
        let text_fields = [
            self.fields.title,
            self.fields.url_tokens,
            self.fields.extract,
        ];
        let clauses: Vec<(Occur, Box<dyn Query>)> = text_fields
            .iter()
            .flat_map(|&field| {
                terms.iter().map(move |term| {
                    let query = TermQuery::new(
                        Term::from_field_text(field, term),
                        IndexRecordOption::WithFreqs,
                    );
                    (Occur::Should, Box::new(query) as Box<dyn Query>)
                })
            })
            .collect();
        let searcher = self.reader.searcher();
        let top = searcher.search(
            &BooleanQuery::new(clauses),
            &TopDocs::with_limit(limit).order_by_score(),
        )?;
        top.into_iter()
            .map(|(score, address)| {
                let document: TantivyDocument = searcher.doc(address)?;
                Ok(RetrievedDocument {
                    url: text(&document, self.fields.url)?,
                    title: text(&document, self.fields.title)?,
                    extract: text(&document, self.fields.extract)?,
                    score,
                    last_crawled: int(&document, self.fields.last_crawled),
                    source: int(&document, self.fields.source),
                })
            })
            .collect()
    }

    /// Commits what has been written, with the cursor as the commit's payload, and makes it
    /// searchable. Does nothing if nothing has been written.
    ///
    /// # Errors
    ///
    /// Fails if tantivy can't commit or reload.
    pub fn commit(&self) -> anyhow::Result<()> {
        let mut state = self.lock()?;
        if !state.dirty {
            return Ok(());
        }
        let cursor = state.cursor.clone();
        let mut prepared = state.writer.prepare_commit()?;
        if let Some(cursor) = cursor {
            prepared.set_payload(&cursor);
        }
        prepared.commit()?;
        self.reader.reload()?;
        state.pending.clear();
        state.purged_domains.clear();
        state.dirty = false;
        Ok(())
    }

    /// The cursor of the last commit, from which to replay results after a crash.
    ///
    /// # Errors
    ///
    /// Fails if the index's metadata can't be read.
    pub fn committed_cursor(&self) -> anyhow::Result<Option<String>> {
        Ok(self.reader.searcher().index().load_metas()?.payload)
    }

    fn lock(&self) -> anyhow::Result<MutexGuard<'_, WriteState>> {
        self.state
            .lock()
            .map_err(|_| anyhow!("A write panicked while holding the writer"))
    }

    fn url_term(&self, url: &str) -> Term {
        Term::from_field_text(self.fields.url, url)
    }

    fn stored_copy(&self, searcher: &Searcher, url: &str) -> anyhow::Result<Option<StoredCopy>> {
        let query = TermQuery::new(self.url_term(url), IndexRecordOption::Basic);
        let Some((_, address)) = searcher
            .search(&query, &TopDocs::with_limit(1).order_by_score())?
            .into_iter()
            .next()
        else {
            return Ok(None);
        };
        let document: TantivyDocument = searcher.doc(address)?;
        let user_ids = document
            .get_all(self.fields.user_ids)
            .filter_map(|value| value.as_i64())
            .map(i32::try_from)
            .collect::<Result<_, _>>()?;
        Ok(Some(StoredCopy {
            title: text(&document, self.fields.title)?,
            extract: text(&document, self.fields.extract)?,
            user_ids,
            last_crawled: int(&document, self.fields.last_crawled),
            source: int(&document, self.fields.source),
        }))
    }
}

/// Whether `url` is on one of `domains` or a subdomain of one.
fn is_on_any(url: &str, domains: &[String]) -> bool {
    url::Url::parse(url).is_ok_and(|parsed| {
        parsed.host_str().is_some_and(|host| {
            domain_and_parents(host)
                .iter()
                .any(|parent| domains.iter().any(|domain| domain == parent))
        })
    })
}

fn text(document: &TantivyDocument, field: Field) -> anyhow::Result<String> {
    let Some(text) = document.get_first(field).and_then(|value| value.as_str()) else {
        bail!("A stored document has no text in a field every document has");
    };
    Ok(text.to_owned())
}

fn int(document: &TantivyDocument, field: Field) -> Option<i64> {
    document.get_first(field).and_then(|value| value.as_i64())
}
