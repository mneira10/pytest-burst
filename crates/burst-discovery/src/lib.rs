//! Streaming file discovery for pytest's built-in Python collector.
//!
//! Call after pytest has resolved configuration and checked collection hooks.
//! This crate never imports tests or predicts their items. See the crate README
//! for the preflight contract and handling of late errors.
//!
//! ```no_run
//! use burst_discovery::{discover, Config, DiscoveryError};
//!
//! let mut config = Config::new(std::env::current_dir().unwrap());
//! config.paths = vec!["tests/test_cart.py::test_checkout[red::blue]".into()];
//! for result in discover(config)? {
//!     let candidate = result?;
//!     // Queue the candidate. Immediately before assigning it to a worker:
//!     candidate.validate()?;
//!     // Pass candidate.args unchanged to pytest in the same working directory.
//! }
//! # Ok::<(), DiscoveryError>(())
//! ```

mod index;
mod patterns;
mod walk;

use std::error::Error;
use std::fmt;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub use index::{Change, FileIndex};
pub use walk::{discover, Discovery};

/// Resolved pytest settings. Use `new` for pytest 8.4/9 defaults.
#[derive(Clone, Debug)]
pub struct Config {
    pub cwd: PathBuf,
    /// Positional paths and node IDs after pytest resolves testpaths. Empty means cwd.
    pub paths: Vec<String>,
    pub python_files: Vec<String>,
    pub norecursedirs: Vec<String>,
    pub ignore: Vec<String>,
    pub ignore_glob: Vec<String>,
    pub collect_in_virtualenv: bool,
}

impl Config {
    pub fn new(cwd: impl Into<PathBuf>) -> Self {
        Self {
            cwd: cwd.into(),
            paths: Vec::new(),
            python_files: ["test_*.py", "*_test.py"].map(String::from).into(),
            norecursedirs: [
                "*.egg",
                ".*",
                "_darcs",
                "build",
                "CVS",
                "dist",
                "node_modules",
                "venv",
                "{arch}",
            ]
            .map(String::from)
            .into(),
            ignore: Vec::new(),
            ignore_glob: Vec::new(),
            collect_in_virtualenv: false,
        }
    }
}

/// A single file. Pytest collects and selects the items in it.
#[derive(Clone, Debug)]
pub struct Candidate {
    /// Absolute path, normalized lexically as in pytest.
    pub path: PathBuf,
    /// Complete pytest arguments for this file, including original explicit selectors.
    pub args: Vec<String>,
    /// Only present when scanning with a [FileIndex].
    pub change: Option<Change>,
    stamp: index::Stamp,
    cwd: std::sync::Arc<Path>,
}

impl Candidate {
    /// A hint for scheduling, computed during discovery. This non-cryptographic
    /// hash can change between builds and never replaces dispatch validation.
    pub fn content_fingerprint(&self) -> u64 {
        self.stamp.content
    }

    /// Reopen and fingerprint this file immediately before dispatch.
    /// Treat any error as stale work and stop the run.
    pub fn validate(&self) -> Result<(), DiscoveryError> {
        walk::check_parents(&self.path, &self.cwd)?;
        if self.stamp != index::Stamp::read(&self.path)? {
            return Err(DiscoveryError::Changed(self.path.clone()));
        }
        Ok(())
    }
}

/// Before execution, defer unsupported cases to pytest. After execution starts,
/// surface all errors as failures without replaying previously dispatched work.
#[derive(Debug)]
pub enum DiscoveryError {
    Unsupported { path: PathBuf, reason: &'static str },
    Io { path: PathBuf, source: io::Error },
    Changed(PathBuf),
}

impl DiscoveryError {
    fn unsupported(path: &Path, reason: &'static str) -> Self {
        Self::Unsupported {
            path: path.to_owned(),
            reason,
        }
    }
}

impl fmt::Display for DiscoveryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unsupported { path, reason } => write!(
                f,
                "{} requires pytest collection ({reason})",
                path.display()
            ),
            Self::Io { path, source } => write!(f, "cannot discover {} ({source})", path.display()),
            Self::Changed(path) => write!(
                f,
                "test file changed during discovery or while queued ({})",
                path.display()
            ),
        }
    }
}

impl Error for DiscoveryError {
    fn source(&self) -> Option<&(dyn Error + 'static)> {
        match self {
            Self::Io { source, .. } => Some(source),
            _ => None,
        }
    }
}

trait AtPath<T> {
    fn at(self, path: &Path) -> Result<T, DiscoveryError>;
}

impl<T> AtPath<T> for io::Result<T> {
    fn at(self, path: &Path) -> Result<T, DiscoveryError> {
        self.map_err(|source| DiscoveryError::Io {
            path: path.to_owned(),
            source,
        })
    }
}

/// pytest uses os.path.abspath, which folds ".." without dereferencing symlinks.
fn absolute(cwd: &Path, path: &Path) -> PathBuf {
    let mut result = PathBuf::new();
    for part in cwd.join(path).components() {
        if part == std::path::Component::ParentDir {
            result.pop();
        } else {
            result.push(part);
        }
    }
    result
}

fn utf8(path: &Path) -> Result<&str, DiscoveryError> {
    path.to_str()
        .ok_or_else(|| DiscoveryError::unsupported(path, "non-UTF-8 path"))
}

/// pytest distinguishes aliases by their spelling. Do not silently follow or
/// merge them, even if both names currently resolve to the same inode.
fn checked_metadata(path: &Path) -> Result<fs::Metadata, DiscoveryError> {
    let metadata = fs::symlink_metadata(path).at(path)?;
    #[cfg(windows)]
    let is_link = {
        use std::os::windows::fs::MetadataExt;
        // FILE_ATTRIBUTE_REPARSE_POINT includes junctions as well as symlinks.
        metadata.file_attributes() & 0x400 != 0
    };
    #[cfg(not(windows))]
    let is_link = metadata.is_symlink();
    if is_link {
        return Err(DiscoveryError::unsupported(
            path,
            "symlink or reparse point",
        ));
    }
    Ok(metadata)
}
