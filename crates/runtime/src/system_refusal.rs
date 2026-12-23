//! The text an operating system gives a program that it refused an access. The text names no
//! cause: a sandbox, a file's mode and a read-only disk read the same.

/// macOS sandbox and system files (EPERM), a read-only mount such as Bubblewrap's (EROFS), file modes (EACCES).
const TEXTS: [&str; 3] = ["Operation not permitted", "Read-only file system", "Permission denied"];

pub(crate) fn is_reported(line: &str) -> bool {
    TEXTS.iter().any(|text| line.contains(text))
}
