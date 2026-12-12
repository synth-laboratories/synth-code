//! Files that hold credentials, which `read_file` and `count_bytes` never open.
//!
//! Since the owner's 2026-12-10 ruling (Codex's default, SYN-6688) reads need no approval,
//! inside or outside the workspace, so this list is what keeps secrets out of model context.
//! It is checked on the path Core names and on the file that path resolves to. Credentials
//! still reach scripts by name: `credential_list` and `script_launch`.

use crate::effect_refusal::EffectRefusal;
use std::path::{Component, Path};

/// What kind of credential a refused file holds; named in the refusal so Core can explain it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CredentialFile {
    /// `.env` and `.env.*`: credentials cross by name through `credential_list`.
    DotEnv,
    /// An SSH private key, or anything in `.ssh` but public keys and host lists.
    SshKey,
    /// A private key or keystore file (`.pem`, `.key`, `.p12`, ...).
    KeyFile,
    /// A tool's saved sign-in: cloud CLIs, git, package registries, Docker, Kubernetes, GnuPG,
    /// Codex, Claude Code and Synth's own stores.
    SavedSignIn,
}

/// File names that hold credentials wherever they are.
const NAMES: [(&str, CredentialFile); 14] = [
    ("id_rsa", CredentialFile::SshKey),
    ("id_dsa", CredentialFile::SshKey),
    ("id_ecdsa", CredentialFile::SshKey),
    ("id_ecdsa_sk", CredentialFile::SshKey),
    ("id_ed25519", CredentialFile::SshKey),
    ("id_ed25519_sk", CredentialFile::SshKey),
    (".netrc", CredentialFile::SavedSignIn),
    ("_netrc", CredentialFile::SavedSignIn),
    (".git-credentials", CredentialFile::SavedSignIn),
    (".pgpass", CredentialFile::SavedSignIn),
    (".pypirc", CredentialFile::SavedSignIn),
    (".npmrc", CredentialFile::SavedSignIn),
    (".dockercfg", CredentialFile::SavedSignIn),
    ("application_default_credentials.json", CredentialFile::SavedSignIn),
];

/// File extensions of private keys and keystores.
const KEY_EXTENSIONS: [&str; 7] = ["pem", "key", "p12", "pfx", "ppk", "jks", "keystore"];

/// Directories whose every file holds credentials, as consecutive path components.
const DIRECTORIES: [&[&str]; 8] = [
    &[".aws"],
    &[".azure"],
    &[".gnupg"],
    &[".config", "gcloud"],
    &[".config", "gh"],
    &[".config", "synth"],
    &[".synth-code", "mcp", "credentials"],
    &[".codex"],
];

/// Files of a credential directory that hold no credential, by directory.
const DIRECTORY_EXCEPTIONS: [(&str, &[&str]); 2] = [
    (".aws", &["config"]),
    (".codex", &["config.toml", "AGENTS.md", "instructions.md"]),
];

/// Files in `.ssh` that are not secret.
const SSH_PUBLIC: [&str; 4] = ["known_hosts", "known_hosts.old", "config", "authorized_keys"];

/// Single files under a named directory: (directory components, file name).
const DIRECTORY_FILES: [(&[&str], &str); 3] = [
    (&[".docker"], "config.json"),
    (&[".kube"], "config"),
    (&[".claude"], ".credentials.json"),
];

