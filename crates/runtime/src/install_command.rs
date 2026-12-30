//! Whether an ordinary command installs packages (SUB-1545).
//!
//! It reads the usual ways to write one. It does not see an install inside a script, a Makefile, a build tool, a
//! variable or an alias, and it does not know cargo, go, gem, brew and other package managers. So this is a pointer
//! to the checked way and no wall: the wall is that a command with network waits for the person.

/// What a command with network does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Installs {
    /// `install` of `command_run` can do the same.
    Covered(&'static str),
    /// Packages come in that nothing checked: another tool, a git address, a folder, another registry.
    Unchecked(&'static str),
}

const BEFORE: [&str; 7] = ["sudo", "env", "exec", "time", "nohup", "command", "nice"];
/// Options whose value stands in the next word.
const VALUED: [&str; 9] = ["--prefix", "-C", "--directory", "--project", "--python", "-p", "-w", "--workspace", "--cache-dir"];
const ELSEWHERE: [&str; 9] =
    ["-e", "--editable", "-i", "--index-url", "--extra-index-url", "--find-links", "-f", "--registry", "--index"];

/// What the words of an argument list install.
pub(crate) fn in_argv(argv: &[String]) -> Option<Installs> {
    let shell = argv.first().is_some_and(|program| matches!(base(program), "sh" | "bash" | "zsh" | "dash"));
    match argv.iter().position(|word| word.starts_with('-') && !word.starts_with("--") && word.ends_with('c')) {
        Some(at) if shell => argv.get(at + 1).and_then(|text| in_shell(text)),
        _ => one(&argv.iter().map(String::as_str).collect::<Vec<_>>()),
    }
}

/// What the commands of a shell text install. An unchecked one counts first.
pub(crate) fn in_shell(text: &str) -> Option<Installs> {
    let found: Vec<Installs> = text
        .split([';', '&', '|', '\n', '(', ')', '`', '{', '}'])
        .filter_map(|part| {
            let words: Vec<String> = part.split_whitespace().map(|word| word.replace(['"', '\''], "")).collect();
            one(&words.iter().map(String::as_str).collect::<Vec<_>>())
        })
        .collect();
    found.iter().find(|found| matches!(found, Installs::Unchecked(_))).or(found.first()).copied()
}

fn base(program: &str) -> &str {
    program.rsplit('/').next().unwrap_or(program)
}

fn one(words: &[&str]) -> Option<Installs> {
    let start = words.iter().position(|word| !BEFORE.contains(&base(word)) && !is_assignment(word))?;
    let (program, rest) = (base(words[start]), &words[start + 1..]);
    let python = program.starts_with("python") || program.starts_with("pypy");
    if python {
        let module = rest.iter().position(|word| *word == "-m")?;
        return match rest.get(module + 1) {
            Some(&"pip") => pip(&rest[module + 2..]),
            Some(&"pipx") => Some(Installs::Unchecked("pipx")),
            _ => None,
        };
    }
    let verbs = verbs(rest);
    let verb = verbs.first().copied();
    match program {
        "uv" => match (verb, verbs.get(1).copied()) {
            (Some("add" | "sync"), _) | (Some("pip"), Some("install" | "sync")) => Some(covered("uv", rest)),
            (Some("tool"), Some("install" | "run" | "upgrade")) => Some(Installs::Unchecked("uv tool")),
            (Some("run"), _) if rest.iter().any(|word| word.starts_with("--with")) => Some(Installs::Unchecked("uv run --with")),
            _ => None,
        },
        "npm" => match verb {
            Some("install" | "i" | "in" | "add" | "ci" | "clean-install" | "install-test" | "it") => Some(covered("npm", rest)),
            Some("update" | "up" | "upgrade" | "exec" | "x" | "init" | "create" | "install-ci-test" | "cit") => Some(Installs::Unchecked("npm")),
            _ => None,
        },
        "pnpm" => matches!(verb, Some("install" | "i" | "add" | "update" | "up" | "dlx" | "create")).then_some(Installs::Unchecked("pnpm")),
        "bun" => matches!(verb, Some("install" | "i" | "add" | "update" | "x" | "create")).then_some(Installs::Unchecked("bun")),
        "yarn" => matches!(verb, None | Some("install" | "add" | "up" | "upgrade" | "dlx" | "create")).then_some(Installs::Unchecked("yarn")),
        "npx" => Some(Installs::Unchecked("npx")),
        "bunx" => Some(Installs::Unchecked("bunx")),
        "uvx" => Some(Installs::Unchecked("uvx")),
        "pipx" => Some(Installs::Unchecked("pipx")),
        "poetry" => matches!(verb, Some("add" | "install" | "update")).then_some(Installs::Unchecked("poetry")),
        "conda" | "mamba" => matches!(verb, Some("install" | "create" | "update")).then_some(Installs::Unchecked("conda")),
        _ if program.starts_with("pip") => pip(rest),
        _ => None,
    }
}

fn pip(rest: &[&str]) -> Option<Installs> {
    matches!(verbs(rest).first(), Some(&("install" | "download" | "wheel"))).then(|| covered("pip", rest))
}

fn is_assignment(word: &str) -> bool {
    word.split_once('=').is_some_and(|(name, _)| {
        !name.is_empty() && name.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
    })
}

/// The words that are no options and no values of one.
fn verbs<'a>(rest: &[&'a str]) -> Vec<&'a str> {
    let mut found = Vec::new();
    let mut words = rest.iter();
    while let Some(word) = words.next() {
        if VALUED.contains(word) {
            words.next();
        } else if !word.starts_with('-') {
            found.push(*word);
        }
    }
    found
}

fn covered(manager: &'static str, rest: &[&str]) -> Installs {
    let elsewhere = rest.iter().any(|word| {
        ELSEWHERE.contains(&word.split('=').next().unwrap_or(word))
            || word.contains("://")
            || word.starts_with("git+")
            || word.starts_with(['.', '/'])
    });
    if elsewhere { Installs::Unchecked(manager) } else { Installs::Covered(manager) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_usual_ways_to_write_an_install_are_seen() {
        for (text, manager) in [
            ("pip install requests", "pip"),
            ("cd app && python3 -m pip install -q requests", "pip"),
            (".venv/bin/pip3.12 --quiet install requests", "pip"),
            ("A=1 sudo pip install x", "pip"),
            ("uv add x", "uv"),
            ("uv --directory app pip install x", "uv"),
            ("npm --prefix app i left", "npm"),
            ("npm ci", "npm"),
        ] {
            assert_eq!(in_shell(text), Some(Installs::Covered(manager)), "{text}");
        }
        for text in [
            "pip install -e .", "pip install git+https://a.invalid/x", "npm i --registry=https://a.invalid x", "npx cowsay", "yarn",
            "pnpm add x", "uvx ruff", "uv run --with x y.py", "npm ci; npx x", "python -m pipx run x",
        ] {
            assert!(matches!(in_shell(text), Some(Installs::Unchecked(_))), "{text}");
        }
        for text in ["npm test", "npm run install-check", "uv run pytest", "pip list", "echo pip install", "python -m pytest", "yarn test", "uv lock"] {
            assert_eq!(in_shell(text), None, "{text}");
        }
        let argv = |words: &[&str]| in_argv(&words.iter().map(|word| (*word).to_owned()).collect::<Vec<_>>());
        assert_eq!(argv(&["bash", "-lc", "npm install left"]), Some(Installs::Covered("npm")));
        assert_eq!(argv(&["python3", "-m", "pip", "install", "x"]), Some(Installs::Covered("pip")));
        assert_eq!(argv(&["git", "commit", "-m", "pip install"]), None);
    }
}
