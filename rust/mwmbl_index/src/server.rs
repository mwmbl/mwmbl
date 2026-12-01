//! The operations of the index server, which holds the index's only writer.
//!
//! Tantivy has no upsert, so `index` reads a URL's stored copy, merges the incoming copies
//! into it and replaces the document. Searches see only what is committed, so the copies
//! written since the last commit are kept in memory, and a URL written twice between commits
//! merges with its first write rather than with the copy on disk.

use std::collections::{HashMap, HashSet};
use std::sync::{Mutex, MutexGuard};
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, anyhow, bail};
use serde::{Deserialize, Serialize};
use tantivy::collector::TopDocs;
use tantivy::query::TermQuery;
use tantivy::schema::{IndexRecordOption, Value};
use tantivy::{Index, IndexWriter, Searcher, TantivyDocument, Term};

use crate::copies::{StoredCopy, merge_copies};
use crate::retrieve::{RetrievalParams, RetrievedDocument, Retriever, int, text};
use crate::schema::{IndexFields, set_merge_policy, to_document, url_domains};

/// The most copies `index` takes in one call. Each URL may need a disk read while it holds
/// the writer.
pub const MAX_INDEXED: usize = 10_000;

/// A crawled copy of a URL to be indexed.
#[derive(Deserialize, Debug)]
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

/// The index, its writer and what has been written since the last commit.
pub struct IndexServer {
    fields: IndexFields,
    retriever: Retriever,
    state: Mutex<WriteState>,
}

struct WriteState {
    writer: IndexWriter,
    /// Each URL written since the last commit, with its copy; `None` if it was purged.
    pending: HashMap<String, Option<StoredCopy>>,
    /// The domains purged since the last commit, whose committed documents are still visible.
    purged_domains: HashSet<String>,
    /// The upload time of the latest results written, in seconds since the epoch, saved with
    /// each commit. Results arrive out of order, so replay starts a margin before it.
    results_time: Option<i64>,
    dirty: bool,
}

impl IndexServer {
    /// Takes the index's writer, which tantivy allows only one of.
    ///
    /// # Errors
    ///
    /// Fails if another writer holds the index, if it can't be read, or if its schema lacks a
    /// field.
    pub fn new(index: &Index, num_threads: usize, heap_bytes: usize) -> anyhow::Result<Self> {
        let fields = IndexFields::from_schema(&index.schema())?;
        let writer = index
            .writer_with_num_threads(num_threads, heap_bytes)
            .context("Could not take the index's writer")?;
        set_merge_policy(&writer);
        let retriever = Retriever::new(index)?;
        let results_time = committed_results_time(index)?;
        let state = WriteState {
            writer,
            pending: HashMap::new(),
            purged_domains: HashSet::new(),
            results_time,
            dirty: false,
        };
        Ok(IndexServer {
            fields,
            retriever,
            state: Mutex::new(state),
        })
    }

    /// Merges each copy into the URL's stored one and replaces its document. `results_time`
    /// is the upload time of the results the copies came from; the latest is saved with the
    /// next commit.
    ///
    /// URLs that don't parse are left out of the result.
    ///
    /// # Errors
    ///
    /// Fails if there are more than [`MAX_INDEXED`] copies, if a stored document can't be
    /// read, if tantivy can't write, or if the clock is before 1970.
    pub fn index(
        &self,
        incoming: Vec<IncomingCopy>,
        results_time: Option<i64>,
    ) -> anyhow::Result<Vec<IndexedUrl>> {
        if incoming.len() > MAX_INDEXED {
            bail!("{} copies is more than {MAX_INDEXED}", incoming.len());
        }
        let copies_by_url = group_by_url(incoming)?;
        let mut state = self.lock()?;
        // Before writing, so that a write that fails partway is still committed.
        state.dirty = true;
        let searcher = self.retriever.searcher();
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
        state.results_time = state.results_time.max(results_time);
        Ok(indexed)
    }

