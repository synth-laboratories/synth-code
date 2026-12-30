//! What a model may not write back: the mark that stood in the place of a secret (SUB-1529).
//!
//! `python/synth_code/outgoing.py` takes secrets out of a model request and puts `[REDACTED:kind]` there.
//! A model that rewrites such a file would put the mark over the real key.
//!
//! Actor: any agent. Operation: a file change, a command or a script. Resource: the text on disk that the
//! model did not see. Nobody can allow it: the change says nothing about what it would destroy. A file
//! that holds the mark itself, such as a test of it, may keep it.
use std::fs::OpenOptions;
use std::io::Read;
#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use crate::effect_refusal::{EffectRefusal, bounded_cause};

const START: &str = "[REDACTED:";
const CODE: &str = "hidden_text_in_change";
/// Upper bound on workspace file reads performed synchronously inside `journal_actor`.
const WRITE_READ_BYTES_MAX: u64 = engine_core::limits::WRITE_READ_BYTES_MAX;

/// Each mark in TEXT.
fn marks(text: &str) -> impl Iterator<Item = &str> {
    text.match_indices(START).filter_map(|(at, _)| {
        let kind = text[at + START.len()..].find(|letter: char| !(letter.is_ascii_lowercase() || letter == '_'))?;
        let end = at + START.len() + kind;
        (kind > 0 && text[end..].starts_with(']')).then(|| &text[at..=end])
    })
}

/// The first mark that NEW holds more often than OLD does.
fn added<'a>(new: &'a str, old: &str) -> Option<&'a str> {
    marks(new).find(|mark| new.matches(mark).count() > old.matches(mark).count())
}

fn refusal(mark: &str, place: &str) -> EffectRefusal {
    EffectRefusal {
        code: CODE.to_owned(),
        stage: "tool_dispatch".to_owned(),
        cause: bounded_cause(&format!(
            "{mark} hides a secret from you. The real text is still in the file, so leave that part unchanged. \
             An edit that looks for the mark cannot match. Change only other lines, with command_run. {place}"
        )),
    }
}

/// Refuse a file change that puts a mark where the file at PATH, now OLD, has none.
pub(crate) fn in_file(path: &str, new: &str, old: &str) -> Option<EffectRefusal> {
    added(new, old).map(|mark| refusal(mark, path))
}

/// Refuse a script that holds a mark: what it changes is not known before it runs.
pub(crate) fn in_script(path: &str, text: &str) -> Option<EffectRefusal> {
    marks(text).next().map(|mark| refusal(mark, path))
}

/// Read at most `WRITE_READ_BYTES_MAX` bytes from a regular file (never following symlinks and
/// never blocking on FIFOs/sockets), returning `None` for non-regular, unreadable, oversized, or
/// non-UTF-8 files so callers fail closed.
fn read_bounded_regular_text(path: &Path) -> Option<String> {
    let sym_meta = std::fs::symlink_metadata(path).ok()?;
    if !sym_meta.file_type().is_file() || sym_meta.len() > WRITE_READ_BYTES_MAX {
        return None;
    }
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    let file = options.open(path).ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() || meta.len() > WRITE_READ_BYTES_MAX {
        return None;
    }
    let mut bytes = Vec::new();
    file.take(WRITE_READ_BYTES_MAX.saturating_add(1))
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() as u64 > WRITE_READ_BYTES_MAX {
        return None;
    }
    String::from_utf8(bytes).ok()
}

/// Refuse a command that holds a mark and changes something, unless each of WRITES, named from
/// WORKSPACE, is a file with that mark in it.
pub(crate) fn in_command(workspace: &Path, words: &[&str], writes: &[String]) -> Option<EffectRefusal> {
    if writes.is_empty() {
        return None;
    }
    let holds = |path: &String, mark: &str| {
        read_bounded_regular_text(&workspace.join(path)).is_some_and(|text| text.contains(mark))
    };
    words
        .iter()
        .flat_map(|word| marks(word))
        .find(|mark| !writes.iter().all(|path| holds(path, mark)))
        .map(|mark| refusal(mark, ""))
}

#[cfg(test)]
mod tests {
    use super::*;

