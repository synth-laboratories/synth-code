//! Read committed Glyph rows from an endpoint: one producer file, or a Glyph directory
//! (`producers/<producer>/<epoch>.ndjson`, a Harbor job dir, a Hillclimb Glyph dir).
//! Only newline-terminated lines are read; a torn tail waits for the next pass.
use std::fs::File;
use std::io::{self, BufRead, BufReader, Seek, SeekFrom};
use std::path::{Path, PathBuf};

/// How deep a Glyph directory nests producer files (`<root>/producers/<id>/<epoch>.ndjson`).
const DIRECTORY_DEPTH_MAX: usize = 3;
const PRODUCER_SUFFIX: &str = "ndjson";

/// The endpoint's producer files, sorted. A missing endpoint has none yet.
pub(super) fn files(endpoint: &Path) -> io::Result<Vec<PathBuf>> {
    let mut found = Vec::new();
    match std::fs::metadata(endpoint) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
        Ok(meta) if meta.is_file() => found.push(endpoint.to_path_buf()),
        Ok(_) => walk(endpoint, 0, &mut found)?,
    }
    found.sort();
    Ok(found)
}

fn walk(directory: &Path, depth: usize, found: &mut Vec<PathBuf>) -> io::Result<()> {
    for entry in std::fs::read_dir(directory)? {
        let path = entry?.path();
        if path.is_dir() {
            if depth < DIRECTORY_DEPTH_MAX {
                walk(&path, depth + 1, found)?;
            }
        } else if path.extension().is_some_and(|ext| ext == PRODUCER_SUFFIX) {
            found.push(path);
        }
    }
    Ok(())
}

/// Up to `rows_max` complete lines from byte `offset`, each with the offset after it.
pub(super) fn lines(path: &Path, offset: u64, rows_max: usize) -> io::Result<Vec<(Vec<u8>, u64)>> {
    let mut reader = BufReader::new(File::open(path)?);
    reader.seek(SeekFrom::Start(offset))?;
    let mut out = Vec::new();
    let mut at = offset;
    while out.len() < rows_max {
        let mut line = Vec::new();
        let read = reader.read_until(b'\n', &mut line)?;
        if read == 0 || line.last() != Some(&b'\n') {
            break;
        }
        at += u64::try_from(read).unwrap_or(u64::MAX);
        line.pop();
        out.push((line, at));
    }
    Ok(out)
}
