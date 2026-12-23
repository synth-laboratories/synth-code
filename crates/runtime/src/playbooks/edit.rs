//! Pure text edits on a playbook body, by the seed format's fixed headings and stable ids
//! (`synth_code_plugins/subagents/playbooks/README.md`, "Format rules").

use engine_core::limits::{PLAYBOOK_LESSONS_MAX, PLAYBOOK_LINES_MAX};
use serde::{Deserialize, Serialize};

use super::PlaybookRefusal;

/// A section an agent may revise item by item.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Section {
    Heuristics,
    Scenarios,
}

impl Section {
    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::Heuristics => "heuristics",
            Self::Scenarios => "scenarios",
        }
    }

    const fn heading(self) -> &'static str {
        match self {
            Self::Heuristics => "## Heuristics",
            Self::Scenarios => "## Scenarios",
        }
    }

    /// The first line of item `id` in this section's format.
    fn item_head(self, id: &str) -> String {
        match self {
            Self::Heuristics => format!("- **{id}.**"),
            Self::Scenarios => format!("| {id} |"),
        }
    }

    fn render(self, id: &str, change: &str, provisional: bool) -> String {
        let tag = if provisional { " *(provisional)*" } else { "" };
        match self {
            Self::Heuristics => format!("- **{id}.** {change}{tag}"),
            Self::Scenarios => format!("| {id} | {change}{tag} |"),
        }
    }

    /// Whether `line` belongs to an item (its head or a continuation) in this section.
    fn is_item_line(self, line: &str) -> bool {
        match self {
            Self::Heuristics => line.starts_with("- ") || line.starts_with("  "),
            Self::Scenarios => line.starts_with('|'),
        }
    }
}

const LESSONS: &str = "## Lessons";
/// Longest stable id (`M-H12`, `V-S3`); ids are short labels, never prose.
const ID_CHARS_MAX: usize = 16;

/// `[start, end)` line range of the section under `heading`, heading line excluded.
fn section(lines: &[&str], heading: &str) -> Result<(usize, usize), PlaybookRefusal> {
    let start = lines
        .iter()
        .position(|line| line.trim_end() == heading)
        .ok_or(PlaybookRefusal::SectionMissing)?
        + 1;
    let end = lines[start..].iter().position(|line| line.starts_with("## ")).map_or(lines.len(), |at| start + at);
    Ok((start, end))
}

/// Lessons are the bullets of the Lessons section.
pub(crate) fn lesson_count(body: &str) -> Result<usize, PlaybookRefusal> {
    let lines: Vec<&str> = body.lines().collect();
    let (start, end) = section(&lines, LESSONS)?;
    Ok(lines[start..end].iter().filter(|line| line.starts_with("- ")).count())
}

fn single_line(text: &str) -> Result<&str, PlaybookRefusal> {
    let text = text.trim();
    if text.is_empty() || text.contains('\n') {
        return Err(PlaybookRefusal::TextInvalid);
    }
    Ok(text)
}

fn join(lines: Vec<String>) -> Result<String, PlaybookRefusal> {
    if lines.len() > PLAYBOOK_LINES_MAX {
        return Err(PlaybookRefusal::SizeExceeded { lines: lines.len(), max: PLAYBOOK_LINES_MAX });
    }
    Ok(lines.join("\n") + "\n")
}

/// Insert `line` after the last non-blank line of `[start, end)`.
fn insert_at_end(lines: &mut Vec<String>, start: usize, end: usize, line: String) {
    let at = (start..end).rev().find(|&i| !lines[i].trim().is_empty()).map_or(start, |i| i + 1);
    lines.insert(at, line);
}

/// Remove the lessons numbered `numbers` (1-based, in section order): a consolidation folds
/// them into a heuristic; the previous revision keeps them as the archive.
pub(crate) fn consolidate_lessons(body: &str, numbers: &[usize]) -> Result<String, PlaybookRefusal> {
    let borrowed: Vec<&str> = body.lines().collect();
    let (start, end) = section(&borrowed, LESSONS)?;
    let lessons: Vec<usize> = (start..end).filter(|&i| borrowed[i].starts_with("- ")).collect();
    let mut drop = Vec::with_capacity(numbers.len());
    for &number in numbers {
        let at = number.checked_sub(1).and_then(|index| lessons.get(index)).ok_or(PlaybookRefusal::LessonUnknown { lesson: number })?;
        drop.push(*at);
    }
    let lines = borrowed.iter().enumerate().filter(|(i, _)| !drop.contains(i)).map(|(_, line)| (*line).to_owned()).collect();
    join(lines)
}

/// Append one lesson citing `cites` (journal seqs of `run`).
pub(crate) fn append_lesson(body: &str, run: &str, text: &str, cites: &[i64]) -> Result<String, PlaybookRefusal> {
    let text = single_line(text)?;
    if cites.is_empty() {
        return Err(PlaybookRefusal::LessonUncited);
    }
    let count = lesson_count(body)?;
    if count >= PLAYBOOK_LESSONS_MAX {
        return Err(PlaybookRefusal::ConsolidateRequired { lessons: count, max: PLAYBOOK_LESSONS_MAX });
    }
    let facts = cites.iter().map(i64::to_string).collect::<Vec<_>>().join(", ");
    let borrowed: Vec<&str> = body.lines().collect();
    let (start, end) = section(&borrowed, LESSONS)?;
    let mut lines: Vec<String> = borrowed.into_iter().map(str::to_owned).collect();
    insert_at_end(&mut lines, start, end, format!("- [{run}] {text} (facts: {facts})"));
    join(lines)
}

