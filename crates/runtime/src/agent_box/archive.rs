//! The tar form in which files go into and come out of a box.
//!
//! What comes out was made by a program in the box, so [`read`] takes only the plain kinds of
//! entry, checks each header, and stops at a byte budget.
use std::io::{self, Read, Write};

use engine_core::limits::BOX_ARCHIVE_NAME_BYTES_MAX;

const BLOCK: usize = 512;
const NAME: usize = 100;
/// The name that GNU tar gives to an entry that holds the next entry's long name.
const LONG: &str = "././@LongLink";

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Kind {
    File { executable: bool },
    Folder,
    Link { target: String },
    /// A second name of a file, a device, a pipe or a socket.
    Other,
}

#[derive(Debug)]
pub(super) struct Entry {
    /// As the archive has it, without a leading `./` and a trailing `/`. Empty for the root.
    pub(super) path: String,
    pub(super) kind: Kind,
    pub(super) bytes: u64,
}

fn invalid(what: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, what.to_owned())
}

pub(super) fn folder(out: &mut dyn Write, path: &str) -> io::Result<()> {
    header(out, &format!("{path}/"), b'5', 0o755, 0, "")
}

pub(super) fn link(out: &mut dyn Write, path: &str, target: &str) -> io::Result<()> {
    header(out, path, b'2', 0o777, 0, target)
}

/// Write one file. CONTENT must give exactly BYTES bytes.
pub(super) fn file(out: &mut dyn Write, path: &str, executable: bool, bytes: u64, content: &mut dyn Read) -> io::Result<()> {
    header(out, path, b'0', if executable { 0o755 } else { 0o644 }, bytes, "")?;
    if io::copy(&mut content.take(bytes), out)? != bytes {
        return Err(invalid("a file became shorter while it was copied"));
    }
    pad(out, bytes)
}

pub(super) fn end(out: &mut dyn Write) -> io::Result<()> {
    out.write_all(&[0; 2 * BLOCK])
}

fn pad(out: &mut dyn Write, bytes: u64) -> io::Result<()> {
    out.write_all(&[0; BLOCK][..padding(bytes)])
}

fn padding(bytes: u64) -> usize {
    let over = (bytes % BLOCK as u64) as usize;
    if over == 0 { 0 } else { BLOCK - over }
}

fn header(out: &mut dyn Write, path: &str, kind: u8, mode: u32, bytes: u64, target: &str) -> io::Result<()> {
    for (text, long) in [(path, b'L'), (target, b'K')] {
        if text.len() > NAME {
            block(out, LONG, long, 0o644, text.len() as u64 + 1, "")?;
            out.write_all(text.as_bytes())?;
            out.write_all(&[0])?;
            pad(out, text.len() as u64 + 1)?;
        }
    }
    block(out, path, kind, mode, bytes, target)
}

fn block(out: &mut dyn Write, path: &str, kind: u8, mode: u32, bytes: u64, target: &str) -> io::Result<()> {
    let mut head = [0_u8; BLOCK];
    let mut put = |at: usize, text: &[u8]| head[at..at + text.len()].copy_from_slice(text);
    put(0, &path.as_bytes()[..path.len().min(NAME)]);
    put(100, format!("{mode:07o}\0{0:07o}\0{0:07o}\0{bytes:011o}\0{0:011o}\0", 0).as_bytes());
    put(148, b"        ");
    put(156, &[kind]);
    put(157, &target.as_bytes()[..target.len().min(NAME)]);
    put(257, b"ustar  \0");
    let sum: u32 = head.iter().map(|byte| u32::from(*byte)).sum();
    head[148..156].copy_from_slice(format!("{sum:06o}\0 ").as_bytes());
    out.write_all(&head)
}

/// Give each entry of INPUT to EACH, which may read the entry's content. Refuses an archive that
/// is damaged, has an unknown kind of entry, or is longer than BUDGET bytes.
pub(super) fn read(
    input: &mut dyn Read,
    budget: u64,
    each: &mut dyn FnMut(Entry, &mut dyn Read) -> io::Result<()>,
) -> io::Result<()> {
    let mut input = input.take(budget);
    let (mut long_path, mut long_target) = (None, None);
    loop {
        let mut head = [0_u8; BLOCK];
        input.read_exact(&mut head).map_err(|error| match input.limit() {
            0 => invalid("the files are too large to copy out"),
            _ => error,
        })?;
        if head.iter().all(|byte| *byte == 0) {
            io::copy(&mut input, &mut io::sink())?;
            return Ok(());
        }
        let stated = octal(&head[148..156])?;
        let sum: u64 = head.iter().enumerate().map(|(at, byte)| if (148..156).contains(&at) { 32 } else { u64::from(*byte) }).sum();
        if stated != sum {
            return Err(invalid("a damaged archive"));
        }
        let bytes = octal(&head[124..136])?;
        let kind = head[156];
        if matches!(kind, b'L' | b'K') {
            if bytes > BOX_ARCHIVE_NAME_BYTES_MAX {
                return Err(invalid("a name is too long"));
            }
            let mut name = vec![0; bytes as usize];
            input.read_exact(&mut name)?;
            skip(&mut input, padding(bytes) as u64)?;
            let slot = if kind == b'L' { &mut long_path } else { &mut long_target };
            *slot = Some(text(&name)?);
            continue;
        }
        let path = match long_path.take() {
            Some(path) => path,
            None => short_path(&head)?,
        };
        let target = match long_target.take() {
            Some(target) => target,
            None => text(&head[157..257])?,
        };
        let kind = match kind {
            b'0' | 0 => Kind::File { executable: octal(&head[100..108])? & 0o100 != 0 },
            b'5' => Kind::Folder,
            b'2' => Kind::Link { target },
            b'1' | b'3' | b'4' | b'6' => Kind::Other,
            _ => return Err(invalid("an unknown kind of entry")),
        };
        let content = if matches!(kind, Kind::File { .. }) { bytes } else { 0 };
        let path = path.trim_end_matches('/');
        let path = if path == "." { "" } else { path.strip_prefix("./").unwrap_or(path) };
        let mut body = (&mut input).take(content);
        each(Entry { path: path.to_owned(), kind, bytes: content }, &mut body)?;
        let rest = body.limit();
        skip(&mut input, rest + padding(content) as u64)?;
    }
}

fn skip(input: &mut dyn Read, bytes: u64) -> io::Result<()> {
    if io::copy(&mut input.take(bytes), &mut io::sink())? != bytes {
        return Err(invalid("the archive ends early"));
    }
    Ok(())
}

fn short_path(head: &[u8; BLOCK]) -> io::Result<String> {
    let name = text(&head[..NAME])?;
    // The POSIX form keeps the start of a long path apart; the GNU form has other data there.
    let prefix = if &head[257..263] == b"ustar\0" { text(&head[345..500])? } else { String::new() };
    Ok(if prefix.is_empty() { name } else { format!("{prefix}/{name}") })
}

fn text(field: &[u8]) -> io::Result<String> {
    let end = field.iter().position(|byte| *byte == 0).unwrap_or(field.len());
    String::from_utf8(field[..end].to_vec()).map_err(|_| invalid("a name is not text"))
}

fn octal(field: &[u8]) -> io::Result<u64> {
    let digits = std::str::from_utf8(field).map_err(|_| invalid("a damaged number"))?;
    let digits = digits.trim_matches(['\0', ' ']);
    if digits.is_empty() {
        return Ok(0);
    }
    u64::from_str_radix(digits, 8).map_err(|_| invalid("a damaged number"))
}