    const MARK: &str = "[REDACTED:github_token]";

    #[test]
    fn a_change_may_keep_a_mark_of_the_file_and_never_add_one() {
        let (hidden, own) = (format!("a\nkey={MARK}\n"), format!("print('{MARK}')\n"));
        assert!(in_file("a.env", &hidden, "a\nkey=real\n").is_some());
        assert!(in_file("a.env", &hidden, "").is_some(), "a new file");
        assert!(in_file("t.py", &format!("{own}x\n"), &own).is_none());
        assert!(in_file("t.py", &format!("{own}{own}"), &own).is_some(), "one more than the file has");
        for plain in ["[REDACTED]", "[REDACTED:]", "[REDACTED:a", "[REDACTED:A]", "[redacted:a]", "é[REDACTED:é]"] {
            assert!(in_file("a", plain, "").is_none(), "{plain}");
        }
    }

    #[test]
    fn a_command_that_changes_a_file_may_not_name_a_mark_that_the_file_lacks() -> std::io::Result<()> {
        let folder = std::env::temp_dir().join(format!("hidden-text-{}", std::process::id()));
        std::fs::create_dir_all(&folder)?;
        std::fs::write(folder.join("own.py"), MARK)?;
        std::fs::write(folder.join("key.env"), "key=real")?;
        let command = format!("sed -i 's/{}/x/' key.env", MARK);
        let refused = |writes: &[&str]| {
            in_command(&folder, &[&command], &writes.iter().map(|path| (*path).to_owned()).collect::<Vec<_>>())
        };
        assert!(refused(&["key.env"]).is_some() && refused(&["."]).is_some() && refused(&["own.py", "key.env"]).is_some());
        assert!(refused(&["own.py"]).is_none() && refused(&[]).is_none());
        let cause = refused(&["key.env"]).map(|refusal| refusal.cause).unwrap_or_default();
        assert!(cause.contains("leave that part unchanged") && cause.contains("cannot match") && !cause.ends_with('…'), "{cause}");
        std::fs::remove_dir_all(&folder)
    }

    #[test]
    fn in_command_rejects_symlinks_oversized_files_and_fifos_without_blocking() -> std::io::Result<()> {
        let folder = std::env::temp_dir().join(format!("hidden-text-bounds-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&folder);
        std::fs::create_dir_all(&folder)?;
        std::fs::write(folder.join("real.txt"), MARK)?;
        #[cfg(unix)]
        std::os::unix::fs::symlink(folder.join("real.txt"), folder.join("link.txt"))?;

        // Oversized regular file (> 4 MiB) containing the mark at byte 0 must be refused.
        let big_path = folder.join("huge.txt");
        let big = std::fs::File::create(&big_path)?;
        big.set_len(WRITE_READ_BYTES_MAX + 1)?;
        drop(big);
        {
            use std::io::Write;
            let mut f = OpenOptions::new().write(true).open(&big_path)?;
            f.write_all(MARK.as_bytes())?;
        }

        #[cfg(unix)]
        {
            let fifo_path = folder.join("pipe.fifo");
            let c_path = std::ffi::CString::new(fifo_path.to_string_lossy().as_bytes())
                .map_err(|err| std::io::Error::new(std::io::ErrorKind::InvalidInput, err))?;
            // SAFETY: valid NUL-terminated path with owner rw mode.
            assert_eq!(unsafe { libc::mkfifo(c_path.as_ptr(), 0o600) }, 0);
            assert!(
                in_command(&folder, &[MARK], &["pipe.fifo".to_owned()]).is_some(),
                "FIFO in writes must be refused without blocking"
            );
            assert!(
                in_command(&folder, &[MARK], &["link.txt".to_owned()]).is_some(),
                "symlink in writes must be refused"
            );
        }

        assert!(
            in_command(&folder, &[MARK], &["huge.txt".to_owned()]).is_some(),
            "file larger than 4 MiB must be refused"
        );
        assert!(
            in_command(&folder, &[MARK], &["real.txt".to_owned()]).is_none(),
            "regular bounded file containing mark stays allowed"
        );

        std::fs::remove_dir_all(&folder)
    }
}
