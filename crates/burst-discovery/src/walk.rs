use std::collections::{BTreeMap, HashSet};
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::index::Stamp;
use crate::patterns::Patterns;
use crate::{
    absolute, checked_metadata, utf8, AtPath, Candidate, Config, DiscoveryError, FileIndex,
};

/// Start a cold scan. Check explicit targets and patterns now, then walk
/// directories on demand. No file index or previous run is needed.
pub fn discover(config: Config) -> Result<Discovery<'static>, DiscoveryError> {
    Discovery::new(config, None)
}

// Keep the entries in read_dir order. Indexing by the original position
// makes equal filenames stable without moving large Windows DirEntry values.
struct Entries {
    items: Vec<Option<fs::DirEntry>>,
    order: std::vec::IntoIter<(OsString, usize)>,
    ready: usize,
}

impl Entries {
    fn new(entries: Vec<fs::DirEntry>) -> Self {
        let mut order = entries
            .iter()
            .enumerate()
            .map(|(i, entry)| {
                let mut name = entry.file_name();
                // No directory entry has an empty name. Give pytest's
                // package initializer the smallest possible native key.
                if name == "__init__.py" && entry.file_type().is_ok_and(|kind| kind.is_file()) {
                    name.clear();
                }
                (name, i)
            })
            .collect::<Vec<_>>();

        // Sort a prefix for the first candidate, allowing for ignored
        // siblings. The rest only needs sorting if the walk continues.
        const PREFIX: usize = 16;
        let ready = order.len().min(PREFIX);
        if ready < order.len() {
            order.select_nth_unstable(ready);
        }
        order[..ready].sort_unstable();
        Self {
            items: entries.into_iter().map(Some).collect(),
            order: order.into_iter(),
            ready,
        }
    }

    fn next(&mut self) -> Option<fs::DirEntry> {
        if self.ready == 0 {
            self.order.as_mut_slice().sort_unstable();
            self.ready = self.order.len();
        }
        let (_, index) = self.order.next()?;
        self.ready -= 1;
        self.items[index].take()
    }
}

enum Pending {
    Directory(PathBuf),
    File(PathBuf, Vec<String>),
    Entries(Entries),
}

/// Depth-first scan. List one directory at a time, yielding each file before
/// opening later subdirectories. The first error ends the scan. A partial scan
/// never commits to the optional index.
pub struct Discovery<'a> {
    cwd: Arc<Path>,
    patterns: Patterns,
    pending: Vec<Pending>,
    grouped: bool,
    index: Option<(&'a mut FileIndex, FileIndex)>,
}

impl<'a> Discovery<'a> {
    pub(crate) fn new(
        mut config: Config,
        index: Option<&'a mut FileIndex>,
    ) -> Result<Self, DiscoveryError> {
        if config.cwd.is_relative() {
            config.cwd = std::env::current_dir().at(&config.cwd)?.join(config.cwd);
        }
        config.cwd = absolute(Path::new(""), &config.cwd);
        if !checked_metadata(&config.cwd)?.is_dir() {
            return Err(DiscoveryError::unsupported(
                &config.cwd,
                "invalid working directory",
            ));
        }
        let patterns = Patterns::new(&config)?;
        let mut pending = targets(&config)?;
        let grouped = pending
            .iter()
            .any(|p| matches!(p, Pending::File(_, args) if args.len() > 1));
        pending.reverse();
        Ok(Self {
            cwd: config.cwd.into(),
            patterns,
            pending,
            grouped,
            index: index.map(|previous| (previous, FileIndex::default())),
        })
    }

    /// True if any task has multiple explicit arguments for the same file.
    /// Single-argument protocols can fall back before starting the scan.
    pub fn has_grouped_selectors(&self) -> bool {
        self.grouped
    }

    fn visit_directory(&mut self, path: &Path) -> Result<(), DiscoveryError> {
        if !checked_metadata(path)?.is_dir() {
            return Err(DiscoveryError::unsupported(path, "replaced directory"));
        }
        let entries = fs::read_dir(path)
            .at(path)?
            .collect::<Result<Vec<_>, _>>()
            .at(path)?;
        self.pending.push(Pending::Entries(Entries::new(entries)));
        Ok(())
    }

