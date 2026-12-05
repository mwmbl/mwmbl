//! The owner threads of an index's pages. Page `p` is only ever read or written by thread
//! `p % K`, so no page needs a lock, and a read always sees the writes queued before it.

use std::{
    fs::File,
    os::unix::fs::FileExt,
    sync::{Arc, mpsc},
    thread::{self, JoinHandle},
};

use anyhow::{Context, bail};
use tokio::sync::oneshot;

use crate::{
    constants::METADATA_SIZE,
    index::{PageIoError, pack_page, read_index_page, write_index_page},
    indexer::{Document, PageItem, Removal, StoredPage, combine_documents, find_stored_copies},
    rank::HeuristicRanker,
};

pub(crate) enum PageRequest {
    Retrieve {
        page: usize,
        term: String,
        reply: oneshot::Sender<Result<Vec<Document>, PageIoError>>,
    },
    /// Dropping the reply unanswered means the page was skipped; the owner says why.
    Merge {
        page: usize,
        docs: Vec<Document>,
        mark_term_synced: Option<String>,
        reply: oneshot::Sender<StoredPage>,
    },
    /// Replies with the URLs removed. Dropping the reply unanswered means the page was
    /// skipped; the owner says why.
    Remove {
        page: usize,
        removals: Vec<Removal>,
        reply: oneshot::Sender<Vec<String>>,
    },
    /// Replies with the page's bytes as they are in the file.
    Read {
        page: usize,
        reply: oneshot::Sender<std::io::Result<Vec<u8>>>,
    },
}

impl PageRequest {
    fn page(&self) -> usize {
        match self {
            PageRequest::Retrieve { page, .. }
            | PageRequest::Merge { page, .. }
            | PageRequest::Remove { page, .. }
            | PageRequest::Read { page, .. } => *page,
        }
    }
}

/// One owner thread and the channel that feeds it.
struct Partition {
    sender: mpsc::Sender<PageRequest>,
    thread: JoinHandle<()>,
}

pub(crate) struct Partitions {
    partitions: Vec<Partition>,
}

impl Partitions {
    pub(crate) fn start(
        file: &Arc<File>,
        page_size: usize,
        num_threads: usize,
    ) -> anyhow::Result<Partitions> {
        if num_threads == 0 {
            bail!("An index needs at least one owner thread");
        }
        let mut partitions = Vec::with_capacity(num_threads);
        for number in 0..num_threads {
            let (sender, receiver) = mpsc::channel();
            let owner = Owner {
                file: Arc::clone(file),
                page_size,
            };
            let thread = thread::Builder::new()
                .name(format!("index-owner-{number}"))
                .spawn(move || owner.run(&receiver))
                .context("Could not start an index owner thread")?;
            partitions.push(Partition { sender, thread });
        }
        Ok(Partitions { partitions })
    }

    pub(crate) fn send(&self, request: PageRequest) -> anyhow::Result<()> {
        let page = request.page();
        let owner = page.checked_rem(self.partitions.len());
        let Some(partition) = owner.and_then(|owner| self.partitions.get(owner)) else {
            bail!("No owner thread for page {page}");
        };
        if partition.sender.send(request).is_err() {
            bail!("The owner thread of page {page} has stopped");
        }
        Ok(())
    }
}

impl Drop for Partitions {
    fn drop(&mut self) {
        // Closing every channel first lets the threads finish their queues in parallel.
        let threads: Vec<JoinHandle<()>> = self
            .partitions
            .drain(..)
            .map(|Partition { sender, thread }| {
                drop(sender);
                thread
            })
            .collect();
        for thread in threads {
            if thread.join().is_err() {
                eprintln!("An index owner thread panicked");
            }
        }
    }
}

struct Owner {
    file: Arc<File>,
    page_size: usize,
}