/// The kind of credential PATH holds, or `None` for an ordinary file.
pub(crate) fn credential_file(path: &str) -> Option<CredentialFile> {
    let path = Path::new(path);
    let name = path.file_name()?.to_str()?;
    let parents: Vec<&str> = path
        .parent()
        .map(|parent| {
            parent
                .components()
                .filter_map(|component| match component {
                    Component::Normal(part) => part.to_str(),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_default();
    if name == ".env" || name.starts_with(".env.") {
        return Some(CredentialFile::DotEnv);
    }
    if let Some((_, kind)) = NAMES.iter().find(|(known, _)| *known == name) {
        return Some(*kind);
    }
    if parents.last() == Some(&".ssh") && !name.ends_with(".pub") && !SSH_PUBLIC.contains(&name) {
        return Some(CredentialFile::SshKey);
    }
    let extension = Path::new(name).extension().and_then(|ext| ext.to_str());
    if extension.is_some_and(|ext| KEY_EXTENSIONS.iter().any(|key| key.eq_ignore_ascii_case(ext))) {
        return Some(CredentialFile::KeyFile);
    }
    let under = |directory: &[&str]| parents.windows(directory.len()).any(|window| window == directory);
    let excepted = |directory: &[&str]| {
        DIRECTORY_EXCEPTIONS.iter().any(|(top, names)| {
            directory.last() == Some(top) && parents.last() == Some(top) && names.contains(&name)
        })
    };
    if DIRECTORIES.iter().any(|directory| under(directory) && !excepted(directory)) {
        return Some(CredentialFile::SavedSignIn);
    }
    let in_directory = |directory: &[&str]| parents.ends_with(directory);
    DIRECTORY_FILES
        .iter()
        .any(|(directory, file)| *file == name && in_directory(directory))
        .then_some(CredentialFile::SavedSignIn)
}

/// The typed refusal for reading PATH when it holds credentials.
pub(crate) fn refusal(path: &str) -> Option<EffectRefusal> {
    let kind = credential_file(path)?;
    let name = Path::new(path).file_name()?.to_str()?;
    let cause = match kind {
        CredentialFile::DotEnv => {
            format!("{name} holds credentials: call credential_list for names and pass them to script_launch")
        }
        CredentialFile::SshKey => format!("{name} is an SSH private key; Synth Code never reads credential files"),
        CredentialFile::KeyFile => format!("{name} is a private key or keystore; Synth Code never reads credential files"),
        CredentialFile::SavedSignIn => {
            format!("{name} holds a saved sign-in; Synth Code never reads credential files")
        }
    };
    Some(EffectRefusal {
        code: "credential_file_refused".to_owned(),
        stage: "read".to_owned(),
        cause: crate::effect_refusal::bounded_cause(&cause),
    })
}

#[cfg(test)]
mod tests {
    use super::{CredentialFile, credential_file};

    #[test]
    fn credential_files_are_named_wherever_they_are() {
        for (path, kind) in [
            (".env", CredentialFile::DotEnv),
            ("app/.env.production", CredentialFile::DotEnv),
            ("/data/u/.ssh/id_ed25519", CredentialFile::SshKey),
            ("/data/u/.ssh/deploy_key", CredentialFile::SshKey),
            ("/srv/keys/id_rsa", CredentialFile::SshKey),
            ("/data/u/.synth/exe_dev/id_ed25519", CredentialFile::SshKey),
            ("certs/server.KEY", CredentialFile::KeyFile),
            ("/etc/ssl/private/site.pem", CredentialFile::KeyFile),
            ("/data/u/.aws/credentials", CredentialFile::SavedSignIn),
            ("/data/u/.aws/sso/cache/abc.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/gcloud/credentials.db", CredentialFile::SavedSignIn),
            ("/data/u/.config/gh/hosts.yml", CredentialFile::SavedSignIn),
            ("/data/u/.config/synth/credentials.json", CredentialFile::SavedSignIn),
            ("/data/u/.synth-code/mcp/credentials/linear.json", CredentialFile::SavedSignIn),
            ("/data/u/.codex/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.claude/.credentials.json", CredentialFile::SavedSignIn),
            ("/data/u/.docker/config.json", CredentialFile::SavedSignIn),
            ("/data/u/.kube/config", CredentialFile::SavedSignIn),
            ("/data/u/.netrc", CredentialFile::SavedSignIn),
            ("/data/u/.git-credentials", CredentialFile::SavedSignIn),
            ("/data/u/.gnupg/private-keys-v1.d/x.key", CredentialFile::KeyFile),
            ("/data/u/.gnupg/pubring.kbx", CredentialFile::SavedSignIn),
        ] {
            assert_eq!(credential_file(path), Some(kind), "{path}");
        }
    }

    #[test]
    fn ordinary_files_next_to_credentials_are_not_refused() {
        for path in [
            "notes.md",
            "src/environment.rs",
            ".envrc.md",
            "/data/u/.ssh/id_ed25519.pub",
            "/data/u/.ssh/known_hosts",
            "/data/u/.ssh/config",
            "/data/u/.aws/config",
            "/data/u/.codex/config.toml",
            "/data/u/.config/synth-code/config.toml",
            "/data/u/.docker/daemon.json",
            "/data/u/.kube/cache/discovery.json",
            "artifacts/craftax/development/6737/decisions.json",
            "/data/u/work/id_rsa_notes.md",
        ] {
            assert_eq!(credential_file(path), None, "{path}");
        }
    }
}
