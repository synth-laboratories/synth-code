//! Portable, inert documents. The evaluator has no host operations or loops.
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Document {
    pub schema: String,
    pub title: String,
    pub pages: Vec<Page>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Page {
    pub id: String,
    pub name: String,
    pub blocks: Vec<Block>,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Node {
    pub name: String,
    pub x: u8,
    pub y: u8,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Block {
    Text {
        label: String,
        value: String,
    },
    Code {
        label: String,
        value: String,
    },
    Metric {
        label: String,
        value: String,
    },
    Slider {
        label: String,
        min: i32,
        max: i32,
        number: i32,
    },
    Choice {
        label: String,
        options: Vec<String>,
        selected: usize,
    },
    Form {
        label: String,
        answer: Option<String>,
    },
    Table {
        #[serde(default, skip_serializing_if = "is_false")]
        editable: bool,
        label: String,
        rows: Vec<Vec<String>>,
    },
    Graph {
        #[serde(default, skip_serializing_if = "is_false")]
        editable: bool,
        label: String,
        directed: bool,
        nodes: Vec<Node>,
        edges: Vec<[usize; 2]>,
    },
    Calc {
        label: String,
        program: Vec<String>,
    },
}
pub fn identifier(s: &str) -> bool {
    (1..=48).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}
fn printable(s: &str, max: usize) -> bool {
    !s.trim().is_empty()
        && s.len() <= max
        && !s
            .chars()
            .any(|c| c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
}
fn evaluate(program: &[String], blocks: &[Block]) -> Option<i64> {
    if program.len() > 64 {
        return None;
    }
    let mut stack = Vec::<i64>::new();
    for token in program {
        if let Some(index) = token.strip_prefix('$') {
            stack.push(match blocks.get(index.parse::<usize>().ok()?)? {
                Block::Slider { number, .. } => i64::from(*number),
                Block::Choice { selected, .. } => i64::try_from(*selected).ok()?,
                Block::Graph { edges, .. } => i64::try_from(edges.len()).ok()?,
                Block::Form { answer, .. } => i64::from(answer.is_some()),
                _ => return None,
            });
            continue;
        }
        if let Ok(n) = token.parse::<i64>() {
            stack.push(n);
            continue;
        }
        let b = stack.pop()?;
        let a = stack.pop()?;
        stack.push(match token.as_str() {
            "+" => a.checked_add(b)?,
            "-" => a.checked_sub(b)?,
            "*" => a.checked_mul(b)?,
            "/" => a.checked_div(b)?,
            _ => return None,
        });
    }
    if stack.len() == 1 { stack.pop() } else { None }
}
impl Block {
    fn valid(&self, blocks: &[Block]) -> bool {
        match self {
            Self::Text { label, value }
            | Self::Code { label, value }
            | Self::Metric { label, value } => printable(label, 128) && printable(value, 4096),
            Self::Slider {
                label,
                min,
                max,
                number,
            } => printable(label, 128) && min < max && min <= number && number <= max,
            Self::Choice {
                label,
                options,
                selected,
            } => {
                printable(label, 128)
                    && (2..=12).contains(&options.len())
                    && *selected < options.len()
                    && options.iter().all(|s| printable(s, 80))
            }
            Self::Form { label, answer } => {
                printable(label, 128) && answer.as_ref().is_none_or(|v| printable(v, 512))
            }
            Self::Table { label, rows, .. } => {
                printable(label, 128)
                    && (1..=64).contains(&rows.len())
                    && (1..=8).contains(&rows[0].len())
                    && rows.iter().all(|row| {
                        row.len() == rows[0].len() && row.iter().all(|s| printable(s, 512))
                    })
            }
            Self::Calc { label, program } => {
                printable(label, 128) && evaluate(program, blocks).is_some()
            }
            Self::Graph {
                label,
                directed: _,
                editable: _,
                nodes,
                edges,
            } => {
                let mut names = BTreeSet::new();
                let mut coords = BTreeSet::new();
                printable(label, 128)
                    && (1..=32).contains(&nodes.len())
                    && edges.len() <= 128
                    && nodes.iter().all(|n| {
                        printable(&n.name, 48)
                            && names.insert(&n.name)
                            && n.x <= 100
                            && n.y <= 100
                            && coords.insert((n.x, n.y))
                    })
                    && edges
                        .iter()
                        .all(|[a, b]| a != b && *a < nodes.len() && *b < nodes.len())
            }
        }
    }
    pub fn render(&self, blocks: &[Block]) -> Option<Self> {
        match self {
            Self::Calc { label, program } => Some(Self::Metric {
                label: label.clone(),
                value: evaluate(program, blocks)?.to_string(),
            }),
            block => Some(block.clone()),
        }
    }
}
impl Document {
    pub fn valid(&self) -> bool {
        let mut ids = BTreeSet::new();
        self.schema == "synth.portal/1"
            && printable(&self.title, 160)
            && (1..=64).contains(&self.pages.len())
            && self.pages.iter().all(|p| {
                identifier(&p.id)
                    && ids.insert(&p.id)
                    && printable(&p.name, 96)
                    && (1..=32).contains(&p.blocks.len())
                    && p.blocks.iter().all(|b| b.valid(&p.blocks))
            })
    }
    pub fn replace(&mut self, page: Page) -> bool {
        let Some(index) = self.pages.iter().position(|p| p.id == page.id) else {
            return false;
        };
        self.pages[index] = page;
        true
    }
}

fn is_false(value: &bool) -> bool {
    !*value
}

/// Inputs address a block at an exact base revision. Only declared controls accept edits.
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Input {
    Slide {
        number: i32,
    },
    Choose {
        selected: usize,
    },
    Submit {
        answer: String,
    },
    Cell {
        row: usize,
        column: usize,
        value: String,
    },
    Toggle {
        from: usize,
        to: usize,
    },
}
impl Document {
    pub fn interact(&mut self, page: &str, index: usize, input: &Input) -> bool {
        let Some(block) = self
            .pages
            .iter_mut()
            .find(|p| p.id == page)
            .and_then(|p| p.blocks.get_mut(index))
        else {
            return false;
        };
        match (block, input) {
            (Block::Slider { number, .. }, Input::Slide { number: n }) => *number = *n,
            (Block::Choice { selected, .. }, Input::Choose { selected: n }) => *selected = *n,
            (Block::Form { answer, .. }, Input::Submit { answer: value }) => {
                *answer = Some(value.clone())
            }
            (
                Block::Table {
                    editable: true,
                    rows,
                    ..
                },
                Input::Cell { row, column, value },
            ) if *row > 0 => {
                let Some(cell) = rows.get_mut(*row).and_then(|r| r.get_mut(*column)) else {
                    return false;
                };
                *cell = value.clone();
            }
            (
                Block::Graph {
                    editable: true,
                    edges,
                    directed,
                    ..
                },
                Input::Toggle { from, to },
            ) => {
                let edge = [*from, *to];
                if let Some(i) = edges
                    .iter()
                    .position(|e| *e == edge || (!*directed && *e == [*to, *from]))
                {
                    edges.remove(i);
                } else {
                    edges.push(edge);
                }
            }
            _ => return false,
        }
        self.valid()
    }
}
