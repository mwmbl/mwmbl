use std::{
    collections::{HashMap, HashSet},
    fs::{self, File, TryLockError},
    io::{Read, Write},
    path::Path,
    str::FromStr,
    sync::Arc,
    time::Instant,
};

use anyhow::{Context, bail};
use futures_util::future::join_all;
use itertools::Itertools;
use reqwest::Url;
use serde::{Deserialize, Serialize, Serializer};
use serde_json::Value;
use tokio::sync::oneshot;

use crate::{
    agreement::Agreement,
    blacklist_providers::BlacklistProvider,
    constants::{
        INDEX_VERSION, ITEM_FACTORY, MAX_USER_IDS, METADATA_CONSTANT, METADATA_SIZE, PAGE_SIZE,
    },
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

/// A state or source this build does not know, as an older crawler sees one added since,
/// reads as None rather than failing the page or the whole API response it is in.
fn known_or_none<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: TryFrom<i64>,
{
    let value: Option<i64> = Option::deserialize(deserializer)?;
    Ok(value.and_then(|value| T::try_from(value).ok()))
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
    #[serde(default, deserialize_with = "known_or_none")]
    state: Option<DocumentState>,
    #[serde(default)]
    user_ids: Option<Vec<i32>>,
    #[serde(default)]
    last_crawled: Option<i64>,
    #[serde(default, deserialize_with = "known_or_none")]
    source: Option<DocumentSource>,
}

/// A URL to take out of the documents a term retrieves.
#[derive(Deserialize)]
pub struct Removal {
    pub term: String,
    pub url: String,
}

impl Removal {
    /// Whether `doc` is this URL and belongs to the term, as `retrieve` sees it: a document
    /// with no term belongs to every term on its page.
    pub(crate) fn matches(&self, doc: &Document) -> bool {
        doc.url == self.url && doc.term.as_ref().is_none_or(|term| *term == self.term)
    }
}

#[derive(Debug, Clone)]
pub enum IndexMode {
    READ,
    WRITE,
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
            state,
            user_ids,
            last_crawled,
            source,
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
        self.state.as_ref()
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
        self.source.as_ref()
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
    /// The size in bytes of each page of the index.
    #[must_use]
    pub fn page_size(&self) -> usize {
        self.page_size
    }

    /// How many pages the index has, after its metadata.
    #[must_use]
    pub fn num_pages(&self) -> usize {
        self.num_pages
    }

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
    /// The metadata at the start of an index file, in its first `METADATA_BYTES`.
    ///
    /// # Errors
    ///
    /// Fails if `bytes` don't start with the index's magic or the JSON after it won't parse.
    pub fn from_bytes(bytes: &[u8]) -> Result<TinyIndexMetadata, PageIoError> {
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
        let (file, metadata) = Self::open_file(path, &mode)?;
        if matches!(mode, IndexMode::WRITE) {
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
        Self::start(file, metadata, mode, num_threads)
    }

    /// Opens the index at `path` for writing as `from_file` does, but if another process has
    /// it open for writing, waits until it closes it.
    ///
    /// # Errors
    ///
    /// Fails if the file can't be read, isn't an index, can't be locked, or `num_threads` is
    /// zero.
    pub async fn open_when_unlocked(path: &Path, num_threads: usize) -> anyhow::Result<TinyIndex> {
        let path = path.to_owned();
        tokio::task::spawn_blocking(move || {
            let (file, metadata) = Self::open_file(&path, &IndexMode::WRITE)?;
            file.lock().context("Could not lock the index file")?;
            Self::start(file, metadata, IndexMode::WRITE, num_threads)
        })
        .await
        .context("Could not wait for the index's lock")?
    }

    fn open_file(path: &Path, mode: &IndexMode) -> anyhow::Result<(File, TinyIndexMetadata)> {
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
        Ok((file, metadata))
    }

    fn start(
        file: File,
        metadata: TinyIndexMetadata,
        mode: IndexMode,
        num_threads: usize,
    ) -> anyhow::Result<TinyIndex> {
        let partitions = Partitions::start(&Arc::new(file), metadata.page_size, num_threads)?;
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

    /// Removes each URL from the documents its term retrieves. The pages' owner threads do
    /// the work, after any write to the page queued before it. A page that can't be read or
    /// written is skipped, and its owner says why. Returns how many distinct URLs were
    /// removed, however many pages each was on.
    ///
    /// # Errors
    ///
    /// Fails if the index is read only or an owner thread has stopped.
    pub async fn remove(&self, removals: Vec<Removal>) -> anyhow::Result<usize> {
        if matches!(self.mode, IndexMode::READ) {
            bail!("Index is in read only mode");
        }
        let mut page_removals: HashMap<usize, Vec<Removal>> = HashMap::new();
        for removal in removals {
            let page = self.get_key_page_index(&removal.term);
            page_removals.entry(page).or_default().push(removal);
        }
        let mut receivers = Vec::with_capacity(page_removals.len());
        for (page, removals) in page_removals {
            let (reply, receiver) = oneshot::channel();
            self.partitions.send(PageRequest::Remove {
                page,
                removals,
                reply,
            })?;
            receivers.push(receiver);
        }
        let removed_urls: HashSet<String> = join_all(receivers)
            .await
            .into_iter()
            .filter_map(Result::ok)
            .flatten()
            .collect();
        Ok(removed_urls.len())
    }

    /// The bytes of `num_pages` pages from `start_page` on, as they are in the file. Each
    /// page is read by its owner thread, after any write to it queued before, so no page is
    /// caught half-written.
    ///
    /// # Errors
    ///
    /// Fails if the pages run past the end of the index, a page can't be read, or an owner
    /// thread has stopped.
    pub async fn read_pages(&self, start_page: usize, num_pages: usize) -> anyhow::Result<Vec<u8>> {
        let end_page = start_page
            .checked_add(num_pages)
            .filter(|end_page| *end_page <= self.metadata.num_pages);
        let Some(end_page) = end_page else {
            bail!(
                "{num_pages} pages from page {start_page} are not all in an index of {} pages",
                self.metadata.num_pages
            );
        };
        let mut receivers = Vec::with_capacity(num_pages);
        for page in start_page..end_page {
            let (reply, receiver) = oneshot::channel();
            self.partitions.send(PageRequest::Read { page, reply })?;
            receivers.push((page, receiver));
        }
        let mut bytes = Vec::with_capacity(num_pages * self.metadata.page_size);
        for (page, receiver) in receivers {
            let page_bytes = receiver
                .await
                .context("The index owner thread stopped")?
                .with_context(|| format!("Could not read index page {page}"))?;
            bytes.extend_from_slice(&page_bytes);
        }
        Ok(bytes)
    }

    #[must_use]
    pub fn get_key_page_index(&self, key: &str) -> usize {
        murmurhash32::murmurhash3_with_seed::<0>(key.as_bytes()) as usize % self.metadata.num_pages
    }

    /// Merges each page's new documents into it and writes it back. The pages' owner threads
    /// do the work, so the pages are done in parallel. A page that can't be written is
    /// skipped, and its owner says why.
    async fn store_pages(
        &self,
        page_documents: HashMap<usize, Vec<Document>>,
        mark_term_synced: Option<&String>,
    ) -> anyhow::Result<Vec<StoredPage>> {
        if matches!(self.mode, IndexMode::READ) {
            bail!("Index is in read only mode");
        }
        let num_pages = self.metadata.num_pages;
        if let Some(page) = page_documents.keys().find(|page| **page >= num_pages) {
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
        Ok(replies.into_iter().filter_map(Result::ok).collect())
    }

    /// Files each of `documents` whose domain isn't blacklisted under each of the terms
    /// `tokenize_document` gives it.
    ///
    /// # Errors
    ///
    /// Fails as [`TinyIndex::index_documents_under`] does.
    pub async fn index_documents<I, T: BlacklistProvider>(
        &self,
        documents: I,
        blacklist: &T,
    ) -> anyhow::Result<IndexedDocuments>
    where
        I: IntoIterator<Item = Document>,
    {
        self.index_documents_under(documents, blacklist, |doc| {
            tokenize_document(&doc.url, &doc.title, &doc.extract)
        })
        .await
    }

    /// Files each of `documents` whose domain isn't blacklisted under each of the terms
    /// `terms` gives it, once its title and extract are cleaned.
    ///
    /// # Errors
    ///
    /// Fails if the index is read only, or a page can't be read or written.
    pub async fn index_documents_under<I, T, F>(
        &self,
        documents: I,
        blacklist: &T,
        terms: F,
    ) -> anyhow::Result<IndexedDocuments>
    where
        I: IntoIterator<Item = Document>,
        T: BlacklistProvider,
        F: Fn(&Document) -> Vec<String>,
    {
        let mut page_documents = Vec::new();
        let mut submitted_by_url: HashMap<String, Document> = HashMap::new();

        for mut doc in documents {
            if let Ok(url) = Url::from_str(&doc.url)
                && let Some(domain) = url.domain()
                && !blacklist.is_domain_blacklisted(domain).await
            {
                doc.title = clean_unicode(&doc.title);
                doc.extract = clean_unicode(&doc.extract);

                for token in terms(&doc) {
                    let page = self.get_key_page_index(&token);
                    let mut doc = doc.clone();
                    doc.term = Some(token);
                    page_documents.push((page, doc));
                }
                submitted_by_url.insert(doc.url().to_owned(), doc.clone());
            }
        }
        let page_documents = page_documents.into_iter().into_group_map();

        let mut new_page_doc_counts: HashMap<String, usize> = HashMap::new();
        let mut stored_urls: HashSet<String> = HashSet::new();
        let mut held_urls: HashSet<String> = HashSet::new();
        let mut copies: HashMap<String, Vec<Document>> = HashMap::new();

        for page in self.store_pages(page_documents, None).await? {
            for stored in page.stored {
                if !matches!(stored.state, Some(DocumentState::SyncedWithMainIndex))
                    && let Some(term) = stored.term()
                {
                    *new_page_doc_counts.entry(term.to_owned()).or_default() += 1;
                }
                stored_urls.insert(stored.url().to_owned());
            }
            for held in page.existing {
                held_urls.insert(held.url().to_owned());
            }
            for copy in page.stored_copies {
                copies.entry(copy.url().to_owned()).or_default().push(copy);
            }
        }
        let agreements: Vec<Agreement> = copies
            .into_values()
            .filter_map(|docs| {
                let Some(((copy_title, copy_url, copy_extract, Some(copy_user_id)), _)) = docs
                    .iter()
                    .map(|doc| {
                        (
                            (
                                doc.title(),
                                doc.url(),
                                doc.extract(),
                                doc.user_ids().and_then(|v| v.last()),
                            ),
                            (),
                        )
                    })
                    .into_group_map()
                    .into_iter()
                    .max_by_key(|(_, v)| v.len())
                else {
                    return None;
                };
                let last_crawled = docs
                    .iter()
                    .map(|doc| doc.last_crawled)
                    .max()
                    .unwrap_or(None);
                let document = submitted_by_url.get(copy_url)?;
                Some(Agreement::new(
                    document,
                    copy_title,
                    copy_url,
                    copy_extract,
                    *copy_user_id,
                    last_crawled,
                ))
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
                if !matches!(stored.state, Some(DocumentState::SyncedWithMainIndex))
                    && let Some(term) = stored.term()
                {
                    *new_page_doc_counts.entry(term.to_owned()).or_default() += 1;
                }
            }
        }
        Ok(new_page_doc_counts)
    }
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
    new_page_doc_counts: HashMap<String, usize>,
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
    pub fn new_page_doc_counts(&self) -> &HashMap<String, usize> {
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
        let mut items = vec![
            Value::from(document.title.as_str()),
            Value::from(document.url.as_str()),
            Value::from(document.extract.as_str()),
            Value::from(document.score),
            Value::from(document.term.as_deref()),
            Value::from(document.state.clone().map(i64::from)),
            Value::from(document.user_ids.clone()),
            Value::from(document.last_crawled),
            Value::from(document.source.clone().map(i64::from)),
        ];
        while items.last().is_some_and(Value::is_null) {
            items.pop();
        }
        items.serialize(serializer)
    }
}

#[derive(Default)]
pub struct StoredPage {
    pub(crate) stored: Vec<Document>,
    pub(crate) existing: Vec<Document>,
    pub(crate) stored_copies: Vec<Document>,
}

pub(crate) fn find_stored_copies<'b, 'a, I, J>(incoming: I, existing: J) -> Vec<Document>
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
        let attributed = !document
            .state
            .as_ref()
            .is_some_and(DocumentState::is_curated)
            && document.source.is_none();
        // Another crawler's copy: the stored text may be this crawler's own, from an earlier
        // submission, and comparing that with itself says nothing.
        if attributed
            && let Some(&author_id) = document.user_ids.iter().flatten().last()
            && let Some(submitters) = submitters_by_url.get(document.url.as_str())
            && !submitters.is_empty()
            && !submitters.contains(&author_id)
        {
            stored_copies.push(document.clone());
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

/// Ranks and deduplicates a page's documents, keeping the first copy of each URL and then
/// the first document of each title. A document dropped for its title is dropped whole, its
/// user ids with it, since it is another URL's.
///
/// The kept copy of a URL takes the latest crawl time of all its copies, and their user ids
/// with its own last. Only that last id is ever used: it is the author of the text the page
/// holds, whom agreements credit (see `existing_user_id` in
/// `mwmbl/crawler/agreement_rollups.py`). The ids before it are never read.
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
    let copies_by_url = sorted.iter().copied().into_group_map_by(|doc| doc.url());
    let mut seen_titles = HashSet::new();
    sorted
        .into_iter()
        .unique_by(|doc| doc.url())
        .filter(|doc| seen_titles.insert(doc.title()))
        .map(|doc| {
            let copies = copies_by_url.get(doc.url()).map_or(&[][..], Vec::as_slice);
            let mut kept = doc.clone();
            kept.last_crawled = copies.iter().filter_map(|copy| copy.last_crawled).max();
            kept.user_ids = user_ids_author_last(copies);
            if mark_term_synced.is_some()
                && kept.state.is_none()
                && kept.term.as_ref() == mark_term_synced
            {
                kept.state = Some(DocumentState::SyncedWithMainIndex);
            }
            kept
        })
        .collect()
}

/// The user ids of a URL's copies, the first copy's last, keeping the last `MAX_USER_IDS`.
fn user_ids_author_last(copies: &[&Document]) -> Option<Vec<i32>> {
    let (kept, others) = copies.split_first()?;
    let mut user_ids: Vec<i32> = Vec::new();
    for &id in others
        .iter()
        .chain([kept])
        .flat_map(|copy| copy.user_ids.iter().flatten())
    {
        user_ids.retain(|&other| other != id);
        user_ids.push(id);
    }
    let excess = user_ids.len().saturating_sub(MAX_USER_IDS);
    user_ids.drain(..excess);
    (!user_ids.is_empty()).then_some(user_ids)
}

/// Curated documents first, then widgets, then the rest by rank within their term. Only
/// terms with incoming documents are ranked again; the rest keep the page's order.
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
        if doc.state.as_ref().is_some_and(DocumentState::is_curated) {
            curated.push(doc);
        } else if is_widget(doc) {
            existing_widgets.push(doc);
        } else {
            existing_other.push(doc);
        }
    }
    let (incoming_widgets, incoming_other): (Vec<_>, Vec<_>) =
        documents.into_iter().partition(|doc| is_widget(doc));

    let incoming_terms: HashSet<&str> = incoming_other
        .iter()
        .filter_map(|doc| doc.term.as_deref())
        .collect();
    let mut by_rank: Vec<(usize, &Document)> = incoming_other
        .into_iter()
        .chain(existing_other)
        .filter_map(|doc| Some((doc.term.as_deref()?, doc)))
        .into_group_map()
        .into_iter()
        .flat_map(|(term, docs)| {
            let ordered = if incoming_terms.contains(term) {
                let terms: Vec<&str> = term.split_whitespace().collect();
                ranker.order_results(&terms, &docs, true)
            } else {
                docs
            };
            ordered.into_iter().enumerate()
        })
        .collect();
    by_rank.sort_by_key(|(position, _)| *position);

    curated
        .into_iter()
        .chain(replace_widgets(existing_widgets, &incoming_widgets))
        .chain(by_rank.into_iter().map(|(_, doc)| doc))
        .collect()
}

fn is_widget(doc: &Document) -> bool {
    matches!(doc.source, Some(DocumentSource::Widget))
}

/// The page's widgets, each one stored again replaced where it was, then the new ones.
fn replace_widgets<'a>(
    existing: Vec<&'a Document>,
    incoming: &[&'a Document],
) -> Vec<&'a Document> {
    let mut replacements: HashMap<&str, &Document> =
        incoming.iter().map(|doc| (doc.url(), *doc)).collect();
    let mut widgets: Vec<&Document> = existing
        .into_iter()
        .map(|old| replacements.remove(old.url()).unwrap_or(old))
        .collect();
    widgets.extend(
        incoming
            .iter()
            .filter_map(|doc| replacements.remove(doc.url())),
    );
    widgets
}
