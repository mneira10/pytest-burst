//! The subset of fnmatch used on the fast path. pytest's fnmatch_ex matches
//! basenames unless the pattern has a separator. Unlike shell globbing, stars
//! can consume path separators and leading dots.
use std::borrow::Cow;
use std::fs;
use std::io::ErrorKind;
use std::path::{Path, MAIN_SEPARATOR};

use crate::{absolute, utf8, AtPath, Config, DiscoveryError};

struct Pattern {
    text: String,
    full_path: bool,
}

impl Pattern {
    fn new(raw: &str) -> Result<Self, DiscoveryError> {
        if raw.contains('[') {
            return Err(DiscoveryError::unsupported(
                Path::new(raw),
                "fnmatch character class",
            ));
        }
        let mut text = normcase(raw).into_owned();
        let full_path = text.contains(MAIN_SEPARATOR);
        if full_path && !Path::new(&text).is_absolute() {
            text = format!("*{MAIN_SEPARATOR}{text}");
        }
        Ok(Self { text, full_path })
    }

    fn matches(&self, path: &str) -> bool {
        let value = if self.full_path { path } else { basename(path) };
        wildcard(&self.text, value)
    }
}

pub(super) struct Patterns {
    python_files: Vec<Pattern>,
    norecursedirs: Vec<Pattern>,
    ignore: Vec<String>,
    ignore_glob: Vec<Pattern>,
    collect_in_virtualenv: bool,
}

impl Patterns {
    pub(super) fn new(config: &Config) -> Result<Self, DiscoveryError> {
        let absolute_name = |s: &String| {
            let path = absolute(&config.cwd, Path::new(s));
            Ok(normcase(utf8(&path)?).into_owned())
        };
        let compile = |items: &[String]| {
            items
                .iter()
                .map(|s| Pattern::new(s))
                .collect::<Result<_, _>>()
        };
        Ok(Self {
            python_files: compile(&config.python_files)?,
            norecursedirs: compile(&config.norecursedirs)?,
            ignore: config
                .ignore
                .iter()
                .map(absolute_name)
                .collect::<Result<_, _>>()?,
            ignore_glob: config
                .ignore_glob
                .iter()
                .map(|s| Pattern::new(&absolute_name(s)?))
                .collect::<Result<_, _>>()?,
            collect_in_virtualenv: config.collect_in_virtualenv,
        })
    }

    pub(super) fn ignored(&self, path: &Path) -> Result<bool, DiscoveryError> {
        let name = normcase(utf8(path)?);
        Ok(path.file_name().is_some_and(|s| s == "__pycache__")
            || self.ignore.iter().any(|s| s == &name)
            || self.ignore_glob.iter().any(|p| p.matches(&name)))
    }

    pub(super) fn skip_directory(&self, path: &Path) -> Result<bool, DiscoveryError> {
        let name = normcase(utf8(path)?);
        if self.norecursedirs.iter().any(|p| p.matches(&name)) {
            return Ok(true);
        }
        if self.collect_in_virtualenv {
            return Ok(false);
        }
        let marker = path.join("pyvenv.cfg");
        let pyvenv = fs::metadata(&marker);
        if pyvenv.as_ref().is_ok_and(|info| info.is_file()) {
            return Ok(true);
        }
        // Like pytest's _in_venv, a failed probe alone is not evidence of
        // a venv. The walk still reports errors reading unignored entries.
        if !path.join("conda-meta/history").is_file() {
            return Ok(false);
        }
        // Depending on the Python version an error on the first probe can
        // prevent pytest reaching the second. Never silently drop tests.
        if let Err(err) = pyvenv {
            if !matches!(err.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) {
                return Err(err).at(&marker);
            }
        }
        Ok(true)
    }

    pub(super) fn python_file(&self, path: &Path) -> Result<bool, DiscoveryError> {
        let name = normcase(utf8(path)?);
        // pytest's default doctest glob is test*.txt.
        if name.ends_with(".txt") && basename(&name).starts_with("test") {
            return Err(DiscoveryError::unsupported(path, "possible doctest file"));
        }
        Ok(path.extension().is_some_and(|ext| ext == "py")
            && self.python_files.iter().any(|p| p.matches(&name)))
    }
}

fn basename(path: &str) -> &str {
    path.rsplit(MAIN_SEPARATOR).next().unwrap()
}

fn normcase(text: &str) -> Cow<'_, str> {
    #[cfg(windows)]
    return Cow::Owned(text.replace('/', "\\").to_lowercase());
    #[cfg(not(windows))]
    Cow::Borrowed(text)
}

// On a mismatch only the most recent star needs to grow. No recursion or
// allocation, even for patterns containing many adjacent stars.
fn wildcard(pattern: &str, value: &str) -> bool {
    let mut pattern = pattern.chars();
    let mut value = value.chars();
    let mut star = None;
    loop {
        match pattern.next() {
            Some('*') => star = Some((pattern.clone(), value.clone())),
            Some(c) if value.next().is_some_and(|v| c == '?' || c == v) => {}
            None if value.as_str().is_empty() => return true,
            _ => {
                let Some((suffix, remaining)) = &mut star else {
                    return false;
                };
                if remaining.next().is_none() {
                    return false;
                }
                pattern = suffix.clone();
                value = remaining.clone();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    #[test]
    fn invalid_utf8_is_rejected_before_matching() {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;

        let patterns = Patterns::new(&Config::new(".")).unwrap();
        let path = Path::new(OsStr::from_bytes(b"test_\xff.py"));
        for result in [patterns.ignored(path), patterns.python_file(path)] {
            assert!(matches!(
                result,
                Err(DiscoveryError::Unsupported { path: p, reason: "non-UTF-8 path" }) if p == path
            ));
        }
    }

    #[test]
    fn fnmatch_is_anchored_and_matches_unicode_and_separators() {
        assert!(wildcard("test_?.py", "test_🐍.py"));
        assert!(!wildcard("test_?.py", "test_ab.py"));
        assert!(!wildcard("test_*.py", "pretest_a.py"));
        assert!(wildcard("a*b**/test_*.py", "abc/b/test_.py"));
        assert!(!wildcard("*_test.py", "x_test.pyc"));
        assert!(wildcard("*", ""));
    }
}
