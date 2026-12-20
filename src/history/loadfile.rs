//! One complete, ordered loadfile selection. Streaming elapsed time includes
//! collection and cannot stand in for the cost of an already collected unit.

use std::collections::{BTreeSet, HashMap};
use std::env;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::path::{Component, Path, PathBuf};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::Duration;

use burst_runtime::ControllerRequest;
use serde::{Deserialize, Serialize};

use super::{bounded_read, cache, replace};

const FILE: &str = "loadfile.json";
const VERSION: u8 = 1;
const MAX_FILES: usize = 128;
const MAX_BYTES: usize = 1024 * 1024;
const MAX_FILE_NS: u64 = Duration::from_secs(24 * 60 * 60).as_nanos() as u64;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    version: u8,
    selection: u64,
    // Always in the original unit order, even after several warm runs.
    nanos: Vec<u64>,
}

impl Snapshot {
    fn complete(&self) -> bool {
        self.nanos.iter().all(|n| (1..=MAX_FILE_NS).contains(n))
    }
}

pub struct Sources {
    directory: PathBuf,
    files: BTreeSet<PathBuf>,
    hash: DefaultHasher,
    previous: Option<Snapshot>,
}

pub fn prefetch(request: &ControllerRequest) -> Option<Receiver<Sources>> {
    let workers = request.workers;
    if request.dist != "loadfile"
        || !(2..MAX_FILES).contains(&workers)
        || request.paths.len() <= workers
        || request.paths.len() > MAX_FILES * 7
        || request.paths.iter().map(String::len).sum::<usize>() > MAX_BYTES
        || request.args.iter().any(|arg| arg == "--pyargs")
    {
        return None;
    }
    let (directory, scope) = cache()?;
    let paths = request.paths.clone();
    let (tx, rx) = mpsc::channel();
    thread::Builder::new()
        .name("loadfile-history".into())
        .spawn(move || {
            if let Ok(cwd) = env::current_dir() {
                if let Some(sources) = Sources::load(directory, &scope, workers, &cwd, &paths) {
                    let _ = tx.send(sources);
                }
            }
        })
        .ok()?;
    Some(rx)
}

impl Sources {
    pub(super) fn load(
        directory: PathBuf,
        scope: &str,
        workers: usize,
        cwd: &Path,
        paths: &[String],
    ) -> Option<Self> {
        // Only explicit controller targets can authorize a read. Never open
        // a file named by a worker's item.path or parse a path from a node ID.
        let mut hash = DefaultHasher::new();
        (scope, workers).hash(&mut hash);
        let mut files = BTreeSet::new();
        for arg in paths {
            let (raw, selector) = arg
                .split_once("::")
                .map_or((arg.as_str(), None), |(p, s)| (p, Some(s)));
            let path: PathBuf = cwd.join(raw).components().collect();
            let relative = path.strip_prefix(cwd).ok()?;
            if !relative
                .components()
                .all(|part| matches!(part, Component::Normal(_)))
                || path.extension()? != "py"
            {
                return None;
            }
            (&path, selector).hash(&mut hash);
            files.insert(path);
        }
        if files.len() <= workers || files.len() > (workers * 2).min(MAX_FILES) {
            return None;
        }
        let root = cwd.canonicalize().ok()?;
        let mut remaining = MAX_BYTES as u64;
        for path in &files {
            if path.canonicalize().ok()? != root.join(path.strip_prefix(cwd).ok()?) {
                return None;
            }
            let bytes = bounded_read(path, remaining)?;
            remaining -= bytes.len() as u64;
            bytes.hash(&mut hash);
        }
        let previous = bounded_read(&directory.join(FILE), 4096)
            .and_then(|bytes| serde_json::from_slice(&bytes).ok());
        Some(Self {
            directory,
            files,
            hash,
            previous,
        })
    }

    pub fn bind(
        mut self,
        items: &[(String, Option<String>)],
        units: &[Vec<usize>],
    ) -> Option<Timings> {
        // Bound hashing on the coordinator thread even for very long IDs.
        if units.len() != self.files.len()
            || items
                .iter()
                .map(|(id, key)| id.len() + key.as_ref().map_or(0, String::len))
                .sum::<usize>()
                > MAX_BYTES
        {
            return None;
        }
        // Hash all occurrences, including interleaving and repeated IDs.
        items.hash(&mut self.hash);
        let selection = self.hash.finish();
        let mut positions = HashMap::new();
        for (position, unit) in units.iter().enumerate() {
            let path = Path::new(items[unit[0]].1.as_deref()?);
            if !self.files.remove(path) {
                return None;
            }
            positions.insert(unit[0], position);
        }
        let estimates = self.previous.filter(|s| {
            s.version == VERSION
                && s.selection == selection
                && s.nanos.len() == units.len()
                && s.complete()
        });
        Some(Timings {
            directory: self.directory,
            positions,
            estimates: estimates.map(|s| s.nanos),
            current: Snapshot {
                version: VERSION,
                selection,
                nanos: vec![0; units.len()],
            },
        })
    }
}

pub struct Timings {
    directory: PathBuf,
    // First collection index -> cold position. Task IDs can change on reorder.
    positions: HashMap<usize, usize>,
    pub estimates: Option<Vec<u64>>,
    current: Snapshot,
}

impl Timings {
    pub fn finish(&mut self, first: usize, elapsed: Duration) {
        if let Ok(nanos) = u64::try_from(elapsed.as_nanos()) {
            self.current.nanos[self.positions[&first]] = nanos;
        }
    }

    pub(super) fn publish(self) {
        if self.current.complete() {
            let _ = replace(&self.directory, FILE, |_| serde_json::to_vec(&self.current));
        }
    }

    pub fn save(self) {
        // Workers have already shut down. Even a stalled cache filesystem
        // must not hold the controller open indefinitely.
        let (tx, rx) = mpsc::channel();
        if thread::Builder::new()
            .name("loadfile-save".into())
            .spawn(move || {
                self.publish();
                let _ = tx.send(());
            })
            .is_ok()
        {
            let _ = rx.recv_timeout(Duration::from_millis(25));
        }
    }
}