    /// Deletes `urls`, and every URL on each of `domains` or their subdomains.
    ///
    /// # Errors
    ///
    /// Fails only if tantivy panicked during an earlier write, poisoning the writer's lock.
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
        state.purged_domains.extend(domains.iter().cloned());
        let WriteState {
            pending,
            purged_domains,
            ..
        } = &mut *state;
        for (url, copy) in pending {
            if is_on_any(url, purged_domains) {
                *copy = None;
            }
        }
        state.dirty = true;
        Ok(())
    }

    /// The `limit` committed documents with the highest score for any of the tokens of
    /// `terms` in the title, URL or extract. See [`Retriever::retrieve`].
    ///
    /// # Errors
    ///
    /// Fails as [`Retriever::retrieve`] does.
    pub fn retrieve(
        &self,
        terms: &[String],
        limit: usize,
        params: &RetrievalParams,
    ) -> anyhow::Result<Vec<RetrievedDocument>> {
        self.retriever.retrieve(terms, limit, params)
    }

    /// Commits what has been written, with the latest results time as the commit's payload,
    /// and makes it searchable. With nothing written, only reloads, so that searches move on
    /// to merged segments and the merged-away files can be deleted.
    ///
    /// # Errors
    ///
    /// Fails if tantivy can't commit or reload.
    pub fn commit(&self) -> anyhow::Result<()> {
        let mut guard = self.lock()?;
        let state = &mut *guard;
        if !state.dirty {
            self.retriever.reload()?;
            return Ok(());
        }
        let mut prepared = state.writer.prepare_commit()?;
        if let Some(results_time) = state.results_time {
            prepared.set_payload(&results_time.to_string());
        }
        prepared.commit()?;
        self.retriever.reload()?;
        state.pending.clear();
        state.purged_domains.clear();
        state.dirty = false;
        Ok(())
    }

    /// The latest results time of the last commit, from which to replay results after a
    /// crash.
    ///
    /// # Errors
    ///
    /// Fails if the index's metadata can't be read or its payload isn't a time.
    pub fn committed_results_time(&self) -> anyhow::Result<Option<i64>> {
        committed_results_time(self.retriever.searcher().index())
    }

    fn lock(&self) -> anyhow::Result<MutexGuard<'_, WriteState>> {
        self.state
            .lock()
            .map_err(|_| anyhow!("Tantivy panicked while holding the writer"))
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
            .map(|value| {
                let user_id = value
                    .as_i64()
                    .context("A stored user id isn't an integer")?;
                Ok(i32::try_from(user_id)?)
            })
            .collect::<anyhow::Result<_>>()?;
        Ok(Some(StoredCopy {
            title: text(&document, self.fields.title)?,
            extract: text(&document, self.fields.extract)?,
            user_ids,
            last_crawled: int(&document, self.fields.last_crawled),
            source: int(&document, self.fields.source),
        }))
    }
}

/// The incoming copies of each URL. The latest crawl's text wins, so a copy dated in the
/// future, which would always win, loses its crawl time.
fn group_by_url(incoming: Vec<IncomingCopy>) -> anyhow::Result<HashMap<String, Vec<StoredCopy>>> {
    let now = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs())?;
    let mut copies_by_url: HashMap<String, Vec<StoredCopy>> = HashMap::new();
    let mut future_crawls = 0;
    for IncomingCopy { url, mut copy } in incoming {
        if copy.last_crawled.is_some_and(|crawled| crawled > now) {
            copy.last_crawled = None;
            future_crawls += 1;
        }
        copies_by_url.entry(url).or_default().push(copy);
    }
    if future_crawls > 0 {
        eprintln!("Dropped the crawl time of {future_crawls} copies dated in the future");
    }
    Ok(copies_by_url)
}

fn committed_results_time(index: &Index) -> anyhow::Result<Option<i64>> {
    let Some(payload) = index.load_metas()?.payload else {
        return Ok(None);
    };
    let results_time = payload
        .parse()
        .with_context(|| format!("The commit's payload {payload:?} isn't a time"))?;
    Ok(Some(results_time))
}

/// Whether `url` is on one of `domains` or a subdomain of one. A URL without a host can't be
/// in the index, so it is on none.
fn is_on_any(url: &str, domains: &HashSet<String>) -> bool {
    url_domains(url)
        .is_ok_and(|url_domains| url_domains.iter().any(|domain| domains.contains(domain)))
}
