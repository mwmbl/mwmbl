use std::{
    cmp::{Reverse, max},
    collections::{HashMap, HashSet},
    fs::{self, File, TryLockError},
    hash::Hash,
    io::{Read, Write},
    path::Path,
    sync::Arc,
    time::Instant,
};

use anyhow::{Context, bail};
use futures_util::future::join_all;
use serde::{Deserialize, Serialize, Serializer, ser::SerializeSeq};
use serde_json::Value;
use tokio::sync::oneshot;

use crate::{
    agreement::{Agreement, StoredCopy},
    blacklist_providers::BlacklistProvider,
    constants::{INDEX_VERSION, ITEM_FACTORY, METADATA_CONSTANT, METADATA_SIZE, PAGE_SIZE},
    index::{PageIoError, pack_page, tokenize_document},
    partition::{PageRequest, Partitions},
    rank::Ranker,
    tokenizer::clean_unicode,
};

/// Defines an enum the API and the index pages carry as its integer value, as the Python
/// side writes it. Serde's default for an enum is its variant name, which the server
/// neither sends nor accepts.
macro_rules! integer_enum {
    ($(#[$meta:meta])* $name:ident { $($variant:ident = $value:literal,)+ }) => {
        $(#[$meta])*
        #[derive(Clone, Serialize, Deserialize, Debug, PartialEq, Eq)]
        #[serde(try_from = "i64", into = "i64")]
        pub enum $name {
            $($variant = $value,)+
        }

        impl From<$name> for i64 {
            fn from(value: $name) -> i64 {
                value as i64
            }
        }

        impl TryFrom<i64> for $name {
            type Error = String;

            fn try_from(value: i64) -> Result<Self, Self::Error> {
                match value {
                    $($value => Ok($name::$variant),)+
                    _ => Err(format!("{value} is not a {}", stringify!($name))),
                }
            }
        }
    };
}

/// A state or source as the integer a page holds, kept as it is when this build doesn't know
/// it, as an older build sees one added since. It reads as None from `Document`'s accessors,
/// and is written back unchanged, so a merge never erases a newer state or source.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Coded<T> {
    Known(T),
    Unknown(i64),
}

impl<T> Coded<T> {
    fn known(&self) -> Option<&T> {
        match self {
            Coded::Known(value) => Some(value),
            Coded::Unknown(_) => None,
        }
    }
}

impl<T: Clone + Into<i64>> Serialize for Coded<T> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let value = match self {
            Coded::Known(known) => known.clone().into(),
            Coded::Unknown(value) => *value,
        };
        serializer.serialize_i64(value)
    }
}

impl<'de, T: TryFrom<i64>> Deserialize<'de> for Coded<T> {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = i64::deserialize(deserializer)?;
        Ok(T::try_from(value).map_or(Coded::Unknown(value), Coded::Known))
    }
}

integer_enum!(
    /// The state of the document in the index. A value of None indicates an organic search result
    DocumentState {
        SyncedWithMainIndex = -2,
        DELETED = -1,
        FromUser = 2,
        FromGoogle = 3,
        FromWiki = 4,
        OrganicApproved = 7,
        FromUserApproved = 8,
        FromGoogleApproved = 9,
        FromWikiApproved = 10,
    }
);

integer_enum!(DocumentSource {
    Wikipedia = 1,
    Staan = 2,
    StaanIndexed = 3,
    Widget = 4,
    CommonsPublicDomain = 100,
    CommonsCc0 = 101,
    CommonsCcBy2_0 = 102,
    CommonsCcBy2_5 = 103,
    CommonsCcBy3_0 = 104,
    CommonsCcBy4_0 = 105,
    CommonsCcBySa2_0 = 106,
    CommonsCcBySa2_5 = 107,
    CommonsCcBySa3_0 = 108,
    CommonsCcBySa4_0 = 109,
    CommonsOther = 110,
});

/// `default` on the optional fields because Python writes a document to a page as a tuple
/// with its trailing Nones cut off, so a page item has anywhere from three to nine elements.
#[derive(Clone, Serialize, Deserialize, Debug, Default)]
pub struct Document {
    title: String,
    url: String,
    extract: String,
    #[serde(default)]
    score: Option<f32>,
    #[serde(default)]
    term: Option<String>,
    #[serde(default)]
    state: Option<Coded<DocumentState>>,
    #[serde(default)]
    user_ids: Option<Vec<i32>>,
    #[serde(default)]
    last_crawled: Option<i64>,
    #[serde(default)]
    source: Option<Coded<DocumentSource>>,
    /// The elements a page item from a newer build has after the nine this one knows, kept
    /// to be written back unchanged. The API carries them as `extra`, so a client's
    /// conditional write of a page it read keeps them too.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    extra: Vec<Value>,
}

#[derive(Debug, Clone)]
pub enum IndexMode {
    READ,
    WRITE,
}

/// What opening an index for writing does when another process holds its lock.
#[derive(Debug, Clone, Copy)]
pub enum LockPolicy {
    /// Fail at once, as the crawler does: two crawlers must not share an index.
    Fail,
    /// Accept requests at once and apply them once the lock is taken, as the index server
    /// does while the container it replaces finishes its writes.
    Wait,
}

