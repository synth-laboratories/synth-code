//! Files that hold credentials, which `read_file` and `count_bytes` do not open by themselves; the
//! owner can allow Core one read of one file (`credential_read`).
//!
//! Since the owner's 2026-12-10 ruling (Codex's default, SYN-6688) reads need no approval,
//! inside or outside the workspace, so this list is what keeps secrets out of model context.
//! It is checked on the path Core names and on the file that path resolves to. Credentials
//! still reach scripts by name: `credential_list` and `script_launch`.
//!
//! `python/synth_code/credential_files.py` holds the same values for confined commands, and
//! `tests/test_credential_files.py` compares the two. Every value is lower case, because the
//! default macOS volume ignores letter case.
//!
//! A credential directory can have another name: the user sets `CODEX_HOME` or `XDG_CONFIG_HOME`,
//! or `~/.aws` is a link into a dotfiles folder. [`Homes`] finds those places, and a hard link to
//! a file directly in one of them.

use crate::effect_refusal::EffectRefusal;
use std::ffi::OsString;
use std::fs::Metadata;
use std::os::unix::fs::{DirEntryExt, MetadataExt};
use std::path::{Component, Path, PathBuf, absolute};

/// What kind of credential a refused file holds; named in the refusal so Core can explain it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CredentialFile {
    /// `.env`, `.env.*` and `.envrc`: credentials cross by name through `credential_list`.
    DotEnv,
    /// An SSH private key, or anything in `.ssh` but public keys and host lists.
    SshKey,
    /// A private key or keystore file (`.pem`, `.key`, `.p12`, ...).
    KeyFile,
    /// A tool's saved sign-in: cloud CLIs, git, package registries, Docker, Kubernetes, GnuPG,
    /// Codex, Claude Code and Synth's own stores, and a browser's profile.
    SavedSignIn,
    /// What was typed into a shell or a client, with every key that was typed there.
    History,
}

/// File names that hold credentials wherever they are.
const NAMES: [(&str, CredentialFile); 38] = [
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
    ("synth-credentials.json", CredentialFile::SavedSignIn),
    (".envrc", CredentialFile::DotEnv),
    (".modal.toml", CredentialFile::SavedSignIn),
    (".vault-token", CredentialFile::SavedSignIn),
    (".terraformrc", CredentialFile::SavedSignIn),
    ("credentials.tfrc.json", CredentialFile::SavedSignIn),
    (".rclone.conf", CredentialFile::SavedSignIn),
    (".databrickscfg", CredentialFile::SavedSignIn),
    (".s3cfg", CredentialFile::SavedSignIn),
    (".s5cfg", CredentialFile::SavedSignIn),
    (".boto", CredentialFile::SavedSignIn),
    (".passwd-s3fs", CredentialFile::SavedSignIn),
    (".my.cnf", CredentialFile::SavedSignIn),
    (".mylogin.cnf", CredentialFile::SavedSignIn),
    ("kaggle.json", CredentialFile::SavedSignIn),
    (".zsh_history", CredentialFile::History),
    (".bash_history", CredentialFile::History),
    (".sh_history", CredentialFile::History),
    ("fish_history", CredentialFile::History),
    (".python_history", CredentialFile::History),
    (".node_repl_history", CredentialFile::History),
    (".psql_history", CredentialFile::History),
    (".mysql_history", CredentialFile::History),
    (".sqlite_history", CredentialFile::History),
];

/// File extensions of private keys and keystores.
const KEY_EXTENSIONS: [&str; 7] = ["pem", "key", "p12", "pfx", "ppk", "jks", "keystore"];

/// Certificate bundles that TLS clients must read.
const PUBLIC_CERTIFICATES: [&str; 4] = ["cacert.pem", "ca-bundle.pem", "ca-certificates.pem", "roots.pem"];

/// The system's own certificate files: (directory components, file name).
const SYSTEM_CERTIFICATES: [(&[&str], &str); 3] = [
    (&["etc", "ssl"], "cert.pem"),
    (&["etc", "openssl@3"], "cert.pem"),
    (&["etc", "ca-certificates"], "cert.pem"),
];

