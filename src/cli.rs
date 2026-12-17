use std::env;
use std::ffi::OsString;
use std::io;
use std::path::Path;
use std::process::Command;

// A wheel can be invoked by absolute path without activating its virtualenv.
fn interpreter(binary: &Path) -> OsString {
    let sibling = binary.with_file_name(if cfg!(windows) {
        "python.exe"
    } else {
        "python"
    });
    if sibling.is_file() {
        sibling.into_os_string()
    } else {
        "python".into()
    }
}

fn pytest(binary: &Path, args: impl Iterator<Item = OsString>) -> Command {
    let mut cmd = Command::new(interpreter(binary));
    // Let pytest parse the user's command once. The plugin calls this same
    // executable with --controller, bypassing this branch. Later CLI options
    // (including -n 0) override these defaults.
    cmd.env("PYTEST_BURST_EXECUTABLE", binary)
        .args([
            "-m",
            "pytest",
            "-p",
            "no:xdist",
            "-p",
            "no:xdist.looponfail",
            "-p",
            "burst",
            "-n",
            "auto",
            "--dist=worksteal",
        ])
        .args(args);
    cmd
}

pub fn launch(args: impl Iterator<Item = OsString>) -> io::Result<i32> {
    let mut command = pytest(&env::current_exe()?, args);
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        Err(command.exec())
    }
    #[cfg(not(unix))]
    {
        Ok(command.status()?.code().unwrap_or(3))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn passes_selectors_verbatim_and_allows_serial_override() {
        let binary = Path::new("bin/burst");
        let args = ["-n", "0", "suite dir/test.py::test_it[a b]"];
        let command = pytest(binary, args.into_iter().map(OsString::from));
        let argv = command.get_args().collect::<Vec<_>>();
        assert!(argv.ends_with(&args.map(std::ffi::OsStr::new)));
        assert_eq!(
            command.get_envs().next().unwrap().1,
            Some(binary.as_os_str())
        );
    }

    #[test]
    fn uses_the_python_beside_an_installed_binary() {
        let here = env::current_exe().unwrap();
        let dir = here
            .parent()
            .unwrap()
            .join(format!("venv-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let python = dir.join(if cfg!(windows) {
            "python.exe"
        } else {
            "python"
        });
        std::fs::write(&python, []).unwrap();
        assert_eq!(interpreter(&dir.join("burst")), python.as_os_str());
        std::fs::remove_file(python).unwrap();
        std::fs::remove_dir(dir).unwrap();
    }
}