impl Document {
    #[allow(clippy::too_many_arguments)]
    #[must_use]
    pub fn new(
        title: String,
        url: String,
        extract: String,
        score: Option<f32>,
        term: Option<String>,
        state: Option<DocumentState>,
        user_ids: Option<Vec<i32>>,
        last_crawled: Option<i64>,
        source: Option<DocumentSource>,
    ) -> Self {
        Self {
            title,
            url,
            extract,
            score,
            term,
            state: state.map(Coded::Known),
            user_ids,
            last_crawled,
            source: source.map(Coded::Known),
            extra: Vec::new(),
        }
    }

    #[must_use]
    pub fn title(&self) -> &str {
        &self.title
    }

    #[must_use]
    pub fn url(&self) -> &str {
        &self.url
    }

    #[must_use]
    pub fn extract(&self) -> &str {
        &self.extract
    }

    #[must_use]
    pub fn score(&self) -> Option<f32> {
        self.score
    }

    #[must_use]
    pub fn term(&self) -> Option<&String> {
        self.term.as_ref()
    }

    #[must_use]
    pub fn state(&self) -> Option<&DocumentState> {
        self.state.as_ref().and_then(Coded::known)
    }

    #[must_use]
    pub fn user_ids(&self) -> Option<&Vec<i32>> {
        self.user_ids.as_ref()
    }

    #[must_use]
    pub fn last_crawled(&self) -> Option<i64> {
        self.last_crawled
    }

    #[must_use]
    pub fn source(&self) -> Option<&DocumentSource> {
        self.source.as_ref().and_then(Coded::known)
    }
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct TinyIndexMetadata {
    version: i32,
    page_size: usize,
    num_pages: usize,
    item_factory: String,
}

impl TinyIndexMetadata {
    fn new(page_size: usize, num_pages: usize) -> TinyIndexMetadata {
        TinyIndexMetadata {
            version: INDEX_VERSION,
            page_size,
            num_pages,
            item_factory: ITEM_FACTORY.to_owned(),
        }
    }
    fn to_bytes(&self) -> Result<[u8; METADATA_SIZE!()], PageIoError> {
        let mut bytes: [u8; METADATA_SIZE!()] = [0; METADATA_SIZE!()];
        if let Some(slice) = bytes.get_mut(..METADATA_CONSTANT.len()) {
            slice.copy_from_slice(METADATA_CONSTANT);
        } else {
            return Err(PageIoError::Unreadable(format!(
                "METADATA_CONSTANT is too big for page size ({})",
                METADATA_SIZE!()
            )));
        }
        let json = serde_json::to_string(self).map_err(|err| PageIoError::Io(err.into()))?;

        if let Some(slice) =
            bytes.get_mut(METADATA_CONSTANT.len()..METADATA_CONSTANT.len() + json.len())
        {
            slice.copy_from_slice(json.as_bytes());
        } else {
            return Err(PageIoError::Unreadable(format!(
                "Metadata is too big for page size ({})",
                METADATA_SIZE!()
            )));
        }
        Ok(bytes)
    }
    fn from_bytes(bytes: &[u8]) -> Result<TinyIndexMetadata, PageIoError> {
        if !bytes.starts_with(METADATA_CONSTANT) {
            return Err(PageIoError::Unreadable(
                "This doesn't seem to be an index file".to_owned(),
            ));
        }
        if let Some(slice) = bytes.get(METADATA_CONSTANT.len()..) {
            let json: Vec<u8> = slice.iter().copied().take_while(|e| *e != 0).collect();
            serde_json::from_slice(json.as_slice()).map_err(|err| PageIoError::Io(err.into()))
        } else {
            Err(PageIoError::Unreadable(
                "Not enought bytes for TinyIndexMetadata".to_owned(),
            ))
        }
    }
}

/// A handle on an index file. Each page belongs to one of the index's owner threads, which
/// does every read and write of it, so pages need no locks. Clones share the threads, which
/// stop when the last clone is dropped.
#[derive(Clone)]
pub struct TinyIndex {
    mode: IndexMode,
    metadata: Arc<TinyIndexMetadata>,
    partitions: Arc<Partitions>,
}

impl TinyIndex {
    /// Opens the index at `path`, with `num_threads` owner threads for its pages.
    ///
    /// In `WRITE` mode it takes an exclusive `flock` on the whole file, held while any clone
    /// is alive, so only one process ever writes the index.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be read, isn't an index, `num_threads` is zero, or, in `WRITE`
    /// mode, another process has the index open for writing.
    pub fn from_file(
        path: &Path,
        mode: IndexMode,
        num_threads: usize,
    ) -> anyhow::Result<TinyIndex> {
        Self::open(path, mode, num_threads, LockPolicy::Fail)
    }

    /// Opens the index at `path` for writing, as `from_file` does in `WRITE` mode, but with
    /// `policy` deciding what happens while another process holds its lock. With `Wait`,
    /// requests queue until the owner threads have taken it.
    ///
    /// # Errors
    ///
    /// Fails as `from_file` does.
    pub fn open_writer(
        path: &Path,
        num_threads: usize,
        policy: LockPolicy,
    ) -> anyhow::Result<TinyIndex> {
        Self::open(path, IndexMode::WRITE, num_threads, policy)
    }

