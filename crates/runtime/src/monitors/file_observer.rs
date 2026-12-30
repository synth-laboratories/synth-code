//! Safe, bounded workspace observer for `Source::File { glob }` monitors.
//!
//! Security invariants (fail-closed):
//! 1. Globs must be workspace-relative: absolute paths, `..` traversal, backslashes,
//!    and control characters are refused at both `monitor_create` validation and observation.
//! 2. Every matched path is canonicalized and verified strictly inside the canonical bound
//!    workspace root; escaping or dangling symlinks fail closed (`file_path_escape`).
//! 3. Directory walks, matched file count, and total read bytes are strictly bounded so
//!    synchronous ticker passes never stall `JOURNAL_TIMEOUT` or exhaust memory.
use super::model::{Observation, ObservationRefused, SourceStatus};
use super::tick::ObservedReading;
use engine_core::limits::{
    BLOB_STORE_BYTES_MAX, MONITOR_NAME_CHARS_MAX, MONITOR_OBSERVATION_FIELDS_MAX,
    PENDING_GLOBAL_MAX, TOOL_REFUSAL_CAUSE_CHARS_MAX,
};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;
use std::fs::{self, OpenOptions};
use std::io::{self, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Component, Path, PathBuf};

/// Maximum matched regular files aggregated in one file-monitor observation.
pub(crate) const FILE_MONITOR_FILES_MAX: usize = MONITOR_OBSERVATION_FIELDS_MAX;
/// Maximum directory entries inspected during one glob walk.
pub(crate) const FILE_MONITOR_WALK_ENTRIES_MAX: usize = PENDING_GLOBAL_MAX;
/// Maximum total bytes read across all matched files in one observation.
pub(crate) const FILE_MONITOR_BYTES_MAX: usize = BLOB_STORE_BYTES_MAX;
/// Maximum path segments permitted in a workspace-relative file glob.
const FILE_GLOB_SEGMENTS_MAX: usize = 12;
/// Maximum `**` recursive wildcard segments permitted in a single glob.
const FILE_GLOB_DOUBLE_STAR_MAX: usize = 2;
/// Directory names skipped during wildcard walks so dependency/build trees never exhaust
/// `FILE_MONITOR_WALK_ENTRIES_MAX`.
const RECURSIVE_WALK_SKIP_DIRS: [&str; 7] = [
    ".git",
    "node_modules",
    "target",
    ".venv",
    "build",
    "dist",
    "__pycache__",
];

/// Validate and normalize a workspace-relative file glob into path segments.
pub(crate) fn validate_file_glob(glob: &str) -> Result<Vec<String>, &'static str> {
    if glob.is_empty() {
        return Err("empty_glob");
    }
    if glob
        .bytes()
        .any(|b| b == 0 || b < 0x20 || b == 0x7f)
    {
        return Err("control_char_in_glob");
    }
    if glob.contains('\\') {
        return Err("backslash_in_glob");
    }
    if glob.starts_with('/') || Path::new(glob).is_absolute() {
        return Err("absolute_path_refused");
    }
    for component in Path::new(glob).components() {
        if matches!(
            component,
            Component::ParentDir | Component::RootDir | Component::Prefix(_)
        ) {
            return Err("parent_dir_traversal_refused");
        }
    }
    let mut segments = Vec::new();
    let mut double_stars = 0usize;
    for raw in glob.split('/') {
        if raw.is_empty() {
            return Err("empty_path_segment");
        }
        if raw == ".." {
            return Err("parent_dir_traversal_refused");
        }
        if raw == "." {
            continue;
        }
        if raw == "**" {
            double_stars += 1;
            if double_stars > FILE_GLOB_DOUBLE_STAR_MAX {
                return Err("too_many_recursive_wildcards");
            }
        }
        segments.push(raw.to_owned());
    }
    if segments.is_empty() {
        return Err("empty_glob");
    }
    if segments.len() > FILE_GLOB_SEGMENTS_MAX {
        return Err("glob_too_deep");
    }
    Ok(segments)
}