/// Directories whose every file holds credentials, as consecutive path components.
const DIRECTORIES: [&[&str]; 31] = [
    &[".aws"],
    &[".azure"],
    &[".gnupg"],
    &[".docker"],
    &[".kube"],
    &[".config", "gcloud"],
    &[".config", "gh"],
    &[".config", "synth"],
    &[".config", "synth-code", "chatgpt"],
    &[".config", "synth-code", "profiles"],
    &[".synth-code", "mcp", "credentials"],
    &[".synth-code", "provider-secrets"],
    // A worker has its key in its environment, so its sessions and logs can hold it.
    &[".synth-code", "swarms"],
    &[".codex"],
    &["library", "keychains"],
    &[".config", "rclone"],
    &[".config", "github-copilot"],
    &[".kaggle"],
    &[".runpod"],
    &[".lambda_cloud"],
    &[".zsh_sessions"],
    &[".mozilla"],
    &[".config", "google-chrome"],
    &[".config", "chromium"],
    &["library", "cookies"],
    &["library", "safari"],
    &["library", "application support", "google", "chrome"],
    &["library", "application support", "firefox"],
    &["library", "application support", "microsoft edge"],
    &["library", "application support", "bravesoftware"],
    &["library", "application support", "arc"],
];

/// Files of a credential directory that hold no credential, by directory.
const DIRECTORY_EXCEPTIONS: [(&str, &[&str]); 3] = [
    (".aws", &["config"]),
    (".codex", &["config.toml", "agents.md", "instructions.md"]),
    (".docker", &["daemon.json"]),
];

/// Subdirectories of a credential directory that hold no credential, by directory.
const SUBDIRECTORY_EXCEPTIONS: [(&str, &str); 1] = [(".kube", "cache")];

/// Every file here but [`SSH_PUBLIC`] and public keys is an SSH private key.
const SSH: &[&str] = &[".ssh"];

/// Files in `.ssh` that are not secret.
const SSH_PUBLIC: [&str; 4] = ["known_hosts", "known_hosts.old", "config", "authorized_keys"];

/// Single files under a named directory: (directory components, file name).
const DIRECTORY_FILES: [(&[&str], &str); 21] = [
    (&[".claude"], ".credentials.json"),
    (&[".synth-ai"], "auth.json"),
    (&[".cache", "huggingface"], "token"),
    (&[".cache", "huggingface"], "stored_tokens"),
    (&[".huggingface"], "token"),
    (&[".cargo"], "credentials"),
    (&[".cargo"], "credentials.toml"),
    (&[".gemini"], "oauth_creds.json"),
    (&[".gemini"], "mcp-oauth-tokens.json"),
    (&[".local", "share", "opencode"], "auth.json"),
    (&[".local", "share", "opencode"], "mcp-auth.json"),
    (&[".pi", "agent"], "auth.json"),
    (&[".config", "pypoetry"], "auth.toml"),
    (&["library", "application support", "pypoetry"], "auth.toml"),
    (&[".databricks"], "token-cache.json"),
    (&[".mc"], "config.json"),
    (&[".config", "containers"], "auth.json"),
    (&[".streamlit"], "secrets.toml"),
    (&[".terraform.d"], "credentials.tfrc.json"),
    (&[".local", "share", "fish"], "fish_history"),
    (&[".config", "git"], "credentials"),
];

/// Variables that move a directory: the usual directory each one replaces.
const MOVED_DIRECTORIES: [(&str, &[&str]); 14] = [
    ("CODEX_HOME", &[".codex"]),
    ("XDG_CONFIG_HOME", &[".config"]),
    ("CLAUDE_CONFIG_DIR", &[".claude"]),
    ("DOCKER_CONFIG", &[".docker"]),
    ("GNUPGHOME", &[".gnupg"]),
    ("GH_CONFIG_DIR", &[".config", "gh"]),
    ("CLOUDSDK_CONFIG", &[".config", "gcloud"]),
    ("AZURE_CONFIG_DIR", &[".azure"]),
    ("HF_HOME", &[".cache", "huggingface"]),
    ("CARGO_HOME", &[".cargo"]),
    ("KAGGLE_CONFIG_DIR", &[".kaggle"]),
    ("SYNTH_CODE_HOME", &[".synth-code"]),
    ("XDG_DATA_HOME", &[".local", "share"]),
    ("XDG_CACHE_HOME", &[".cache"]),
];