    fn open(
        path: &Path,
        mode: IndexMode,
        num_threads: usize,
        policy: LockPolicy,
    ) -> anyhow::Result<TinyIndex> {
        let mut file = File::open(path)?;
        let mut metadata_bytes: [u8; 4096] = [0; METADATA_SIZE!()];
        file.read_exact(&mut metadata_bytes)?;

        let metadata = TinyIndexMetadata::from_bytes(&metadata_bytes)?;
        if metadata.item_factory != ITEM_FACTORY {
            bail!(
                "Metadata item factory '{}' in the index does not match the passed item factory: '{}",
                metadata.item_factory,
                ITEM_FACTORY
            );
        }
        let file = File::options()
            .read(true)
            .write(matches!(mode, IndexMode::WRITE))
            .open(path)?;
        let wait_for_lock = matches!(mode, IndexMode::WRITE) && matches!(policy, LockPolicy::Wait);
        if matches!(mode, IndexMode::WRITE) && matches!(policy, LockPolicy::Fail) {
            match file.try_lock() {
                Ok(()) => {}
                Err(TryLockError::WouldBlock) => bail!(
                    "Index file '{}' is already open for writing by another process",
                    path.display()
                ),
                Err(TryLockError::Error(error)) => {
                    return Err(error).context("Could not lock the index file");
                }
            }
        }
        let partitions = Partitions::start(
            &Arc::new(file),
            metadata.page_size,
            metadata.num_pages,
            num_threads,
            wait_for_lock,
        )?;

        Ok(Self {
            mode,
            metadata: Arc::new(metadata),
            partitions: Arc::new(partitions),
        })
    }
    fn create(path: &Path, num_pages: usize, overwrite: bool) -> anyhow::Result<TinyIndex> {
        if path.is_file() && !overwrite {
            bail!("Index file '{}' already exists", path.display());
        }
        let metadata = TinyIndexMetadata::new(METADATA_SIZE!(), num_pages);
        let bytes = metadata.to_bytes()?;

        let page_bytes = pack_page::<Value>(PAGE_SIZE!(), &[])?;

        let mut file = File::create(path)?;
        file.write_all(&bytes)?;
        for _ in 0..num_pages {
            file.write_all(&page_bytes.0)?;
        }
        file.flush()?;
        drop(file);
        Self::from_file(path, IndexMode::READ, 1)
    }
    fn validate(&self, num_pages: usize, page_size: usize) -> anyhow::Result<()> {
        if self.metadata.num_pages != num_pages || self.metadata.page_size != page_size {
            bail!(
                "Existing index page sizes ({}) or number of pages ({}) do not match",
                self.metadata.num_pages,
                self.metadata.page_size
            );
        }
        Ok(())
    }

    /// The documents on `term`'s page that belong to it.
    ///
    /// # Errors
    ///
    /// Fails if the page can't be read or doesn't decode, or its owner thread has stopped.
    pub async fn retrieve(&self, term: &str) -> anyhow::Result<Vec<Document>> {
        let page = self.get_key_page_index(term);
        let (reply, receiver) = oneshot::channel();
        self.partitions.send(PageRequest::Retrieve {
            page,
            term: term.to_owned(),
            reply,
        })?;
        let documents = receiver.await.context("The index owner thread stopped")??;
        Ok(documents)
    }

    /// The documents on page `page`, and its version for `write_page_if`. A page that
    /// doesn't decode reads as empty, so a write against its version resets it.
    ///
    /// # Errors
    ///
    /// Fails if the page isn't in the index, can't be read, or its owner thread has stopped.
    pub async fn read_page(&self, page: usize) -> anyhow::Result<VersionedPage> {
        let (reply, receiver) = oneshot::channel();
        self.partitions
            .send(PageRequest::ReadPage { page, reply })?;
        let page = receiver.await.context("The index owner thread stopped")??;
        Ok(page)
    }

    /// Writes as many of `documents` as fit over page `page`, best first, if it is still at
    /// `if_version`. Otherwise nothing is written and it returns `Conflict`.
    ///
    /// # Errors
    ///
    /// Fails if the index is read only, the page isn't in it, can't be read or written, or
    /// the documents won't pack, or if its owner thread has stopped.
    pub async fn write_page_if(
        &self,
        page: usize,
        documents: Vec<Document>,
        if_version: u64,
    ) -> anyhow::Result<ConditionalWrite> {
        if matches!(self.mode, IndexMode::READ) {
            bail!("Index is in read only mode");
        }
        let (reply, receiver) = oneshot::channel();
        self.partitions.send(PageRequest::WritePage {
            page,
            docs: documents,
            if_version,
            reply,
        })?;
        let written = receiver.await.context("The index owner thread stopped")??;
        Ok(written)
    }

    #[must_use]
    pub fn num_pages(&self) -> usize {
        self.metadata.num_pages
    }