impl Owner {
    fn run(&self, receiver: &mpsc::Receiver<PageRequest>) {
        while let Ok(request) = receiver.recv() {
            match request {
                PageRequest::Retrieve { page, term, reply } => {
                    let documents =
                        read_index_page(&self.file, self.offset(page), self.page_size, Some(&term));
                    respond(reply, documents);
                }
                PageRequest::Merge {
                    page,
                    docs,
                    mark_term_synced,
                    reply,
                } => {
                    if let Some(stored_page) = self.merge(page, &docs, mark_term_synced.as_ref()) {
                        respond(reply, stored_page);
                    }
                }
                PageRequest::Remove {
                    page,
                    removals,
                    reply,
                } => {
                    if let Some(removed) = self.remove(page, &removals) {
                        respond(reply, removed);
                    }
                }
                PageRequest::Read { page, reply } => {
                    let mut bytes = vec![0; self.page_size];
                    let read = self
                        .file
                        .read_exact_at(&mut bytes, self.offset(page))
                        .map(|()| bytes);
                    respond(reply, read);
                }
            }
        }
    }

    fn offset(&self, page: usize) -> u64 {
        (page * self.page_size + METADATA_SIZE!()) as u64
    }

    /// Merges the documents into the page and writes it. Returns `None`, having said why,
    /// if the page is skipped.
    fn merge(
        &self,
        page: usize,
        docs: &[Document],
        mark_term_synced: Option<&String>,
    ) -> Option<StoredPage> {
        let offset = self.offset(page);
        let existing = match read_index_page(&self.file, offset, self.page_size, None) {
            Ok(existing) => existing,
            // This thread is the page's only writer, so this is real damage rather than a
            // write caught half-done. Nothing else would ever repair it.
            Err(PageIoError::Unreadable(reason)) => {
                eprintln!("Index page {page} is corrupt ({reason}); resetting it");
                Vec::new()
            }
            Err(error) => {
                eprintln!("Skipping index page {page}: {error}");
                return None;
            }
        };
        let ranker = HeuristicRanker::new(f32::NEG_INFINITY);
        let stored_copies = find_stored_copies(docs, &existing);
        let mut stored = combine_documents(&existing, docs, mark_term_synced, &ranker);
        let items: Vec<PageItem> = stored.iter().map(PageItem).collect();
        let (bytes, num_stored) = match pack_page(self.page_size, &items) {
            Ok(page_bytes) => page_bytes,
            Err(error) => {
                eprintln!("Skipping a merge into index page {page}: {error}");
                return None;
            }
        };
        stored.truncate(num_stored);
        if let Err(error) = self.file.write_all_at(&bytes, offset) {
            eprintln!("Skipping index page {page}: {error}");
            return None;
        }
        Some(StoredPage {
            stored,
            existing,
            stored_copies,
        })
    }

    /// Removes the documents the removals match from the page, and writes it if there were
    /// any. Returns their URLs, or `None`, having said why, if the page is skipped.
    fn remove(&self, page: usize, removals: &[Removal]) -> Option<Vec<String>> {
        let offset = self.offset(page);
        let existing: Vec<Document> =
            match read_index_page(&self.file, offset, self.page_size, None) {
                Ok(existing) => existing,
                Err(error) => {
                    eprintln!("Skipping a removal from index page {page}: {error}");
                    return None;
                }
            };
        let (removed, kept): (Vec<Document>, Vec<Document>) = existing
            .into_iter()
            .partition(|doc| removals.iter().any(|removal| removal.matches(doc)));
        if removed.is_empty() {
            return Some(Vec::new());
        }
        let items: Vec<PageItem> = kept.iter().map(PageItem).collect();
        if let Err(error) = write_index_page(&self.file, offset, self.page_size, &items) {
            eprintln!("Skipping a removal from index page {page}: {error}");
            return None;
        }
        Some(
            removed
                .into_iter()
                .map(|doc| doc.url().to_owned())
                .collect(),
        )
    }
}

fn respond<T>(reply: oneshot::Sender<T>, value: T) {
    if reply.send(value).is_err() {
        eprintln!("An index request was abandoned before its reply");
    }
}