/// Observe workspace files matching `glob` strictly within `workspace_root`.
pub(crate) fn observe_file(
    workspace_root: &Path,
    glob: &str,
    observed_at_ms: u64,
) -> Result<ObservedReading, ObservationRefused> {
    let segments = validate_file_glob(glob)
        .map_err(|cause| file_failed(format!("file_glob_invalid:{cause}")))?;
    let workspace_real = canonical_workspace(workspace_root)?;
    let mut walk = WalkState::default();
    walk_segments(&workspace_real, &workspace_real, "", &segments, 0, &mut walk)?;

    let mut total_bytes: u64 = 0;
    let mut total_lines: u64 = 0;
    let mut total_non_empty: u64 = 0;
    let mut total_records: u64 = 0;
    let mut unique_lines: BTreeSet<[u8; 32]> = BTreeSet::new();
    let mut digest_hasher = Sha256::new();
    digest_hasher.update(b"synth.monitor.file.v1\n");

    let mut matched_paths = Vec::with_capacity(walk.matches.len());
    for (rel_path, real_path) in walk.matches {
        if !real_path.starts_with(&workspace_real) {
            return Err(file_failed(format!("file_path_escape:{rel_path}")));
        }
        let remaining = FILE_MONITOR_BYTES_MAX
            .saturating_sub(usize::try_from(total_bytes).unwrap_or(usize::MAX));
        let bytes = read_bounded_regular(&real_path, &rel_path, remaining)?;
        total_bytes = total_bytes.saturating_add(u64::try_from(bytes.len()).unwrap_or(u64::MAX));

        let file_sha = sha256_hex(&bytes);
        digest_hasher.update(format!("{}:{rel_path}\0{}\0{file_sha}\n", rel_path.len(), bytes.len()).as_bytes());

        let metrics = count_file_metrics(&rel_path, &bytes, &mut unique_lines);
        total_lines = total_lines.saturating_add(metrics.lines);
        total_non_empty = total_non_empty.saturating_add(metrics.non_empty_lines);
        total_records = total_records.saturating_add(metrics.records);
        matched_paths.push(rel_path);
    }

    let digest = hex_bytes(&digest_hasher.finalize());
    let files_count = u64::try_from(matched_paths.len()).unwrap_or(u64::MAX);
    let unique_count = u64::try_from(unique_lines.len()).unwrap_or(u64::MAX);
    let shape = build_shape(&matched_paths);
    let evidence_ref = build_evidence_ref(glob, &digest);

    let mut counts = BTreeMap::new();
    let mut fields = BTreeMap::new();
    for (name, value) in [
        ("files", files_count),
        ("bytes", total_bytes),
        ("lines", total_lines),
        ("non_empty_lines", total_non_empty),
        ("unique_lines", unique_count),
        ("records", total_records),
    ] {
        counts.insert(name.to_owned(), value);
        fields.insert(name.to_owned(), value as f64);
    }

    let observation = Observation {
        digest,
        changed_at_ms: observed_at_ms,
        fields,
        counts,
        shape,
        status: SourceStatus::Running,
        producer_disposition: None,
        disposition_label: None,
        source_evidence: None,
        measurement_state: BTreeMap::new(),
        reason: None,
    };
    Ok(ObservedReading {
        observation,
        evidence_ref: Some(evidence_ref),
        cause_seq: None,
        unavailable_fields: BTreeMap::new(),
    })
}

#[derive(Default)]
struct WalkState {
    visited_entries: usize,
    matches: BTreeMap<String, PathBuf>,
}

impl WalkState {
    fn visit_entry(&mut self) -> Result<(), ObservationRefused> {
        self.visited_entries = self.visited_entries.saturating_add(1);
        if self.visited_entries > FILE_MONITOR_WALK_ENTRIES_MAX {
            return Err(file_failed("file_walk_limit_exceeded".to_owned()));
        }
        Ok(())
    }

    fn insert_match(&mut self, rel: String, real: PathBuf) -> Result<(), ObservationRefused> {
        if !self.matches.contains_key(&rel) && self.matches.len() >= FILE_MONITOR_FILES_MAX {
            return Err(file_failed("file_match_limit_exceeded".to_owned()));
        }
        self.matches.insert(rel, real);
        Ok(())
    }
}

fn canonical_workspace(workspace: &Path) -> Result<PathBuf, ObservationRefused> {
    let real = fs::canonicalize(workspace)
        .map_err(|err| file_failed(format!("file_workspace_invalid:{}", sanitize(&err.to_string()))))?;
    let meta = fs::metadata(&real)
        .map_err(|err| file_failed(format!("file_workspace_invalid:{}", sanitize(&err.to_string()))))?;
    if !meta.is_dir() {
        return Err(file_failed("file_workspace_invalid:not_directory".to_owned()));
    }
    Ok(real)
}