    /// Whether this handle's owner threads may touch the index's pages: always, unless it
    /// was opened with `LockPolicy::Wait` and the lock isn't held yet.
    #[must_use]
    pub fn holds_lock(&self) -> bool {
        self.partitions.holds_lock()
    }

    /// Stops waiting for the index's lock if it isn't held yet, failing the requests queued
    /// meanwhile, so a server told to stop before the old one released the lock can exit.
    pub fn abandon_lock_wait(&self) {
        self.partitions.abandon_lock_wait();
    }

    #[must_use]
    pub fn get_key_page_index(&self, key: &str) -> usize {
        murmurhash32::murmurhash3_with_seed::<0>(key.as_bytes()) as usize % self.metadata.num_pages
    }

    /// Merges each page's new documents into it and writes it back. The pages' owner threads
    /// do the work, so the pages are done in parallel. A page that can't be written is
    /// skipped, and its owner says why. The replies come in the order of `page_documents`.
    async fn store_pages(
        &self,
        page_documents: impl IntoIterator<Item = (usize, Vec<Document>)>,
        mark_term_synced: Option<&String>,
    ) -> anyhow::Result<Vec<StoredPage>> {
        if matches!(self.mode, IndexMode::READ) {
            bail!("Index is in read only mode");
        }
        let page_documents: Vec<_> = page_documents.into_iter().collect();
        let num_pages = self.metadata.num_pages;
        if let Some((page, _)) = page_documents.iter().find(|(page, _)| *page >= num_pages) {
            bail!("Page {page} is not in an index of {num_pages} pages");
        }
        let mut receivers = Vec::with_capacity(page_documents.len());
        for (page, docs) in page_documents {
            let (reply, receiver) = oneshot::channel();
            self.partitions.send(PageRequest::Merge {
                page,
                docs,
                mark_term_synced: mark_term_synced.cloned(),
                reply,
            })?;
            receivers.push(receiver);
        }
        let replies = join_all(receivers).await;
        // Owners that stopped waiting for the lock drop their requests unanswered, as they do
        // a page they skip, but this time nothing at all was written.
        if !self.partitions.holds_lock() {
            bail!("The index's lock was never taken, so nothing was written");
        }
        Ok(replies.into_iter().filter_map(Result::ok).collect())
    }

    pub async fn index_documents<I, T: BlacklistProvider>(
        &self,
        documents: I,
        blacklist: &T,
    ) -> anyhow::Result<IndexedDocuments>
    where
        I: IntoIterator<Item = Document>,
    {
        let mut page_documents = Vec::new();
        let mut submitted_by_url: HashMap<String, Document> = HashMap::new();

        for mut doc in documents {
            // A URL Python's get_domain finds no domain in is indexed, as Python's
            // filter_blacklisted_documents keeps it.
            if let Some(domain) = python_domain(&doc.url)
                && blacklist.is_domain_blacklisted(domain).await
            {
                continue;
            }
            doc.title = clean_unicode(&doc.title);
            doc.extract = clean_unicode(&doc.extract);

            let tokens = tokenize_document(&doc.url, &doc.title, &doc.extract);
            for token in tokens {
                let page = self.get_key_page_index(&token);
                let mut doc = doc.clone();
                doc.term = Some(token);
                page_documents.push((page, doc));
            }
            submitted_by_url.insert(doc.url().to_owned(), doc.clone());
        }
        let page_documents = group_in_first_seen_order(page_documents);

        let mut new_page_doc_counts: Vec<(String, usize)> = Vec::new();
        let mut term_positions: HashMap<String, usize> = HashMap::new();
        let mut stored_urls: HashSet<String> = HashSet::new();
        let mut held_urls: HashSet<String> = HashSet::new();
        let mut copy_pages: Vec<(StoredCopy, usize)> = Vec::new();
        let mut copy_positions: HashMap<StoredCopy, usize> = HashMap::new();
        let mut copy_last_crawled: HashMap<StoredCopy, i64> = HashMap::new();

        for page in self.store_pages(page_documents, None).await? {
            for stored in page.stored {
                if !matches!(stored.state(), Some(DocumentState::SyncedWithMainIndex))
                    && let Some(term) = stored.term()
                    && let Some(count) = entry_in_first_seen_order(
                        &mut new_page_doc_counts,
                        &mut term_positions,
                        term.to_owned(),
                        || 0,
                    )
                {
                    *count += 1;
                }
                stored_urls.insert(stored.url().to_owned());
            }
            for held in page.existing {
                held_urls.insert(held.url().to_owned());
            }
            for (stored_copy, last_crawled) in page.stored_copies {
                if let Some(last_crawled) = last_crawled {
                    let latest = copy_last_crawled
                        .entry(stored_copy.clone())
                        .or_insert(last_crawled);
                    *latest = max(*latest, last_crawled);
                }
                let count = entry_in_first_seen_order(
                    &mut copy_pages,
                    &mut copy_positions,
                    stored_copy,
                    || 0,
                );
                if let Some(count) = count {
                    *count += 1;
                }
            }
        }
        let agreements: Vec<Agreement> = most_held_copies(copy_pages)
            .into_iter()
            .filter_map(|stored_copy| {
                let document = submitted_by_url.get(&stored_copy.url)?;
                let last_crawled = copy_last_crawled.get(&stored_copy).copied();
                Some(Agreement::new(document, &stored_copy, last_crawled))
            })
            .collect();

        let incoming_urls: HashSet<String> = submitted_by_url.into_keys().collect();
        let written_urls: HashSet<String> =
            stored_urls.intersection(&incoming_urls).cloned().collect();
        let new_urls: HashSet<String> = written_urls.difference(&held_urls).cloned().collect();

        Ok(IndexedDocuments {
            end_time: Instant::now(),
            new_page_doc_counts,
            agreements,
            new_urls,
            stored_urls: written_urls,
        })
    }