/// Variables that name credential files; `KUBECONFIG` may name several.
const MOVED_FILES: [&str; 13] = [
    "AWS_SHARED_CREDENTIALS_FILE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "KUBECONFIG",
    "NETRC",
    "NPM_CONFIG_USERCONFIG",
    "PGPASSFILE",
    "SYNTH_AUTH_FILE",
    "DATABRICKS_CONFIG_FILE",
    "HF_TOKEN_PATH",
    "RCLONE_CONFIG",
    "REGISTRY_AUTH_FILE",
    "SYNTH_CODE_INFERENCE_GRANT_FILE",
    "SYNTH_CODE_SHOAL_PARENT_KEY_FILE",
];

/// Where the credential places really are. A path is compared after its links are followed.
#[derive(Debug, Default)]
struct Homes {
    /// The real directory, and the usual credential directory whose rules it follows.
    directories: Vec<(PathBuf, &'static [&'static str])>,
    files: Vec<PathBuf>,
}

/// PATH without links; a path that does not exist keeps its own words.
fn real(path: &Path) -> PathBuf {
    let whole = absolute(path).unwrap_or_else(|_| path.to_owned());
    std::fs::canonicalize(&whole).unwrap_or(whole)
}

fn lowered(path: &Path) -> PathBuf {
    PathBuf::from(path.to_string_lossy().to_lowercase())
}

/// The home folder and the variables that a place is found with.
struct Places<'a, V> {
    home: Option<&'a Path>,
    variable: V,
}

impl<V: Fn(&str) -> Option<OsString>> Places<'_, V> {
    fn value(&self, name: &str) -> Option<OsString> {
        (self.variable)(name).filter(|value| !value.is_empty())
    }

    fn expanded(&self, path: PathBuf) -> PathBuf {
        match (path.strip_prefix("~"), self.home) {
            (Ok(rest), Some(home)) => home.join(rest),
            _ => path,
        }
    }

    fn named(&self, variable: &str) -> Option<PathBuf> {
        self.value(variable).map(|place| self.expanded(PathBuf::from(place)))
    }

    /// The home folder, then each folder that a variable names with the usual one it replaces.
    fn roots(&self) -> Vec<(PathBuf, &'static [&'static str])> {
        let moved = MOVED_DIRECTORIES.into_iter().filter_map(|(name, usual)| Some((self.named(name)?, usual)));
        self.home.map(|home| (home.to_owned(), &[] as &[&str])).into_iter().chain(moved).collect()
    }

    /// The folders with the person's settings and the plugin approvals.
    fn settings(&self) -> Vec<PathBuf> {
        let folder = |(base, usual): (PathBuf, &[&str])| match usual {
            [] => Some(base.join(".synth-code")),
            [".synth-code"] => Some(base),
            _ => None,
        };
        self.roots().into_iter().filter_map(folder).collect()
    }

    /// Synth Code's own folders: its settings, and every runtime's state.
    fn own(&self) -> Vec<PathBuf> {
        let settings = self.settings().into_iter();
        let states = self.named("XDG_STATE_HOME").or_else(|| Some(self.home?.join(".local/state")));
        settings.chain(states.map(|states| states.join("synth-code"))).chain(self.named("SYNTH_CODE_STATE_DIR")).collect()
    }
}

/// Synth Code's own folders, the usual ones and where variables moved them. A confined command is
/// kept out of the same ones: `_private_state` in `python/synth_code/script_sandbox.py`.
pub(crate) fn own_folders() -> Vec<PathBuf> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    Places { home: home.as_deref(), variable: |name: &str| std::env::var_os(name) }.own()
}

/// The person's settings folders, the usual one and where a variable moved it.
#[cfg_attr(test, expect(dead_code, reason = "tests name their own home"))]
pub(crate) fn settings_folders() -> Vec<PathBuf> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    Places { home: home.as_deref(), variable: |name: &str| std::env::var_os(name) }.settings()
}

