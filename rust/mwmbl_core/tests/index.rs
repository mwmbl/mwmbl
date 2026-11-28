//! The page format from Rust's side. The Python suite covers the same functions through
//! mwmbl_rank (test_index_page_writes and friends); these pin the crate's own behaviour so
//! a change to it fails here, next to the code, rather than only through the extension.

use std::collections::BTreeMap;
use std::fs::{File, OpenOptions};
use std::os::unix::fs::FileExt;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use mwmbl_core::index::{
    PageIoError, pack_page, prepare_url_for_tokenizing, read_index_page, tokenize_document,
    write_index_page,
};
use serde_json::{Value, json};

const PAGE_SIZE: usize = 4096;

/// A scratch file removed when the test ends, so the tests need no tempfile crate.
struct ScratchFile {
    path: PathBuf,
    file: File,
}

impl ScratchFile {
    fn with_pages(num_pages: usize) -> ScratchFile {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let name = format!(
            "mwmbl_core_index_{}_{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        let path = std::env::temp_dir().join(name);
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        file.set_len((num_pages * PAGE_SIZE) as u64).unwrap();
        ScratchFile { path, file }
    }
}

impl Drop for ScratchFile {
    fn drop(&mut self) {
        std::fs::remove_file(&self.path).unwrap();
    }
}

fn document(url: &str, term: Option<&str>) -> Value {
    json!(["A title", url, "An extract", 1.5, term, "page"])
}

/// Documents with distinct pseudo-random extracts, so they don't compress away to nothing.
fn distinct_documents(count: u64) -> Vec<Value> {
    (0..count)
        .map(|i| {
            let extract: String = (0..20)
                .map(|j| format!("{:x}", (i * 7919 + j * 104_729).wrapping_mul(2_654_435_761)))
                .collect();
            json!(["Title", format!("https://example.com/{i}"), extract, 1.0])
        })
        .collect()
}

fn read(scratch: &ScratchFile, page: u64, term: Option<&str>) -> Result<Vec<Value>, PageIoError> {
    read_index_page(&scratch.file, page * PAGE_SIZE as u64, PAGE_SIZE, term)
}

#[test]
fn a_written_page_reads_back_unchanged() {
    let scratch = ScratchFile::with_pages(2);
    let documents = vec![
        document("https://example.com/", Some("example")),
        json!(["Unicode ✓", "https://example.org/", null, 0.25]),
        json!({"not": ["a", "tuple"], "number": 12345678901234567890u64}),
    ];

    let num_stored =
        write_index_page(&scratch.file, PAGE_SIZE as u64, PAGE_SIZE, &documents).unwrap();

    assert_eq!(num_stored, documents.len());
    assert_eq!(read(&scratch, 1, None).unwrap(), documents);
}

#[test]
fn writing_a_page_leaves_its_neighbours_alone() {
    let scratch = ScratchFile::with_pages(3);
    let first = vec![document("https://first.example/", None)];
    let last = vec![document("https://last.example/", None)];
    write_index_page(&scratch.file, 0, PAGE_SIZE, &first).unwrap();
    write_index_page(&scratch.file, 2 * PAGE_SIZE as u64, PAGE_SIZE, &last).unwrap();

    write_index_page(
        &scratch.file,
        PAGE_SIZE as u64,
        PAGE_SIZE,
        &[document("https://middle.example/", None)],
    )
    .unwrap();

    assert_eq!(read(&scratch, 0, None).unwrap(), first);
    assert_eq!(read(&scratch, 2, None).unwrap(), last);
}

#[test]
fn a_term_keeps_its_own_documents_and_those_with_no_term() {
    let scratch = ScratchFile::with_pages(1);
    let own = document("https://own.example/", Some("rust"));
    let other = document("https://other.example/", Some("python"));
    let null_term = document("https://null.example/", None);
    // as_tuple truncates trailing Nones, so a document with no term can be this short.
    let truncated = json!(["A title", "https://truncated.example/", "An extract", 1.0]);
    let not_a_string = json!(["A title", "https://number.example/", "An extract", 1.0, 7]);
    // The crawler writes its documents as objects rather than tuples.
    let own_object = json!({"title": "A title", "url": "https://object.example/", "term": "rust"});
    let other_object = json!({"title": "A title", "url": "https://py.example/", "term": "python"});
    let documents = vec![
        own.clone(),
        other,
        null_term.clone(),
        truncated.clone(),
        not_a_string,
        own_object.clone(),
        other_object,
    ];
    write_index_page(&scratch.file, 0, PAGE_SIZE, &documents).unwrap();

    let matching = read(&scratch, 0, Some("rust")).unwrap();

    assert_eq!(matching, vec![own, null_term, truncated, own_object]);
}

#[test]
fn packing_keeps_the_longest_prefix_that_fits() {
    let documents = distinct_documents(500);

    let (page, num_stored) = pack_page(PAGE_SIZE, &documents).unwrap();

    assert_eq!(page.len(), PAGE_SIZE);
    assert!(
        num_stored > 0 && num_stored < documents.len(),
        "stored {num_stored}"
    );
    let scratch = ScratchFile::with_pages(1);
    scratch.file.write_all_at(&page, 0).unwrap();
    assert_eq!(read(&scratch, 0, None).unwrap(), documents[..num_stored]);
    let (_, one_more) = pack_page(PAGE_SIZE, &documents[..=num_stored]).unwrap();
    assert_eq!(
        one_more, num_stored,
        "the next document should not have fitted"
    );
}

#[test]
fn packing_any_prefix_stores_all_of_it_that_fits() {
    let documents = distinct_documents(60);
    let (_, fits) = pack_page(PAGE_SIZE, &documents).unwrap();
    assert!(fits > 1 && fits < documents.len(), "stored {fits}");

    // Up to `fits` the whole list is stored (the common case, a single compression), and
    // past it the search finds the same prefix as before.
    for count in 0..=documents.len() {
        let (_, num_stored) = pack_page(PAGE_SIZE, &documents[..count]).unwrap();
        assert_eq!(num_stored, count.min(fits), "packing {count} documents");
    }
}

#[test]
fn documents_that_compress_to_exactly_the_page_size_fit() {
    let documents = distinct_documents(20);
    let compressed_size = |count: usize| {
        zstd::bulk::compress(json!(documents[..count]).to_string().as_bytes(), 3)
            .unwrap()
            .len()
    };

    for count in [documents.len(), 7] {
        let (_, num_stored) = pack_page(compressed_size(count), &documents).unwrap();
        assert_eq!(num_stored, count);
    }
}

#[test]
fn an_empty_list_packs_to_an_empty_page() {
    let (page, num_stored) = pack_page::<Value>(PAGE_SIZE, &[]).unwrap();

    assert_eq!(num_stored, 0);
    assert_eq!(page.len(), PAGE_SIZE);
}

#[test]
fn a_page_too_small_for_even_an_empty_list_is_an_error() {
    let result = pack_page(4, &[document("https://example.com/", None)]);

    assert!(
        matches!(result, Err(PageIoError::Unreadable(_))),
        "{result:?}"
    );
}

#[test]
fn a_document_with_no_json_form_is_unreadable() {
    let tuple_keyed = BTreeMap::from([((1u8, 2u8), 3u8)]);

    let result = pack_page(PAGE_SIZE, &[tuple_keyed]);

    let Err(PageIoError::Unreadable(message)) = result else {
        panic!("expected Unreadable, got {result:?}");
    };
    assert!(
        message.contains("Failed to serialize data: key must be a string"),
        "{message}"
    );
}

#[test]
fn a_page_of_zeros_is_unreadable_rather_than_empty() {
    let scratch = ScratchFile::with_pages(1);

    let result = read(&scratch, 0, None);

    assert!(
        matches!(result, Err(PageIoError::Unreadable(_))),
        "{result:?}"
    );
}

#[test]
fn a_page_past_the_end_of_the_file_is_unreadable() {
    let scratch = ScratchFile::with_pages(1);
    write_index_page(
        &scratch.file,
        0,
        PAGE_SIZE,
        &[document("https://example.com/", None)],
    )
    .unwrap();
    scratch.file.set_len((PAGE_SIZE / 2) as u64).unwrap();

    let result = read(&scratch, 0, None);

    assert!(
        matches!(result, Err(PageIoError::Unreadable(_))),
        "{result:?}"
    );
}

#[test]
fn a_frame_claiming_too_much_content_is_refused_before_decompressing() {
    // A megabyte of one byte compresses to a few dozen, so it fits on a small page while
    // its header claims far more than MAX_PAGE_EXPANSION times the page size.
    let page_size = 256;
    let mut page = zstd::bulk::compress(&vec![b' '; 1 << 20], 3).unwrap();
    assert!(page.len() < page_size);
    page.resize(page_size, 0);
    let scratch = ScratchFile::with_pages(1);
    scratch.file.write_all_at(&page, 0).unwrap();

    let result = read_index_page::<Value>(&scratch.file, 0, page_size, None);

    let Err(PageIoError::Unreadable(message)) = result else {
        panic!("expected Unreadable, got {result:?}");
    };
    assert!(message.contains("more than"), "{message}");
}

#[test]
fn a_corrupt_frame_is_unreadable_rather_than_an_io_error() {
    let (page, _) = pack_page(PAGE_SIZE, &distinct_documents(5)).unwrap();
    let frame_size = page.iter().rposition(|&byte| byte != 0).unwrap() + 1;
    let scratch = ScratchFile::with_pages(1);
    let mut num_unreadable = 0;

    // A flipped byte in the compressed text can decode to other valid JSON, so only some
    // corruptions are caught, and those must be Unreadable.
    for position in 0..frame_size {
        let mut corrupt = page.clone();
        corrupt[position] ^= 0xff;
        scratch.file.write_all_at(&corrupt, 0).unwrap();

        match read(&scratch, 0, None) {
            Ok(_) => {}
            Err(PageIoError::Unreadable(_)) => num_unreadable += 1,
            Err(error) => panic!("byte {position}: {error:?}"),
        }
    }
    assert!(num_unreadable > 0);
}

#[test]
fn a_page_that_is_not_json_is_unreadable() {
    let mut page = zstd::bulk::compress(b"[not json", 3).unwrap();
    page.resize(PAGE_SIZE, 0);
    let scratch = ScratchFile::with_pages(1);
    scratch.file.write_all_at(&page, 0).unwrap();

    let result = read(&scratch, 0, None);

    assert!(
        matches!(result, Err(PageIoError::Unreadable(_))),
        "{result:?}"
    );
}

#[test]
fn a_failed_read_is_an_io_error() {
    // Reading a directory fails with EISDIR: a real syscall failure, not a bad page.
    let directory = File::open(std::env::temp_dir()).unwrap();

    let result = read_index_page::<Value>(&directory, 0, PAGE_SIZE, None);

    assert!(matches!(result, Err(PageIoError::Io(_))), "{result:?}");
}

#[test]
fn a_failed_write_is_an_io_error() {
    let read_only = File::open(std::env::temp_dir()).unwrap();

    let result = write_index_page(
        &read_only,
        0,
        PAGE_SIZE,
        &[document("https://example.com/", None)],
    );

    assert!(matches!(result, Err(PageIoError::Io(_))), "{result:?}");
}

#[test]
fn a_url_is_decoded_and_loses_its_scheme_query_and_separators() {
    let cases = [
        ("http://example.com/a-b_c?d=e", "example com a-b c"),
        ("https://http://example.com", "http:  example com"),
        ("HTTP://Upper.case/", "HTTP:  Upper case "),
        ("https://caf%C3%A9.fr/a%20b", "café fr a b"),
        ("https://isocpp.org/wiki/faq/c++", "isocpp org wiki faq c++"),
    ];
    for (url, prepared) in cases {
        assert_eq!(prepare_url_for_tokenizing(url), prepared, "{url}");
    }
}

#[test]
fn a_document_is_indexed_under_its_first_tokens_and_bigrams() {
    let cases = [
        (
            "https://en.wikipedia.org/wiki/Caf%C3%A9?x=1",
            "Café — one two three four five six seven eight nine ten eleven",
            "A café (coffee shop) is a shop …",
            "a|a café|café|café coffee|café —|coffee|coffee shop|eight|eight nine|en|en wikipedia|\
             five|five six|four|four five|is|is a|one|one two|org|org wiki|seven|seven eight|shop|\
             shop is|six|six seven|three|three four|two|two three|wiki|wiki café|wikipedia|\
             wikipedia org|—|— one",
        ),
        ("https://a.b/", "x", "y z w…", "a|a b|b|x|y"),
    ];
    for (url, title, extract, expected) in cases {
        let mut tokens = tokenize_document(url, title, extract);
        tokens.sort();
        assert_eq!(tokens.join("|"), expected, "{url}");
    }
}

#[test]
fn a_documents_tokens_come_in_the_order_first_met() {
    let tokens = tokenize_document("https://rust.org/", "Rust language", "rust language");
    assert_eq!(
        tokens,
        ["rust", "language", "rust language", "org", "rust org"]
    );
}