    pub async fn index_pages(
        &self,
        page_documents: HashMap<usize, Vec<Document>>,
        mark_term_synced: Option<&String>,
    ) -> anyhow::Result<HashMap<String, usize>> {
        let mut new_page_doc_counts: HashMap<String, usize> = HashMap::new();

        for page in self.store_pages(page_documents, mark_term_synced).await? {
            for stored in page.stored {
                if !matches!(stored.state(), Some(DocumentState::SyncedWithMainIndex))
                    && let Some(term) = stored.term()
                {
                    *new_page_doc_counts.entry(term.to_owned()).or_default() += 1;
                }
            }
        }
        Ok(new_page_doc_counts)
    }
}

/// The documents bound for each page, the pages in the order first met.
fn group_in_first_seen_order(
    page_documents: Vec<(usize, Document)>,
) -> Vec<(usize, Vec<Document>)> {
    let mut grouped: Vec<(usize, Vec<Document>)> = Vec::new();
    let mut positions: HashMap<usize, usize> = HashMap::new();
    for (page, doc) in page_documents {
        if let Some(docs) = entry_in_first_seen_order(&mut grouped, &mut positions, page, Vec::new)
        {
            docs.push(doc);
        }
    }
    grouped
}

/// The value for `key` in `ordered`, which keeps its keys in the order first met, made with
/// `new` if `key` is new. `positions` is where each key is in `ordered`.
fn entry_in_first_seen_order<'a, K: Hash + Eq + Clone, V>(
    ordered: &'a mut Vec<(K, V)>,
    positions: &mut HashMap<K, usize>,
    key: K,
    new: impl FnOnce() -> V,
) -> Option<&'a mut V> {
    let position = *positions.entry(key.clone()).or_insert_with(|| {
        ordered.push((key, new()));
        ordered.len() - 1
    });
    ordered.get_mut(position).map(|(_, value)| value)
}

/// The domain of `url` as Python's `get_domain` finds it: everything from the last `://` on
/// its first line to the next `/`, with any port and user info. None where Python's regex
/// doesn't match.
fn python_domain(url: &str) -> Option<&str> {
    let first_line = url.split('\n').next()?;
    let after_scheme = first_line.rfind("://")? + "://".len();
    url.get(after_scheme..)?.split('/').next()
}

/// For each URL, the stored copy most of its pages hold, the first met on a tie. Pages need
/// not all hold the same copy, and taking one gives one agreement per submitted URL.
fn most_held_copies(mut copy_pages: Vec<(StoredCopy, usize)>) -> Vec<StoredCopy> {
    copy_pages.sort_by_key(|(_, count)| Reverse(*count));
    let mut seen_urls = HashSet::new();
    copy_pages
        .into_iter()
        .filter_map(|(stored_copy, _)| {
            seen_urls
                .insert(stored_copy.url.clone())
                .then_some(stored_copy)
        })
        .collect()
}

pub fn create_index(
    index_path: &Path,
    num_pages: usize,
    rebuild_on_mismatch: bool,
) -> anyhow::Result<()> {
    fs::create_dir_all(index_path.parent().context("Invalid index path")?)?;

    if !index_path.exists() {
        println!("======================================");
        println!("Index not found - creating a new index");
        println!("======================================");
        TinyIndex::create(index_path, num_pages, true)?;
        return Ok(());
    }

    match TinyIndex::from_file(index_path, IndexMode::READ, 1) {
        Ok(index) => {
            println!("======================================");
            println!("Found existing index at {}", index_path.display());
            println!("======================================");
            let validation = index.validate(num_pages, PAGE_SIZE!());
            if !rebuild_on_mismatch {
                validation?;
                return Ok(());
            }
            println!("rebuilding index");
            TinyIndex::create(index_path, num_pages, true)?;
        }
        Err(err) => {
            if !rebuild_on_mismatch {
                return Err(err);
            }
            println!("Invalid index - rebuilding {}", index_path.display());
            TinyIndex::create(index_path, num_pages, true)?;
        }
    }

    Ok(())
}

pub struct IndexedDocuments {
    end_time: Instant,
    /// In the order the terms were first stored, so that ties between counts break as
    /// Python's `Counter.most_common` breaks them.
    new_page_doc_counts: Vec<(String, usize)>,
    agreements: Vec<Agreement>,
    new_urls: HashSet<String>,
    stored_urls: HashSet<String>,
}

