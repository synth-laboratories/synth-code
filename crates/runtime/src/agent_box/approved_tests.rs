use std::{fs, os::unix::fs::symlink};

use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{super::package::Package, *};

struct Place(PathBuf);

impl Drop for Place {
    fn drop(&mut self) {
        drop(fs::remove_dir_all(&self.0));
    }
}

fn sha(text: &str) -> String {
    format!("{:x}", Sha256::digest(text))
}

impl Place {
    fn new() -> Result<Self> {
        let root = std::env::temp_dir().join(format!("box-approved-{}", std::process::id()));
        drop(fs::remove_dir_all(&root));
        fs::create_dir_all(root.join("own"))?;
        fs::create_dir_all(root.join("project/lab"))?;
        fs::write(root.join("project/Main.lean"), "lemma")?;
        fs::write(root.join("project/lab/names.csv"), "made up")?;
        fs::write(root.join("project/private.md"), "private")?;
        Ok(Self(root.canonicalize()?))
    }

    fn project(&self) -> PathBuf {
        self.0.join("project")
    }

    fn approve(&self, digests: &[&str], files: &Value) -> Result<()> {
        let package = json!({"project": self.project(), "label": "private", "lab": {"provider": "p", "model": "m", "line": "Model m of P", "companies": []},
                             "by": "", "task": "Prove it", "files": files, "left_out": [], "check": ["sh", "check.sh"]});
        let rows: Vec<Value> = digests.iter().map(|digest| json!({"digest": digest, "package": package, "since": "x"})).collect();
        Ok(fs::write(self.0.join("own").join(LIST), json!({"schema": SCHEMA, "packages": rows}).to_string())?)
    }

    fn read(&self, code: &str) -> Result<Approved, BoxRefusal> {
        Approved::read_in(&[self.0.join("own")], code, &self.project())
    }
}

fn file(path: &str, source: &str, text: &str) -> Value {
    json!({"path": path, "source": source, "sha256": sha(text), "bytes": text.len(), "executable": false,
           "stands_in": (path != source).then_some("real names"), "protected": path == "Main.lean"})
}

#[test]
fn exactly_the_approved_files_go_in_and_one_other_byte_refuses_all_of_them() -> Result<()> {
    let place = Place::new()?;
    let files = json!([file("Main.lean", "Main.lean", "lemma"), file("data/names.csv", "lab/names.csv", "made up")]);
    let (digest, near) = ("0123456789abcdef", "0123456789ab0000");
    ensure!(place.read(digest).is_err(), "no list is no yes");
    place.approve(&[digest, near], &files)?;
    ensure!(place.read("0123456789ab").is_err(), "two packages start with this code");
    ensure!(place.read("").is_err() && place.read("fedcba9876543210").is_err());
    ensure!(Approved::read_in(&[place.0.join("own")], digest, &place.0).is_err(), "another project has no yes");
    let approved = place.read(&digest[..13])?;
    ensure!(approved.digest == digest && approved.model == "Model m of P");
    ensure!(approved.lab.stand_ins == ["data/names.csv"] && approved.lab.protected == ["Main.lean"]);
    ensure!(approved.lab.check == Some(vec!["sh".to_owned(), "check.sh".to_owned()]) && approved.lab.digests["Main.lean"] == sha("lemma"));
    ensure!(approved.lab.sources == ["Main.lean", "lab/names.csv"]);
    ensure!(approved.lab.instructions.ends_with("\n\nProtected files: Main.lean\n\nThe task:\nProve it"));

    let mut out = Vec::new();
    let sent = Package::of(&place.project(), Some(&approved.files))?.send(&mut out)?;
    let names: Vec<_> = sent.files.keys().map(super::super::BoxPath::as_str).collect();
    ensure!(names == ["Main.lean", "data/names.csv"], "{names:?}");
    let holds = |part: &[u8]| out.windows(part.len()).any(|window| window == part);
    ensure!(holds(b"made up") && !holds(b"private") && !holds(b"lab/names.csv"));

    let whole = Package::of(&place.project(), Some(&approved.files))?;
    fs::write(place.project().join("Main.lean"), "lemmA")?;
    let refusal = Package::of(&place.project(), Some(&approved.files)).err().context("a changed file went in")?;
    ensure!(refusal.to_string().contains("Main.lean is not the file that you approved"), "{refusal}");
    ensure!(whole.send(&mut Vec::new()).is_err(), "changed between the look and the copy");

    fs::remove_file(place.project().join("Main.lean"))?;
    fs::write(place.0.join("outside"), "lemma")?;
    symlink(place.0.join("outside"), place.project().join("Main.lean"))?;
    ensure!(Package::of(&place.project(), Some(&approved.files)).is_err(), "a link with the same bytes");

    fs::write(place.0.join("own").join(LIST), "{}")?;
    ensure!(place.read(digest).is_err(), "a damaged list approves nothing");
    Ok(())
}