fn walk_segments(
    workspace_real: &Path,
    dir_real: &Path,
    rel_prefix: &str,
    segments: &[String],
    depth: usize,
    state: &mut WalkState,
) -> Result<(), ObservationRefused> {
    let Some((first, rest)) = segments.split_first() else {
        return Ok(());
    };
    if first == "**" {
        if !rest.is_empty() {
            walk_segments(workspace_real, dir_real, rel_prefix, rest, depth, state)?;
        }
        if depth >= FILE_GLOB_SEGMENTS_MAX {
            return Ok(());
        }
        for name in sorted_dir_entries(dir_real, state)? {
            if name == ".git" {
                continue;
            }
            let child = dir_real.join(&name);
            let child_rel = join_rel(rel_prefix, &name);
            let Ok(sym_meta) = fs::symlink_metadata(&child) else {
                continue;
            };
            if sym_meta.file_type().is_symlink() {
                if rest.is_empty() {
                    if let Some((real, meta)) = resolve_contained(workspace_real, &child, &child_rel)?
                        && meta.is_file()
                    {
                        state.insert_match(child_rel, real)?;
                    }
                }
                continue;
            }
            if sym_meta.is_dir() && !RECURSIVE_WALK_SKIP_DIRS.contains(&name.as_str()) {
                let Some((real, _)) = resolve_contained(workspace_real, &child, &child_rel)? else {
                    continue;
                };
                walk_segments(workspace_real, &real, &child_rel, segments, depth + 1, state)?;
            } else if rest.is_empty() && sym_meta.is_file() {
                let Some((real, _)) = resolve_contained(workspace_real, &child, &child_rel)? else {
                    continue;
                };
                state.insert_match(child_rel, real)?;
            }
        }
        return Ok(());
    }

    if !has_wildcard(first) {
        let child = dir_real.join(first);
        let child_rel = join_rel(rel_prefix, first);
        let Some((real, meta)) = resolve_contained(workspace_real, &child, &child_rel)? else {
            return Ok(());
        };
        if rest.is_empty() {
            if meta.is_file() {
                state.insert_match(child_rel, real)?;
            } else if !meta.is_dir() {
                return Err(file_failed(format!("file_not_regular:{child_rel}")));
            }
        } else if meta.is_dir() {
            walk_segments(workspace_real, &real, &child_rel, rest, depth + 1, state)?;
        }
        return Ok(());
    }

    for name in sorted_dir_entries(dir_real, state)? {
        if !wildcard_match(first, &name) {
            continue;
        }
        let child = dir_real.join(&name);
        let child_rel = join_rel(rel_prefix, &name);
        let Some((real, meta)) = resolve_contained(workspace_real, &child, &child_rel)? else {
            continue;
        };
        if rest.is_empty() {
            if meta.is_file() {
                state.insert_match(child_rel, real)?;
            }
        } else if meta.is_dir()
            && !RECURSIVE_WALK_SKIP_DIRS.contains(&name.as_str())
            && !fs::symlink_metadata(&child).is_ok_and(|m| m.file_type().is_symlink())
        {
            walk_segments(workspace_real, &real, &child_rel, rest, depth + 1, state)?;
        }
    }
    Ok(())
}

fn sorted_dir_entries(dir: &Path, state: &mut WalkState) -> Result<Vec<String>, ObservationRefused> {
    let reader = match fs::read_dir(dir) {
        Ok(reader) => reader,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(err) => {
            return Err(file_failed(format!(
                "file_dir_read_failed:{}",
                sanitize(&err.to_string())
            )));
        }
    };
    let mut names = Vec::new();
    for entry in reader {
        state.visit_entry()?;
        let entry = entry.map_err(|err| {
            file_failed(format!("file_dir_entry_failed:{}", sanitize(&err.to_string())))
        })?;
        if let Some(name) = entry.file_name().to_str() {
            names.push(name.to_owned());
        }
    }
    names.sort();
    Ok(names)
}