impl IndexedDocuments {
    #[must_use]
    pub fn end_time(&self) -> Instant {
        self.end_time
    }

    #[must_use]
    pub fn new_page_doc_counts(&self) -> &[(String, usize)] {
        &self.new_page_doc_counts
    }

    #[must_use]
    pub fn agreements(&self) -> &[Agreement] {
        &self.agreements
    }

    #[must_use]
    pub fn new_urls(&self) -> &HashSet<String> {
        &self.new_urls
    }

    #[must_use]
    pub fn stored_urls(&self) -> &HashSet<String> {
        &self.stored_urls
    }
}

/// A document as a page holds it: the array Python's `Document.as_tuple` makes, in the same
/// field order with the trailing Nones cut off, so Python reads the pages Rust writes. Field
/// names would also cost page bytes, so a page would hold fewer documents.
pub struct PageItem<'a>(pub &'a Document);

impl Serialize for PageItem<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let document = self.0;
        let present = [
            document.score.is_some(),
            document.term.is_some(),
            document.state.is_some(),
            document.user_ids.is_some(),
            document.last_crawled.is_some(),
            document.source.is_some(),
        ];
        let num_optional = if document.extra.is_empty() {
            present
                .iter()
                .rposition(|is_some| *is_some)
                .map_or(0, |last| last + 1)
        } else {
            present.len()
        };
        let num_items = 3 + num_optional + document.extra.len();
        let mut items = serializer.serialize_seq(Some(num_items))?;
        items.serialize_element(&document.title)?;
        items.serialize_element(&document.url)?;
        items.serialize_element(&document.extract)?;
        if num_optional > 0 {
            items.serialize_element(&document.score)?;
        }
        if num_optional > 1 {
            items.serialize_element(&document.term)?;
        }
        if num_optional > 2 {
            items.serialize_element(&document.state)?;
        }
        if num_optional > 3 {
            items.serialize_element(&document.user_ids)?;
        }
        if num_optional > 4 {
            items.serialize_element(&document.last_crawled)?;
        }
        if num_optional > 5 {
            items.serialize_element(&document.source)?;
        }
        for extra in &document.extra {
            items.serialize_element(extra)?;
        }
        items.end()
    }
}

/// A document as a page holds it, read from either form a page may hold: the array Python
/// writes, or the object older crawlers wrote. An array may have more elements than this
/// build knows, written by a newer one. They are kept, to be written back unchanged, rather
/// than failing the page, which a merge would then reset.
pub struct PageDocument(pub Document);

/// The number of elements of a page item's array that this build reads.
const DOCUMENT_FIELDS: usize = 9;

impl<'de> Deserialize<'de> for PageDocument {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let mut value = Value::deserialize(deserializer)?;
        let extra = match &mut value {
            Value::Array(items) if items.len() > DOCUMENT_FIELDS => {
                items.split_off(DOCUMENT_FIELDS)
            }
            _ => Vec::new(),
        };
        let mut document = Document::deserialize(value).map_err(serde::de::Error::custom)?;
        document.extra = extra;
        Ok(PageDocument(document))
    }
}

/// A page's documents, and its version: a hash of its bytes as stored.
pub struct VersionedPage {
    pub documents: Vec<Document>,
    pub version: u64,
}

/// What a conditional page write did.
#[derive(Debug, PartialEq, Eq)]
pub enum ConditionalWrite {
    /// The page was still at the version given, and this many documents fit on it.
    Stored(usize),
    /// The page had changed, so nothing was written.
    Conflict,
}

#[derive(Default)]
pub struct StoredPage {
    pub(crate) stored: Vec<Document>,
    pub(crate) existing: Vec<Document>,
    /// Other crawlers' copies of the incoming documents' URLs the page held, with their crawl
    /// times.
    pub(crate) stored_copies: Vec<(StoredCopy, Option<i64>)>,
}

pub(crate) fn find_stored_copies<'b, 'a, I, J>(
    incoming: I,
    existing: J,
) -> Vec<(StoredCopy, Option<i64>)>
where
    I: IntoIterator<Item = &'b Document>,
    J: IntoIterator<Item = &'a Document>,
{
    let mut submitters_by_url: HashMap<&str, HashSet<i32>> = HashMap::new();
    for document in incoming {
        let submitters = submitters_by_url.entry(&document.url).or_default();
        submitters.extend(document.user_ids.iter().flatten());
    }
    let mut stored_copies = Vec::new();
    for document in existing {
        // A curated copy or a copy of Staan's has no author of its own, yet takes on the
        // user_ids of the copies it beats, so its last id names one of them.
        let attributed =
            !document.state().is_some_and(DocumentState::is_curated) && document.source.is_none();
        // Another crawler's copy: the stored text may be this crawler's own, from an earlier
        // submission, and comparing that with itself says nothing.
        if attributed
            && let Some(&author_id) = document.user_ids.iter().flatten().last()
            && let Some(submitters) = submitters_by_url.get(document.url.as_str())
            && !submitters.is_empty()
            && !submitters.contains(&author_id)
        {
            let stored_copy = StoredCopy {
                url: document.url.clone(),
                author_id,
                title: document.title.clone(),
                extract: document.extract.clone(),
            };
            stored_copies.push((stored_copy, document.last_crawled));
        }
    }
    stored_copies
}