/// Every folder and file that holds credentials on this computer, wherever a variable moved it.
pub(crate) fn places() -> Vec<PathBuf> {
    let home = std::env::var_os("HOME").map(PathBuf::from);
    let homes = Homes::find(home.as_deref(), |name| std::env::var_os(name));
    homes.directories.into_iter().map(|(place, _)| place).chain(homes.files).collect()
}

/// Whether FOLDER lies in a credential folder by its name, or a folder with such a name is in it:
/// `.aws` in a copied home folder is no place of [`places`].
pub(crate) fn holds_or_lies_in_place(folder: &Path) -> bool {
    let named_so = folder.join("x").to_str().is_none_or(|file| credential_file(file).is_some());
    named_so || DIRECTORIES.into_iter().chain([SSH]).any(|directory| {
        (0..directory.len()).any(|split| {
            let (above, below) = directory.split_at(split);
            lowered(folder).ends_with(above.iter().collect::<PathBuf>())
                && folder.join(below.iter().collect::<PathBuf>()).is_dir()
        })
    })
}

/// Whether two names lead to one file or folder. The names of a missing one are compared as words.
pub(crate) fn same_place(one: &Path, other: &Path) -> bool {
    match (std::fs::metadata(one), std::fs::metadata(other)) {
        (Ok(one), Ok(other)) => (one.dev(), one.ino()) == (other.dev(), other.ino()),
        _ => lowered(one) == lowered(other),
    }
}

/// The facts of a file that has a second name somewhere (a hard link).
pub(crate) fn linked_file(path: &Path) -> Option<Metadata> {
    std::fs::metadata(path).ok().filter(|facts| facts.is_file() && facts.nlink() > 1)
}

impl Homes {
    fn find(home: Option<&Path>, variable: impl Fn(&str) -> Option<OsString>) -> Self {
        let places = Places { home, variable };
        let mut homes = Self::default();
        for (base, usual) in &places.roots() {
            for directory in DIRECTORIES.into_iter().chain([SSH]) {
                if let Some(rest) = directory.strip_prefix(*usual) {
                    homes.directories.push((real(&base.join(rest.iter().collect::<PathBuf>())), directory));
                }
            }
            for (directory, name) in DIRECTORY_FILES {
                if let Some(rest) = directory.strip_prefix(*usual) {
                    homes.files.push(real(&base.join(rest.iter().collect::<PathBuf>()).join(name)));
                }
            }
        }
        if let Some(home) = home {
            homes.files.extend(NAMES.iter().map(|(name, _)| *name).chain([".env"]).map(|name| real(&home.join(name))));
        }
        for name in MOVED_FILES {
            for paths in [places.value(name), places.value(&name.to_lowercase())].into_iter().flatten() {
                homes.files.extend(std::env::split_paths(&paths).map(|path| real(&places.expanded(path))));
            }
        }
        homes
    }

    fn kind(&self, path: &str) -> Option<CredentialFile> {
        let found = real(Path::new(path));
        let path = lowered(&found);
        self.directories
            .iter()
            .find_map(|(place, directory)| {
                let usual: PathBuf = directory.iter().collect();
                named(usual.join(path.strip_prefix(lowered(place)).ok()?).to_str()?)
            })
            .or_else(|| self.files.iter().any(|file| lowered(file) == path).then_some(CredentialFile::SavedSignIn))
            .or_else(|| self.linked(&found))
    }

    /// The kind of the credential file that PATH is a second name of. Only a file with two names is
    /// looked for, among the files directly in each place.
    fn linked(&self, path: &Path) -> Option<CredentialFile> {
        let facts = linked_file(path)?;
        if self.files.iter().any(|file| same_place(file, path)) {
            return Some(CredentialFile::SavedSignIn);
        }
        self.directories.iter().find_map(|(place, directory)| {
            let usual: PathBuf = directory.iter().collect();
            std::fs::read_dir(place)
                .ok()?
                .flatten()
                .filter(|entry| entry.ino() == facts.ino() && same_place(&entry.path(), path))
                .find_map(|entry| named(usual.join(entry.file_name()).to_str()?))
        })
    }
}