/// Replace item `id` of `section`, or add it at the section's end when it is new.
pub(crate) fn revise_item(
    body: &str,
    section_kind: Section,
    id: &str,
    change: &str,
    provisional: bool,
) -> Result<String, PlaybookRefusal> {
    check_id(id)?;
    let change = single_line(change)?;
    let borrowed: Vec<&str> = body.lines().collect();
    let (start, end) = section(&borrowed, section_kind.heading())?;
    let head = section_kind.item_head(id);
    let mut lines: Vec<String> = borrowed.into_iter().map(str::to_owned).collect();
    let rendered = section_kind.render(id, change, provisional);
    match (start..end).find(|&i| lines[i].starts_with(&head)) {
        Some(at) => {
            let continuation = (at + 1..end)
                .take_while(|&i| section_kind == Section::Heuristics && lines[i].starts_with("  "))
                .count();
            lines.splice(at..at + 1 + continuation, [rendered]);
        }
        None => {
            let last = (start..end).rev().find(|&i| section_kind.is_item_line(&lines[i]));
            match last {
                Some(at) => lines.insert(at + 1, rendered),
                None => insert_at_end(&mut lines, start, end, rendered),
            }
        }
    }
    join(lines)
}

/// The provisional marker `render` appends; promotion removes it.
const PROVISIONAL_TAG: &str = " *(provisional)*";

/// The section, first line and end (exclusive, continuations included) of item `id`.
fn find_item(lines: &[String], id: &str) -> Result<Option<(Section, usize, usize)>, PlaybookRefusal> {
    for kind in [Section::Heuristics, Section::Scenarios] {
        let borrowed: Vec<&str> = lines.iter().map(String::as_str).collect();
        let Ok((start, end)) = section(&borrowed, kind.heading()) else { continue };
        let head = kind.item_head(id);
        if let Some(at) = (start..end).find(|&i| lines[i].starts_with(&head)) {
            let continuation =
                (at + 1..end).take_while(|&i| kind == Section::Heuristics && lines[i].starts_with("  ")).count();
            return Ok(Some((kind, at, at + 1 + continuation)));
        }
        let struck = kind.struck_head(id);
        if (start..end).any(|i| lines[i].starts_with(&struck)) {
            return Err(PlaybookRefusal::AlreadyStruck);
        }
    }
    Ok(None)
}

impl Section {
    /// The first line of a struck-out item `id`.
    fn struck_head(self, id: &str) -> String {
        match self {
            Self::Heuristics => format!("- ~~**{id}.**~~"),
            Self::Scenarios => format!("| ~~{id}~~ |"),
        }
    }
}

fn check_id(id: &str) -> Result<(), PlaybookRefusal> {
    if id.is_empty() || id.len() > ID_CHARS_MAX || !id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') {
        return Err(PlaybookRefusal::ItemIdInvalid);
    }
    Ok(())
}

/// Clear the provisional marker of item `id` (a user or eval promotion).
pub(crate) fn promote_item(body: &str, id: &str) -> Result<String, PlaybookRefusal> {
    check_id(id)?;
    let mut lines: Vec<String> = body.lines().map(str::to_owned).collect();
    let (_, at, end) = find_item(&lines, id)?.ok_or(PlaybookRefusal::ItemUnknown)?;
    let tagged = (at..end).find(|&i| lines[i].contains(PROVISIONAL_TAG)).ok_or(PlaybookRefusal::NotProvisional)?;
    lines[tagged] = lines[tagged].replacen(PROVISIONAL_TAG, "", 1);
    join(lines)
}

/// Strike out item `id` as contradicted by the cited facts of `run`, keeping the record.
pub(crate) fn strike_item(body: &str, id: &str, run: &str, reason: &str, cites: &[i64]) -> Result<String, PlaybookRefusal> {
    check_id(id)?;
    let reason = single_line(reason)?;
    if cites.is_empty() {
        return Err(PlaybookRefusal::StrikeUncited);
    }
    let mut lines: Vec<String> = body.lines().map(str::to_owned).collect();
    let (kind, at, end) = find_item(&lines, id)?.ok_or(PlaybookRefusal::ItemUnknown)?;
    let facts = cites.iter().map(i64::to_string).collect::<Vec<_>>().join(", ");
    let struck = match kind {
        Section::Heuristics => format!("{} struck [{run}]: {reason} (facts: {facts})", kind.struck_head(id)),
        Section::Scenarios => format!("{} struck [{run}]: {reason} (facts: {facts}) |", kind.struck_head(id)),
    };
    lines.splice(at..end, [struck]);
    join(lines)
}