impl DocumentState {
    #[must_use]
    pub fn is_curated(&self) -> bool {
        matches!(
            self,
            DocumentState::OrganicApproved
                | DocumentState::FromUserApproved
                | DocumentState::FromGoogleApproved
                | DocumentState::FromWikiApproved
        )
    }
}

/// Ranks and deduplicates a page's documents, keeping the first of each URL and of each
/// title. The kept copy of a URL takes the latest crawl time of all its copies, and their
/// user ids in rank order with its own last, so the last id is the author of its text.
pub(crate) fn combine_documents<'a, I, J, R: Ranker>(
    existing_documents: J,
    documents: I,
    mark_term_synced: Option<&String>,
    ranker: &R,
) -> Vec<Document>
where
    I: IntoIterator<Item = &'a Document>,
    J: IntoIterator<Item = &'a Document>,
{
    let sorted = sort_documents(existing_documents, documents, ranker);

    let mut url_user_ids: HashMap<&str, Option<Vec<i32>>> = HashMap::new();
    let mut url_last_crawled: HashMap<&str, i64> = HashMap::new();
    for doc in &sorted {
        let merged = merge_user_ids(url_user_ids.get(doc.url()).and_then(Option::as_deref), doc);
        url_user_ids.insert(doc.url(), merged);
        if let Some(last_crawled) = doc.last_crawled {
            let latest = url_last_crawled.entry(doc.url()).or_insert(0);
            *latest = max(*latest, last_crawled);
        }
    }

    let mut seen_urls = HashSet::new();
    let mut seen_titles = HashSet::new();
    let mut combined = Vec::new();
    for doc in sorted {
        if seen_titles.contains(doc.title()) || seen_urls.contains(doc.url()) {
            continue;
        }
        let mut kept = doc.clone();
        if mark_term_synced.is_some()
            && kept.state.is_none()
            && kept.term.as_ref() == mark_term_synced
        {
            kept.state = Some(Coded::Known(DocumentState::SyncedWithMainIndex));
        }
        kept.user_ids = merge_user_ids(url_user_ids.get(doc.url()).and_then(Option::as_deref), doc);
        kept.last_crawled = url_last_crawled.get(doc.url()).copied();
        combined.push(kept);
        seen_urls.insert(doc.url());
        seen_titles.insert(doc.title());
    }
    combined
}

/// How many of a document's user ids a page keeps. Only the last, its author, is used.
const MAX_USER_IDS: usize = 2;

/// `existing` with the document's ids moved or added last, keeping the last `MAX_USER_IDS`.
fn merge_user_ids(existing: Option<&[i32]>, document: &Document) -> Option<Vec<i32>> {
    let mut combined = existing.unwrap_or_default().to_vec();
    for &id in document.user_ids.iter().flatten() {
        combined.retain(|kept| *kept != id);
        combined.push(id);
    }
    let excess = combined.len().saturating_sub(MAX_USER_IDS);
    combined.drain(..excess);
    (!combined.is_empty()).then_some(combined)
}

/// A term's documents on a page, and whether an incoming document has the term.
type TermDocuments<'a> = (bool, Vec<&'a Document>);

/// Curated documents first, then widgets, then the rest by rank within their term. Terms
/// tie in the order they were first met: the incoming documents', then the page's own.
fn sort_documents<'a, I, J, R: Ranker>(
    existing_documents: J,
    documents: I,
    ranker: &R,
) -> Vec<&'a Document>
where
    I: IntoIterator<Item = &'a Document>,
    J: IntoIterator<Item = &'a Document>,
{
    let mut curated = Vec::new();
    let mut existing_widgets = Vec::new();
    let mut existing_other = Vec::new();
    for doc in existing_documents {
        if doc.state().is_some_and(DocumentState::is_curated) {
            curated.push(doc);
        } else if is_widget(doc) {
            existing_widgets.push(doc);
        } else {
            existing_other.push(doc);
        }
    }
    let (incoming_widgets, incoming_other): (Vec<_>, Vec<_>) =
        documents.into_iter().partition(|doc| is_widget(doc));

    let mut term_documents: Vec<(Option<&str>, TermDocuments)> = Vec::new();
    let mut term_positions: HashMap<Option<&str>, usize> = HashMap::new();
    let incoming_with_terms = incoming_other
        .into_iter()
        .filter(|doc| doc.term.is_some())
        .map(|doc| (doc, true));
    let existing = existing_other.into_iter().map(|doc| (doc, false));
    for (doc, is_incoming) in incoming_with_terms.chain(existing) {
        let term = doc.term.as_deref();
        let entry =
            entry_in_first_seen_order(&mut term_documents, &mut term_positions, term, || {
                (is_incoming, Vec::new())
            });
        if let Some((_, docs)) = entry {
            docs.push(doc);
        }
    }
    // Those of the terms no incoming document has are already in order.
    let mut by_rank: Vec<(usize, &Document)> = term_documents
        .into_iter()
        .flat_map(|(term, (is_incoming, docs))| {
            let ordered = match term {
                Some(term) if is_incoming => {
                    let terms: Vec<&str> = term.split_whitespace().collect();
                    ranker.order_results(&terms, &docs, true)
                }
                _ => docs,
            };
            ordered.into_iter().enumerate()
        })
        .collect();
    by_rank.sort_by_key(|(position, _)| *position);

    curated
        .into_iter()
        .chain(widgets_first(&existing_widgets, &incoming_widgets))
        .chain(by_rank.into_iter().map(|(_, doc)| doc))
        .collect()
}

