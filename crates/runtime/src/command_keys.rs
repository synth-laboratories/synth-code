//! Which of the person's keys a command may ask to use (SUB-1526).
//!
//! The card names each use as `service.action`, for GitHub with one repository:
//! `github.read:owner/repo`. The command gets a stand-in key; `key_broker.py`, outside its sandbox,
//! puts in the real one. Both sides read `schema/key_services.json`, so an unknown name is refused
//! before a card shows it. No standing approval and no session mode answers such a card.
use engine_core::limits::COMMAND_KEY_USES_MAX;
use serde::Deserialize;

#[derive(Deserialize)]
struct Document {
    services: Vec<Service>,
}

#[derive(Deserialize)]
struct Service {
    id: String,
    actions: Vec<Action>,
}

#[derive(Deserialize)]
struct Action {
    id: String,
    scope: Scope,
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Scope {
    None,
    Repo,
}

fn known() -> Result<Vec<(String, Scope)>, String> {
    let document: Document =
        serde_json::from_str(include_str!("../schema/key_services.json")).map_err(|error| format!("key_services: {error}"))?;
    let of = |service: Service| service.actions.into_iter().map(move |action| (format!("{}.{}", service.id, action.id), action.scope));
    Ok(document.services.into_iter().flat_map(of).collect())
}

fn is_repo(place: &str) -> bool {
    let part = |text: &str| {
        !matches!(text, "" | "." | "..")
            && text.len() <= 100
            && text.bytes().all(|byte| byte.is_ascii_alphanumeric() || b"_.-".contains(&byte))
    };
    place.split_once('/').is_some_and(|(owner, repo)| part(owner) && part(repo))
}

/// Refuses a use that does not exist, one without its repository, and one that is named twice.
pub(crate) fn checked(keys: Vec<String>) -> Result<Vec<String>, String> {
    if keys.is_empty() {
        return Ok(keys);
    }
    if keys.len() > COMMAND_KEY_USES_MAX {
        return Err("keys_count".to_owned());
    }
    let known = known()?;
    for (at, key) in keys.iter().enumerate() {
        let (name, place) = key.split_once(':').map_or((key.as_str(), None), |(name, place)| (name, Some(place)));
        let Some((_, scope)) = known.iter().find(|(id, _)| id == name) else {
            let names: Vec<&str> = known.iter().map(|(id, _)| id.as_str()).collect();
            return Err(format!("keys takes {}. Not {key}", names.join(", ")));
        };
        match (scope, place) {
            (Scope::None, None) => {}
            (Scope::Repo, Some(place)) if is_repo(place) => {}
            (Scope::Repo, _) => return Err(format!("{name} takes one repository: {name}:owner/repo. Not {key}")),
            (Scope::None, Some(_)) => return Err(format!("{name} takes no place. Not {key}")),
        }
        if keys[..at].contains(key) {
            return Err(format!("duplicate key use: {key}"));
        }
    }
    Ok(keys)
}

#[cfg(test)]
mod tests {
    use super::checked;

    #[test]
    fn a_card_names_only_known_uses_with_their_one_repository() {
        let one = |key: &str| checked(vec![key.to_owned()]);
        for key in ["openai.ask", "github.read:synth/code-1.x"] {
            assert!(one(key).is_ok(), "{key}");
        }
        for key in ["openai", "openai.delete", "openai.ask:a/b", "github.read", "github.read:a", "github.read:a/b/c", "github.read:a/..",
            "github.read:a/*", "aws.ask", ""] {
            assert!(one(key).is_err(), "{key}");
        }
        assert!(checked(vec!["openai.ask".to_owned(), "openai.ask".to_owned()]).is_err());
    }
}