fn resolve_contained(
    workspace_real: &Path,
    candidate: &Path,
    rel: &str,
) -> Result<Option<(PathBuf, fs::Metadata)>, ObservationRefused> {
    let sym_meta = match fs::symlink_metadata(candidate) {
        Ok(meta) => meta,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => {
            return Err(file_failed(format!(
                "file_stat_failed:{rel}:{}",
                sanitize(&err.to_string())
            )));
        }
    };
    if sym_meta.file_type().is_symlink() {
        let real = fs::canonicalize(candidate)
            .map_err(|_| file_failed(format!("file_path_escape:{rel}")))?;
        if !real.starts_with(workspace_real) {
            return Err(file_failed(format!("file_path_escape:{rel}")));
        }
        let meta = fs::metadata(&real)
            .map_err(|err| file_failed(format!("file_stat_failed:{rel}:{}", sanitize(&err.to_string()))))?;
        return Ok(Some((real, meta)));
    }
    let real = match fs::canonicalize(candidate) {
        Ok(real) => real,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => {
            return Err(file_failed(format!(
                "file_stat_failed:{rel}:{}",
                sanitize(&err.to_string())
            )));
        }
    };
    if !real.starts_with(workspace_real) {
        return Err(file_failed(format!("file_path_escape:{rel}")));
    }
    Ok(Some((real, sym_meta)))
}

fn read_bounded_regular(
    real_path: &Path,
    rel_path: &str,
    max_bytes: usize,
) -> Result<Vec<u8>, ObservationRefused> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(real_path)
        .map_err(|err| {
            if err.raw_os_error() == Some(libc::ELOOP) {
                file_failed(format!("file_path_escape:{rel_path}"))
            } else {
                file_failed(format!(
                    "file_open_failed:{rel_path}:{}",
                    sanitize(&err.to_string())
                ))
            }
        })?;
    let meta = file.metadata().map_err(|err| {
        file_failed(format!(
            "file_stat_failed:{rel_path}:{}",
            sanitize(&err.to_string())
        ))
    })?;
    if !meta.is_file() {
        return Err(file_failed(format!("file_not_regular:{rel_path}")));
    }
    let cap = u64::try_from(max_bytes).unwrap_or(u64::MAX);
    if meta.len() > cap {
        return Err(file_failed("file_bytes_limit_exceeded".to_owned()));
    }
    let mut bytes = Vec::new();
    file.take(cap.saturating_add(1))
        .read_to_end(&mut bytes)
        .map_err(|err| {
            file_failed(format!(
                "file_read_failed:{rel_path}:{}",
                sanitize(&err.to_string())
            ))
        })?;
    if bytes.len() > max_bytes {
        return Err(file_failed("file_bytes_limit_exceeded".to_owned()));
    }
    Ok(bytes)
}

struct FileLineMetrics {
    lines: u64,
    non_empty_lines: u64,
    records: u64,
}

fn count_file_metrics(
    rel_path: &str,
    bytes: &[u8],
    unique_lines: &mut BTreeSet<[u8; 32]>,
) -> FileLineMetrics {
    if bytes.is_empty() {
        return FileLineMetrics {
            lines: 0,
            non_empty_lines: 0,
            records: 0,
        };
    }
    let body = bytes.strip_suffix(b"\n").unwrap_or(bytes);
    let mut lines: u64 = 0;
    let mut non_empty_lines: u64 = 0;
    let mut json_lines: u64 = 0;
    for raw_line in body.split(|&b| b == b'\n') {
        lines = lines.saturating_add(1);
        let line = raw_line.strip_suffix(b"\r").unwrap_or(raw_line);
        let trimmed = line.trim_ascii();
        if trimmed.is_empty() {
            continue;
        }
        non_empty_lines = non_empty_lines.saturating_add(1);
        let digest: [u8; 32] = Sha256::digest(trimmed).into();
        unique_lines.insert(digest);
        if serde_json::from_slice::<serde_json::Value>(trimmed).is_ok() {
            json_lines = json_lines.saturating_add(1);
        }
    }
    let records = if rel_path.ends_with(".json") {
        match serde_json::from_slice::<serde_json::Value>(bytes) {
            Ok(serde_json::Value::Array(items)) => u64::try_from(items.len()).unwrap_or(u64::MAX),
            Ok(_) => 1,
            Err(_) => json_lines,
        }
    } else {
        json_lines
    };
    FileLineMetrics {
        lines,
        non_empty_lines,
        records,
    }
}