fn is_widget(doc: &Document) -> bool {
    matches!(doc.source(), Some(DocumentSource::Widget))
}

/// The page's widgets in the order they were first stored, which is the order of preference.
/// A widget stored again replaces its old copy where it was; new ones go last.
fn widgets_first<'a>(existing: &[&'a Document], incoming: &[&'a Document]) -> Vec<&'a Document> {
    let mut incoming_by_url: HashMap<&str, &Document> =
        incoming.iter().map(|doc| (doc.url(), *doc)).collect();
    let mut widgets: Vec<&Document> = existing
        .iter()
        .map(|doc| incoming_by_url.remove(doc.url()).unwrap_or(doc))
        .collect();
    for doc in incoming {
        if let Some(latest) = incoming_by_url.remove(doc.url()) {
            widgets.push(latest);
        }
    }
    widgets
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Keeps the documents in the order given, so the tests see the merge rules alone.
    struct GivenOrder;

    impl Ranker for GivenOrder {
        fn order_results<'a>(
            &self,
            _terms: &[&str],
            results: &[&'a Document],
            _is_complete: bool,
        ) -> Vec<&'a Document> {
            results.to_vec()
        }
    }

    fn doc(title: &str, url: &str, term: &str, user_id: i32, last_crawled: i64) -> Document {
        let (term, ids) = (Some(term.to_owned()), Some(vec![user_id]));
        Document::new(
            title.into(),
            url.into(),
            String::new(),
            None,
            term,
            None,
            ids,
            Some(last_crawled),
            None,
        )
    }

    fn combine(existing: &[Document], incoming: &[Document]) -> Vec<Document> {
        combine_documents(existing, incoming, None, &GivenOrder)
    }

    #[test]
    fn user_ids_merge_in_rank_order_with_the_kept_copys_author_last_and_two_at_most() {
        let incoming = [
            doc("A", "u", "t", 1, 5),
            doc("A", "u", "t", 2, 9),
            doc("A", "u", "t", 3, 1),
        ];

        let combined = combine(&[], &incoming);

        let ids: Vec<_> = combined
            .iter()
            .map(|d| (d.user_ids.clone(), d.last_crawled))
            .collect();
        assert_eq!(ids, [(Some(vec![3, 1]), Some(9))]);
    }

    #[test]
    fn a_later_document_with_a_kept_title_is_dropped_with_its_user_ids() {
        let combined = combine(&[], &[doc("T", "u1", "t", 1, 1), doc("T", "u2", "t", 2, 2)]);

        let kept: Vec<_> = combined
            .iter()
            .map(|d| (d.url(), d.user_ids.clone()))
            .collect();
        assert_eq!(kept, [("u1", Some(vec![1]))]);
    }

    #[test]
    fn terms_tie_in_the_order_first_met_incoming_before_existing() {
        let existing = [doc("C", "c", "c", 1, 1), doc("A2", "a2", "a", 1, 1)];
        let incoming = [doc("B", "b", "b", 1, 1), doc("A", "a", "a", 1, 1)];

        let combined = combine(&existing, &incoming);

        let urls: Vec<&str> = combined.iter().map(Document::url).collect();
        assert_eq!(urls, ["b", "a", "c", "a2"]);
    }

    #[test]
    fn a_widget_stored_again_replaces_its_old_copy_where_it_was() {
        let widget = |title: &str, url: &str| Document {
            source: Some(Coded::Known(DocumentSource::Widget)),
            ..doc(title, url, "w", 1, 1)
        };
        let existing = [widget("X", "x"), widget("Y", "y")];
        let incoming = [widget("Z", "z"), widget("Y2", "y")];

        let combined = combine(&existing, &incoming);

        let titles: Vec<&str> = combined.iter().map(Document::title).collect();
        assert_eq!(titles, ["X", "Y2", "Z"]);
    }

    #[test]
    fn the_copy_most_pages_hold_makes_the_agreement_the_first_met_on_a_tie() {
        let copy = |author_id| StoredCopy {
            url: "u".to_owned(),
            author_id,
            title: String::new(),
            extract: String::new(),
        };
        let authors = |copies| -> Vec<i32> {
            most_held_copies(copies)
                .iter()
                .map(|c| c.author_id)
                .collect()
        };

        assert_eq!(authors(vec![(copy(1), 1), (copy(2), 1)]), [1]);
        assert_eq!(authors(vec![(copy(1), 1), (copy(2), 2)]), [2]);
    }
}