/// The kind of credential PATH holds, or `None` for an ordinary file.
pub(crate) fn credential_file(path: &str) -> Option<CredentialFile> {
    named(path).or_else(|| {
        let home = std::env::var_os("HOME").map(PathBuf::from);
        Homes::find(home.as_deref(), |name| std::env::var_os(name)).kind(path)
    })
}

/// What the names in PATH say, wherever it is.
fn named(path: &str) -> Option<CredentialFile> {
    let lowered = path.to_lowercase();
    let path = Path::new(&lowered);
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
    let public_ssh = name.ends_with(".pub") || (parents.last() == Some(&".ssh") && SSH_PUBLIC.contains(&name));
    if parents.contains(&".ssh") && !public_ssh {
        return Some(CredentialFile::SshKey);
    }
    let public_certificate = PUBLIC_CERTIFICATES.contains(&name)
        || SYSTEM_CERTIFICATES.iter().any(|(directory, file)| *file == name && parents.ends_with(directory));
    let extension = Path::new(name).extension().and_then(|ext| ext.to_str());
    if !public_certificate && extension.is_some_and(|ext| KEY_EXTENSIONS.contains(&ext)) {
        return Some(CredentialFile::KeyFile);
    }
    let under = |directory: &[&str]| parents.windows(directory.len()).any(|window| window == directory);
    let excepted = |directory: &[&str]| {
        DIRECTORY_EXCEPTIONS.iter().any(|(top, names)| {
            directory.last() == Some(top) && parents.last() == Some(top) && names.contains(&name)
        }) || SUBDIRECTORY_EXCEPTIONS.iter().any(|(top, child)| {
            directory.last() == Some(top) && parents.windows(2).any(|pair| pair == [*top, *child])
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
        CredentialFile::SshKey => format!("{name} is an SSH private key; agents do not read credential files"),
        CredentialFile::KeyFile => format!("{name} is a private key or keystore; agents do not read credential files"),
        CredentialFile::SavedSignIn => {
            format!("{name} holds a saved sign-in; agents do not read credential files")
        }
        CredentialFile::History => {
            format!("{name} holds typed commands, which can include keys; agents do not read it")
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
    use super::{CredentialFile, Homes, Places, credential_file};
    use std::ffi::OsString;
    use std::path::{Path, PathBuf};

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
            ("/data/u/.synth-code/provider-secrets/test.json", CredentialFile::SavedSignIn),
            ("/data/u/.synth-code/swarms/temper-1/direct/session.db", CredentialFile::SavedSignIn),
            ("/data/u/.codex/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.claude/.credentials.json", CredentialFile::SavedSignIn),
            ("/data/u/.docker/config.json", CredentialFile::SavedSignIn),
            ("/data/u/.kube/config", CredentialFile::SavedSignIn),
            ("/data/u/.netrc", CredentialFile::SavedSignIn),
            ("/data/u/.git-credentials", CredentialFile::SavedSignIn),
            ("/data/u/.gnupg/private-keys-v1.d/x.key", CredentialFile::KeyFile),
            ("/data/u/.gnupg/pubring.kbx", CredentialFile::SavedSignIn),
            ("/data/u/.config/synth-code/chatgpt/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/synth-code/profiles/staging/synth-credentials.json", CredentialFile::SavedSignIn),
            ("/data/u/.synth-ai/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.kube/prod.yaml", CredentialFile::SavedSignIn),
            ("/data/u/Library/Keychains/login.keychain-db", CredentialFile::SavedSignIn),
            ("/data/u/.ssh/work/deploy", CredentialFile::SshKey),
            ("/data/u/.SSH/ID_ED25519", CredentialFile::SshKey),
            ("app/.ENV.local", CredentialFile::DotEnv),
            ("/data/u/.gnupg/cacert.pem", CredentialFile::SavedSignIn),
            ("/data/u/.cache/huggingface/token", CredentialFile::SavedSignIn),
            ("/data/u/.cache/huggingface/stored_tokens", CredentialFile::SavedSignIn),
            ("/data/u/.cargo/credentials.toml", CredentialFile::SavedSignIn),
            ("/data/u/.modal.toml", CredentialFile::SavedSignIn),
            ("/data/u/.gemini/oauth_creds.json", CredentialFile::SavedSignIn),
            ("/data/u/.kaggle/kaggle.json", CredentialFile::SavedSignIn),
            ("/data/u/.zsh_history", CredentialFile::History),
            ("/data/u/.bash_history", CredentialFile::History),
            ("/data/u/.local/share/fish/fish_history", CredentialFile::History),
            ("/data/u/.python_history", CredentialFile::History),
            ("/data/u/.vault-token", CredentialFile::SavedSignIn),
            ("/data/u/.local/share/opencode/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.pi/agent/auth.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/github-copilot/apps.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/pypoetry/auth.toml", CredentialFile::SavedSignIn),
            ("/data/u/.terraform.d/credentials.tfrc.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/rclone/rclone.conf", CredentialFile::SavedSignIn),
            ("/data/u/.runpod/config.toml", CredentialFile::SavedSignIn),
            ("/data/u/.lambda_cloud/lambda_keys", CredentialFile::SavedSignIn),
            ("/data/u/.databrickscfg", CredentialFile::SavedSignIn),
            ("/data/u/.s3cfg", CredentialFile::SavedSignIn),
            ("/data/u/.mc/config.json", CredentialFile::SavedSignIn),
            ("/data/u/.config/containers/auth.json", CredentialFile::SavedSignIn),
            ("app/.streamlit/secrets.toml", CredentialFile::SavedSignIn),
            ("/data/u/.config/git/credentials", CredentialFile::SavedSignIn),
            ("app/.envrc", CredentialFile::DotEnv),
            ("/data/u/Library/Application Support/Google/Chrome/Default/Cookies", CredentialFile::SavedSignIn),
            ("/data/u/.mozilla/firefox/a.default/cookies.sqlite", CredentialFile::SavedSignIn),
            ("/data/u/Library/Safari/History.db", CredentialFile::SavedSignIn),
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
            "/data/u/.codex/AGENTS.md",
            "/opt/python/site-packages/certifi/cacert.pem",
            "/private/etc/ssl/cert.pem",
            "/data/u/.cache/huggingface/hub/models--a/config.json",
            "/data/u/.cargo/config.toml",
            "/data/u/.cargo/registry/src/a/lib.rs",
            "/data/u/.gemini/settings.json",
            "/data/u/.local/share/opencode/log/a.log",
            "/data/u/.pi/agent/settings.json",
            "app/.streamlit/config.toml",
            "/data/u/.config/git/ignore",
            "/data/u/.config/pypoetry/config.toml",
            "src/history.rs",
            "data/history.json",
            "/data/u/Library/Application Support/Code/settings.json",
        ] {
            assert_eq!(credential_file(path), None, "{path}");
        }
    }

    #[test]
    fn synth_codes_own_folders_are_the_usual_ones_and_where_variables_moved_them() {
        let own = |moved: &[(&str, &str)]| {
            let variable = |name: &str| moved.iter().find(|(known, _)| *known == name).map(|(_, place)| OsString::from(place));
            Places { home: Some(Path::new("/h")), variable }.own()
        };
        let places = |places: &[&str]| places.iter().map(PathBuf::from).collect::<Vec<_>>();
        assert_eq!(own(&[("SYNTH_CODE_HOME", "")]), places(&["/h/.synth-code", "/h/.local/state/synth-code"]));
        assert_eq!(
            own(&[("SYNTH_CODE_HOME", "~/p/m"), ("XDG_STATE_HOME", "/s"), ("SYNTH_CODE_STATE_DIR", "/d")]),
            places(&["/h/.synth-code", "/h/p/m", "/s/synth-code", "/d"]),
        );
    }

    #[test]
    fn a_moved_credential_home_follows_the_rules_of_the_usual_one() {
        let homes = Homes::find(Some(Path::new("/data/u")), |name| match name {
            "CODEX_HOME" => Some(OsString::from("/srv/agents/one")),
            "XDG_CONFIG_HOME" => Some(OsString::from("~/settings")),
            "KUBECONFIG" => Some(OsString::from("/srv/k/a.yaml:/srv/k/b.yaml")),
            "SYNTH_CODE_HOME" => Some(OsString::from("/srv/synth")),
            "XDG_DATA_HOME" => Some(OsString::from("/srv/share")),
            "XDG_CACHE_HOME" => Some(OsString::from("/srv/cache")),
            _ => None,
        });
        for path in [
            "/srv/agents/one/auth.json",
            "/srv/agents/One/auth.json",
            "/data/u/settings/gh/hosts.yml",
            "/data/u/settings/synth-code/chatgpt/auth.json",
            "/srv/k/b.yaml",
            "/srv/synth/mcp/credentials/linear.json",
            "/srv/synth/swarms/temper-1/direct/log.txt",
            "/srv/share/opencode/auth.json",
            "/srv/cache/huggingface/token",
        ] {
            assert_eq!(homes.kind(path), Some(CredentialFile::SavedSignIn), "{path}");
        }
        for path in [
            "/srv/agents/one/config.toml",
            "/srv/agents/two/auth.json",
            "/data/u/settings/app.toml",
            "/srv/k/c.yaml",
            "/srv/synth/plugins/notes.md",
            "/srv/cache/huggingface/hub/notes.md",
        ] {
            assert_eq!(homes.kind(path), None, "{path}");
        }
    }

    #[test]
    fn the_target_of_a_linked_credential_home_is_refused() -> std::io::Result<()> {
        let root = std::env::temp_dir().join(format!("credential-homes-{}", std::process::id()));
        let home = root.join("home");
        std::fs::create_dir_all(root.join("dots/cloud"))?;
        std::fs::create_dir_all(&home)?;
        std::fs::write(root.join("dots/cloud/token.json"), "made up")?;
        std::fs::write(root.join("dots/notes.md"), "made up")?;
        std::os::unix::fs::symlink(root.join("dots/cloud"), home.join(".azure"))?;
        let homes = Homes::find(Some(&home), |_| None);
        let kind = |name: &str| root.join(name).to_str().and_then(|path| homes.kind(path));
        let found = (kind("dots/cloud/token.json"), kind("dots/notes.md"));
        std::fs::remove_dir_all(&root)?;
        assert_eq!(found, (Some(CredentialFile::SavedSignIn), None));
        Ok(())
    }

    #[test]
    fn a_second_name_of_a_saved_sign_in_is_refused_in_the_usual_and_in_a_moved_home() -> std::io::Result<()> {
        let root = std::env::temp_dir().join(format!("Credential-names-{}", std::process::id()));
        let (home, work) = (root.join("home"), root.join("work"));
        std::fs::create_dir_all(&work)?;
        for (folder, name) in [(home.join(".synth-code"), "usual"), (root.join("Moved"), "moved")] {
            std::fs::create_dir_all(folder.join("mcp/credentials"))?;
            std::fs::write(folder.join("mcp/credentials/linear.json"), "made up")?;
            std::fs::write(folder.join("notes.md"), "made up")?;
            std::fs::hard_link(folder.join("mcp/credentials/linear.json"), work.join(format!("{name}-hard")))?;
            std::os::unix::fs::symlink(folder.join("mcp/credentials/linear.json"), work.join(format!("{name}-link")))?;
            std::fs::hard_link(folder.join("notes.md"), work.join(format!("{name}-notes")))?;
        }
        let homes = Homes::find(Some(&home), |name| (name == "SYNTH_CODE_HOME").then(|| root.join("Moved").into_os_string()));
        let kind = |name: &str| work.join(name).to_str().and_then(|path| homes.kind(path));
        let refused = ["usual-hard", "usual-link", "moved-hard", "moved-link"].map(kind);
        let ordinary = ["usual-notes", "moved-notes"].map(kind);
        std::fs::remove_dir_all(&root)?;
        assert_eq!(refused, [Some(CredentialFile::SavedSignIn); 4]);
        assert_eq!(ordinary, [None; 2]);
        Ok(())
    }
}
