use std::collections::BTreeMap;
use std::fs::{File, Metadata};
use std::hash::{DefaultHasher, Hasher};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use crate::{checked_metadata, AtPath, Config, Discovery, DiscoveryError};

/// Comparison with the last completed scan of this index.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Change {
    Added,
    Modified,
    Unchanged,
}

/// Optional in-memory history. Every scan still walks the filesystem and reads
/// every selected file. An error or dropping a partial scan leaves history intact.
#[derive(Debug, Default)]
pub struct FileIndex {
    files: BTreeMap<PathBuf, Stamp>,
    removed: Vec<PathBuf>,
}

impl FileIndex {
    pub fn discover(&mut self, config: Config) -> Result<Discovery<'_>, DiscoveryError> {
        Discovery::new(config, Some(self))
    }

    /// Paths no longer selected on the last completed scan, including deletions.
    pub fn removed(&self) -> &[PathBuf] {
        &self.removed
    }

    pub(crate) fn record(&mut self, previous: &Self, path: &Path, stamp: &Stamp) -> Change {
        let change = match previous.files.get(path) {
            None => Change::Added,
            Some(old) if old == stamp => Change::Unchanged,
            Some(_) => Change::Modified,
        };
        self.files.insert(path.to_owned(), stamp.clone());
        change
    }

    pub(crate) fn commit(&mut self, mut next: Self) {
        next.removed = self
            .files
            .keys()
            .filter(|path| !next.files.contains_key(*path))
            .cloned()
            .collect();
        *self = next;
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Identity {
    len: u64,
    modified: SystemTime,
    #[cfg(unix)]
    unix: (u64, u64, i64, i64),
    #[cfg(not(unix))]
    created: Option<SystemTime>,
}

impl Identity {
    fn new(path: &Path, metadata: Metadata) -> Result<Self, DiscoveryError> {
        #[cfg(unix)]
        use std::os::unix::fs::MetadataExt;

        if !metadata.is_file() {
            return Err(DiscoveryError::unsupported(path, "non-regular test file"));
        }
        Ok(Self {
            len: metadata.len(),
            modified: metadata.modified().at(path)?,
            #[cfg(unix)]
            unix: (
                metadata.dev(),
                metadata.ino(),
                metadata.ctime(),
                metadata.ctime_nsec(),
            ),
            #[cfg(not(unix))]
            created: metadata.created().ok(),
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Stamp {
    identity: Identity,
    pub(super) content: u64,
}

impl Stamp {
    pub(crate) fn read(path: &Path) -> Result<Self, DiscoveryError> {
        // Check the path before opening (e.g. don't block on a named pipe).
        // Check the open handle and the name again after reading to catch a
        // replacement or an edit racing discovery.
        let identity = Identity::new(path, checked_metadata(path)?)?;
        let file = File::open(path).at(path)?;
        // Hash the reader's chunks directly, avoiding a zeroed 16 KiB
        // scratch buffer for every small module.
        let mut reader = BufReader::with_capacity(16 * 1024, &file);
        let mut hash = DefaultHasher::new();
        let mut bytes = 0;
        loop {
            let chunk = match reader.fill_buf() {
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
                result => result.at(path)?,
            };
            if chunk.is_empty() {
                break;
            }
            hash.write(chunk);
            let count = chunk.len();
            reader.consume(count);
            bytes += count as u64;
            if bytes > identity.len {
                return Err(DiscoveryError::Changed(path.to_owned()));
            }
        }
        if bytes != identity.len
            || Identity::new(path, file.metadata().at(path)?)? != identity
            || Identity::new(path, checked_metadata(path)?)? != identity
        {
            return Err(DiscoveryError::Changed(path.to_owned()));
        }
        Ok(Self {
            identity,
            content: hash.finish(),
        })
    }
}
