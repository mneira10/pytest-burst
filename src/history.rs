//! Optional per-file scheduling hints. Discovery and dispatch never consult
//! the store to determine which tests exist or whether a file is safe to run.

use std::collections::{HashMap, HashSet};
use std::env;
use std::fs::{self, File};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::Duration;

use burst_discovery::Candidate;
use serde::{Deserialize, Serialize};

pub mod loadfile;

const VERSION: u8 = 1;
const MAX_ENTRIES: usize = 4096;
const MAX_BYTES: u64 = 192 * 1024;
const FILE: &str = "durations.json";
const LOCK: &str = "durations.lock";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    version: u8,
    // Newest run first. Only opaque keys and elapsed nanoseconds reach disk.
    entries: Vec<(u64, u64)>,
}

pub struct History {
    directory: PathBuf,
    scope: String,
    previous: HashMap<u64, u64>,
    pending: HashMap<u64, u64>,
    updates: Vec<(u64, u64)>,
}

pub struct Pending(Receiver<History>);

fn cache() -> Option<(PathBuf, String)> {
    Some((
        env::var_os("_PYTEST_BURST_HISTORY_DIR")?.into(),
        env::var("_PYTEST_BURST_HISTORY_SCOPE").ok()?,
    ))
}

/// Overlap the bounded read with discovery and worker launch. When disabled
/// or unable to start the reader, dropping the sender gives an immediate miss.
pub fn prefetch() -> Pending {
    let (tx, rx) = mpsc::channel();
    if let Some((directory, scope)) = cache() {
        let _ = thread::Builder::new()
            .name("history".into())
            .spawn(move || {
                let _ = tx.send(History::load(directory, scope));
            });
    }
    Pending(rx)
}

impl Pending {
    pub fn ready(self) -> Option<History> {
        // Allow a scheduling turn while Python workers initialize, even for
        // tiny suites. Take one snapshot or stay cold for the whole run.
        self.0.recv_timeout(Duration::from_millis(10)).ok()
    }
}

impl History {
    fn load(directory: PathBuf, scope: String) -> Self {
        let previous = read(&directory.join(FILE)).into_iter().collect();
        Self {
            directory,
            scope,
            previous,
            pending: HashMap::new(),
            updates: Vec::new(),
        }
    }

    pub fn estimate(&mut self, id: u64, candidate: &Candidate) -> Option<Duration> {
        let [arg] = candidate.args.as_slice() else {
            return None;
        };
        // Discovery normalizes the filename. Keep the entire selector suffix,
        // including any :: inside a parameter ID. A changed hash just misses.
        let selector = arg.split_once("::").map(|(_, suffix)| suffix);
        let mut hash = DefaultHasher::new();
        (
            &self.scope,
            &candidate.path,
            selector,
            candidate.content_fingerprint(),
        )
            .hash(&mut hash);
        let key = hash.finish();
        self.pending.insert(id, key);
        self.previous.get(&key).copied().map(Duration::from_nanos)
    }

    pub fn finish(&mut self, id: u64, status: i32, elapsed: Duration) {
        let Some(key) = self.pending.remove(&id) else {
            return;
        };
        if status != 0 || self.updates.len() == MAX_ENTRIES {
            return;
        }
        if let Ok(ns) = u64::try_from(elapsed.as_nanos()) {
            self.updates.push((key, ns.max(1)));
        }
    }

    pub fn save(self) {
        if !self.updates.is_empty() {
            let _ = publish(&self.directory, self.updates);
        }
    }
}

fn bounded_read(path: &Path, limit: u64) -> Option<Vec<u8>> {
    let meta = fs::symlink_metadata(path).ok()?;
    if !meta.is_file() || meta.len() > limit {
        return None;
    }
    let mut bytes = Vec::with_capacity(meta.len() as usize);
    File::open(path)
        .ok()?
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    (bytes.len() as u64 <= limit).then_some(bytes)
}

fn read(path: &Path) -> Vec<(u64, u64)> {
    let Some(snapshot) = bounded_read(path, MAX_BYTES)
        .and_then(|bytes| serde_json::from_slice::<Snapshot>(&bytes).ok())
    else {
        return Vec::new();
    };
    let mut seen = HashSet::new();
    if snapshot.version != VERSION
        || snapshot.entries.len() > MAX_ENTRIES
        || snapshot
            .entries
            .iter()
            .any(|&(key, ns)| ns == 0 || !seen.insert(key))
    {
        return Vec::new();
    }
    snapshot.entries
}

fn publish(directory: &Path, updates: Vec<(u64, u64)>) -> io::Result<()> {
    replace(directory, FILE, |path| {
        let mut seen = HashSet::new();
        let entries = updates
            .into_iter()
            .chain(read(path))
            .filter(|&(key, _)| seen.insert(key))
            .take(MAX_ENTRIES)
            .collect();
        serde_json::to_vec(&Snapshot {
            version: VERSION,
            entries,
        })
    })
}

fn replace(
    directory: &Path,
    name: &str,
    encode: impl FnOnce(&Path) -> serde_json::Result<Vec<u8>>,
) -> io::Result<()> {
    let path = directory.join(name);
    let lock_path = directory.join(LOCK);
    if !fs::symlink_metadata(directory)?.is_dir()
        || [&path, &lock_path]
            .iter()
            .any(|p| fs::symlink_metadata(p).is_ok_and(|m| !m.is_file()))
    {
        return Ok(());
    }
    // Lock a stable sibling, never the snapshot we replace. On contention
    // drop the update. An interrupted writer cannot leave a held OS lock.
    let lock = File::options()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(lock_path)?;
    if lock.try_lock().is_err() {
        return Ok(());
    }
    let bytes = encode(&path)?;
    // Create exclusively so a pre-existing link cannot redirect the write.
    let temp = directory.join(format!("durations.{}.tmp", std::process::id()));
    let mut file = File::create_new(&temp)?;
    let written = file.write_all(&bytes);
    drop(file);
    let result = written.and_then(|()| fs::rename(&temp, path));
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

#[cfg(test)]
mod tests;
