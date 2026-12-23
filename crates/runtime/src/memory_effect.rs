//! Delivery arm for an approved `files::Action::MemoryAdopt` effect (MEMORY_V01_API.md).
//!
//! The approval gate is the same `propose` → owner `approve` → `execute` path a file edit uses,
//! but delivery touches no file: it settles inside the journal transaction after checking the
//! body is a memory intent. The pack (Tanha) then verifies the delivered effect with `preview`
//! and writes `memory/tanha/` through the memory API, never the user's workspace.

use anyhow::Result;
use serde::Deserialize;
use serde_json::value::RawValue;

#[derive(Deserialize)]
struct MemoryIntent {
    action: String,
    id: String,
}

/// `Ok(Ok(output))` settles the effect succeeded; `Ok(Err(text))` settles it refused, typed.
pub(crate) fn deliver(body: &str) -> Result<Result<Box<RawValue>, String>> {
    let Ok(intent) = serde_json::from_str::<MemoryIntent>(body) else {
        return Ok(Err(r#"{"code":"memory_intent_invalid"}"#.to_owned()));
    };
    if !matches!(intent.action.as_str(), "adopt" | "supersede" | "withdraw") || intent.id.is_empty() {
        return Ok(Err(r#"{"code":"memory_intent_action"}"#.to_owned()));
    }
    let output = serde_json::json!({"approved": "memory", "action": intent.action, "id": intent.id});
    Ok(Ok(serde_json::value::to_raw_value(&output)?))
}

#[cfg(test)]
mod tests {
    use super::deliver;

    #[test]
    fn delivers_memory_intents_and_refuses_others_typed() -> anyhow::Result<()> {
        let Ok(ok) = deliver(r#"{"action":"adopt","id":"cost-first","version":1}"#)? else {
            anyhow::bail!("valid memory intent refused");
        };
        let ok: serde_json::Value = serde_json::from_str(ok.get())?;
        assert_eq!(ok, serde_json::json!({"approved": "memory", "action": "adopt", "id": "cost-first"}));
        let Ok(withdrawn) = deliver(r#"{"action":"withdraw","id":"cost-first"}"#)? else {
            anyhow::bail!("valid withdrawal refused");
        };
        let value: serde_json::Value = serde_json::from_str(withdrawn.get())?;
        assert_eq!(value["action"], "withdraw");
        let Err(invalid) = deliver("[]")? else {
            anyhow::bail!("invalid memory intent accepted");
        };
        assert_eq!(invalid, r#"{"code":"memory_intent_invalid"}"#);
        let Err(bad_action) = deliver(r#"{"action":"rm","id":"x"}"#)? else {
            anyhow::bail!("unknown memory action accepted");
        };
        assert_eq!(bad_action, r#"{"code":"memory_intent_action"}"#);
        Ok(())
    }
}