fn has_wildcard(segment: &str) -> bool {
    segment.contains('*') || segment.contains('?')
}

/// Iterative O(P * T) glob segment matcher supporting `*` and `?` with zero backtracking blowup.
fn wildcard_match(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti) = (0usize, 0usize);
    let (mut star_p, mut star_t) = (None, 0usize);
    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_p = Some(pi);
            star_t = ti;
            pi += 1;
        } else if let Some(sp) = star_p {
            pi = sp + 1;
            star_t += 1;
            ti = star_t;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

fn join_rel(prefix: &str, part: &str) -> String {
    if prefix.is_empty() {
        part.to_owned()
    } else {
        format!("{prefix}/{part}")
    }
}

fn build_shape(matched_paths: &[String]) -> String {
    let joined = matched_paths.join(",");
    if joined.chars().count() <= MONITOR_NAME_CHARS_MAX {
        return joined;
    }
    let digest = sha256_hex(joined.as_bytes());
    format!("{} files:{}", matched_paths.len(), &digest[..12])
}

fn build_evidence_ref(glob: &str, digest: &str) -> String {
    let prefix = "file://";
    let suffix = format!("#{}", &digest[..12]);
    let max_glob = MONITOR_NAME_CHARS_MAX.saturating_sub(prefix.len() + suffix.len());
    let truncated: String = glob.chars().take(max_glob).collect();
    format!("{prefix}{truncated}{suffix}")
}

fn sha256_hex(bytes: &[u8]) -> String {
    hex_bytes(&Sha256::digest(bytes))
}

fn hex_bytes(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn sanitize(raw: &str) -> String {
    raw.chars()
        .take(TOOL_REFUSAL_CAUSE_CHARS_MAX)
        .map(|ch| if ch.is_control() { ' ' } else { ch })
        .collect::<String>()
        .trim()
        .to_owned()
}

fn file_failed(cause: String) -> ObservationRefused {
    ObservationRefused::FileFailed {
        cause: sanitize(&cause),
    }
}

#[cfg(test)]
mod skip_dir_tests {
    use super::*;

    #[test]
    fn recursive_glob_skips_heavy_artifact_and_dependency_dirs() -> anyhow::Result<()> {
        let root = std::env::temp_dir().join(format!("file-observer-skip-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("src"))?;
        fs::write(root.join("src/keep.txt"), "hello\n")?;
        for skipped in RECURSIVE_WALK_SKIP_DIRS {
            let dir = root.join(skipped);
            fs::create_dir_all(&dir)?;
            fs::write(dir.join("ignored.txt"), "skip me\n")?;
        }

        let reading = observe_file(&root, "**/*.txt", 1).map_err(|err| anyhow::anyhow!("{err:?}"))?;
        assert_eq!(reading.observation.counts.get("files"), Some(&1));
        assert_eq!(reading.observation.shape, "src/keep.txt");

        // Explicit non-`**` globs targeting a skipped directory name still work.
        let explicit = observe_file(&root, "dist/*.txt", 2).map_err(|err| anyhow::anyhow!("{err:?}"))?;
        assert_eq!(explicit.observation.counts.get("files"), Some(&1));
        assert_eq!(explicit.observation.shape, "dist/ignored.txt");

        let _ = fs::remove_dir_all(&root);
        Ok(())
    }
}

#[cfg(test)]
#[test]
fn recursive_globs_skip_build_trees_but_literals_still_work() -> anyhow::Result<()> {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos();
    let root = std::env::temp_dir().join(format!("monitor-scope-{}-{nonce}", std::process::id()));
    fs::create_dir(&root)?;
    for folder in [
        "src",
        "target",
        "dist",
        "build",
        "node_modules",
        ".venv",
        "__pycache__",
    ] {
        fs::create_dir(root.join(folder))?;
        fs::write(root.join(folder).join("item.txt"), "ok")?;
    }
    for (pattern, expected) in [
        ("**/*.txt", "src/item.txt"),
        ("*/*.txt", "src/item.txt"),
        ("target/*.txt", "target/item.txt"),
    ] {
        let found = observe_file(&root, pattern, 1).map_err(|err| anyhow::anyhow!("{err:?}"))?;
        assert_eq!(found.observation.counts.get("files"), Some(&1));
        assert_eq!(found.observation.shape, expected);
    }
    fs::remove_dir_all(root)?;
    Ok(())
}