    fn step(&mut self) -> Result<Option<Candidate>, DiscoveryError> {
        while let Some(pending) = self.pending.pop() {
            let (path, args) = match pending {
                Pending::Directory(path) => {
                    self.visit_directory(&path)?;
                    continue;
                }
                Pending::File(path, args) => (path, args),
                Pending::Entries(mut entries) => {
                    let Some(entry) = entries.next() else {
                        continue;
                    };
                    // Resume these siblings after any child directory.
                    if !entries.order.as_slice().is_empty() {
                        self.pending.push(Pending::Entries(entries));
                    }
                    let path = entry.path();
                    if self.patterns.ignored(&path)? {
                        continue;
                    }
                    let mut kind = entry.file_type().at(&path)?;
                    if kind.is_symlink() {
                        // A non-test file link is harmless. For directories and
                        // test files, never traverse a link or coalesce aliases.
                        kind = fs::metadata(&path).at(&path)?.file_type();
                    }
                    if kind.is_dir() {
                        if !self.patterns.skip_directory(&path)? {
                            self.visit_directory(&path)?;
                        }
                        continue;
                    }
                    if !kind.is_file() || !self.patterns.python_file(&path)? {
                        continue;
                    }
                    let arg = utf8(&path)?;
                    check_spelling(arg)?;
                    let args = vec![arg.to_owned()];
                    (path, args)
                }
            };
            let stamp = Stamp::read(&path)?;
            let change = self
                .index
                .as_mut()
                .map(|(previous, next)| next.record(previous, &path, &stamp));
            return Ok(Some(Candidate {
                path,
                args,
                change,
                stamp,
                cwd: self.cwd.clone(),
            }));
        }
        if let Some((previous, next)) = self.index.take() {
            previous.commit(next);
        }
        Ok(None)
    }
}

impl Iterator for Discovery<'_> {
    type Item = Result<Candidate, DiscoveryError>;

    fn next(&mut self) -> Option<Self::Item> {
        match self.step() {
            Ok(item) => item.map(Ok),
            Err(err) => {
                self.index = None;
                self.pending.clear();
                Some(Err(err))
            }
        }
    }
}

impl std::iter::FusedIterator for Discovery<'_> {}

fn check_spelling(path: &str) -> Result<(), DiscoveryError> {
    if path.is_empty() || path.contains('[') || path.contains("::") {
        return Err(DiscoveryError::unsupported(
            Path::new(path),
            "ambiguous pytest path",
        ));
    }
    Ok(())
}

// Do not rely on canonicalization: it would collapse distinct pytest arguments.
// Check ancestors again at dispatch in case a parent was replaced with a link.
pub(crate) fn check_parents(path: &Path, cwd: &Path) -> Result<(), DiscoveryError> {
    for parent in path.ancestors().skip(1) {
        if parent != cwd && cwd.starts_with(parent) {
            break;
        }
        checked_metadata(parent)?;
    }
    Ok(())
}

fn targets(config: &Config) -> Result<Vec<Pending>, DiscoveryError> {
    if config.paths.is_empty() {
        return Ok(vec![Pending::Directory(config.cwd.clone())]);
    }

    // Preflight just the requested paths, preserving argument order for
    // dispatch. pytest 8 and 9 disagree about some overlapping selections.
    let mut roots = Vec::new();
    let mut positions = BTreeMap::<PathBuf, usize>::new();
    let mut selectors = HashSet::new();
    for arg in &config.paths {
        // Everything after the first :: belongs to pytest, including further
        // separators or brackets in a generated parameter ID.
        let (raw, selector) = arg
            .split_once("::")
            .map_or((arg.as_str(), None), |(p, s)| (p, Some(s)));
        check_spelling(raw)?;
        let path = absolute(&config.cwd, Path::new(raw));
        if selector == Some("") {
            return Err(DiscoveryError::unsupported(&path, "empty selector"));
        }
        #[cfg(windows)]
        let key = PathBuf::from(utf8(&path)?.to_lowercase());
        #[cfg(not(windows))]
        let key = path.clone();
        if let Some(&i) = positions.get(&key) {
            match (&mut roots[i], selector) {
                (Pending::Directory(_), None) => continue,
                (Pending::File(_, args), Some(s))
                    if args[0].contains("::") && selectors.insert((i, s)) =>
                {
                    args.push(arg.clone());
                    continue;
                }
                _ => {
                    return Err(DiscoveryError::unsupported(
                        &path,
                        "duplicate or overlapping selections",
                    ))
                }
            }
        }
        check_parents(&path, &config.cwd)?;
        let metadata = checked_metadata(&path)?;
        positions.insert(key, roots.len());
        if metadata.is_dir() && selector.is_none() {
            roots.push(Pending::Directory(path));
        } else if metadata.is_file() && path.extension().is_some_and(|ext| ext == "py") {
            if let Some(s) = selector {
                selectors.insert((roots.len(), s));
            }
            roots.push(Pending::File(path, vec![arg.clone()]));
        } else {
            return Err(DiscoveryError::unsupported(
                &path,
                "expected a directory or regular Python file",
            ));
        }
    }

    // Path ordering places a directory immediately before its descendants.
    for (left, right) in positions.keys().zip(positions.keys().skip(1)) {
        if right.starts_with(left) {
            return Err(DiscoveryError::unsupported(
                right,
                "overlapping explicit paths",
            ));
        }
    }
    Ok(roots)
}
