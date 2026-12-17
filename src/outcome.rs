// These are pytest.ExitCode values. NO_TESTS_COLLECTED is local to a file:
// deselection in one file must not mask a success or failure in another.
pub const NO_TESTS: i32 = 5;
pub const INTERRUPTED: i32 = 2;
pub const INTERNAL_ERROR: i32 = 3;

pub fn combine(run: i32, file: i32) -> Result<i32, String> {
    match (run, file) {
        (_, 5) => Ok(run),
        (5, 0..=4) => Ok(file),
        (0..=4, 0..=4) => Ok(run.max(file)),
        _ => Err(format!("unexpected pytest exit status {file}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_files_do_not_change_other_outcomes() {
        for status in 0..=5 {
            assert_eq!(combine(NO_TESTS, status), Ok(status));
            assert_eq!(combine(status, NO_TESTS), Ok(status));
        }
    }

    #[test]
    fn final_result_does_not_depend_on_completion_order() {
        for (series, expected) in [
            (vec![0, 5, 0], 0),
            (vec![1, 0, 5], 1),
            (vec![0, 2, 1], 2),
            (vec![4, 0, 1], 4),
        ] {
            let run = series.iter().copied().try_fold(NO_TESTS, combine);
            let reversed = series.into_iter().rev().try_fold(NO_TESTS, combine);
            assert_eq!(run, Ok(expected));
            assert_eq!(reversed, run);
        }
    }

    #[test]
    fn unknown_status_is_fatal() {
        assert!(combine(NO_TESTS, -1).is_err());
        assert!(combine(0, 42).is_err());
    }
}
