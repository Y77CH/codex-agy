//! Opt-in external engine catalog. Never changes a GPT provider or its cache.
use codex_protocol::openai_models::InputModality;
use codex_protocol::openai_models::ModelInfo;
use codex_protocol::openai_models::ModelVisibility;
use codex_protocol::openai_models::ReasoningEffort;
use codex_protocol::openai_models::ReasoningEffortPreset;
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Profile {
    id: String,
    display_name: String,
    efforts: Vec<ReasoningEffort>,
    default_effort: ReasoningEffort,
    input_modalities: Vec<InputModality>,
}

pub(crate) fn models() -> Vec<ModelInfo> {
    let Some(path) = std::env::var_os("CODEX_AGY_CATALOG") else {
        return Vec::new();
    };
    let Ok(bytes) = std::fs::read(path) else {
        return Vec::new();
    };
    if bytes.len() > 65_536 {
        return Vec::new();
    }
    parse(&bytes).unwrap_or_default()
}

fn parse(bytes: &[u8]) -> Option<Vec<ModelInfo>> {
    let profiles: Vec<Profile> = serde_json::from_slice(bytes).ok()?;
    let mut models = Vec::new();
    for profile in profiles {
        if !matches!(profile.id.as_str(), "agy-gemini-neon" | "agy-gemini-carbon")
            || profile.efforts.is_empty()
            || !profile.efforts.contains(&profile.default_effort)
            || models.iter().any(|m: &ModelInfo| m.slug == profile.id)
        {
            return None;
        }
        let mut model = crate::model_info::model_info_from_slug(&profile.id);
        model.display_name = profile.display_name;
        model.description = Some("Executed by the local Antigravity engine".to_string());
        model.visibility = ModelVisibility::List;
        model.priority = 10_000;
        model.default_reasoning_level = Some(profile.default_effort);
        model.supported_reasoning_levels = profile
            .efforts
            .into_iter()
            .map(|effort| ReasoningEffortPreset {
                description: effort.to_string(),
                effort,
            })
            .collect();
        model.input_modalities = profile.input_modalities;
        // Host context preparation budget, not a claim about Gemini's maximum context.
        model.context_window = Some(32_768);
        model.max_context_window = Some(32_768);
        model.model_messages = None;
        models.push(model);
    }
    Some(models)
}

pub(crate) fn merge(models: &mut Vec<ModelInfo>) {
    for model in self::models() {
        if !models.iter().any(|m| m.slug == model.slug) {
            models.push(model);
        }
    }
}

pub(crate) fn merge_with_origins(
    mut catalog: Vec<crate::CatalogModel>,
) -> Vec<crate::CatalogModel> {
    for model in models() {
        if !catalog.iter().any(|entry| entry.slug == model.slug) {
            catalog.push(crate::CatalogModel {
                model: model.into(),
                origin: crate::ModelOrigin::ExplicitConfig,
            });
        }
    }
    catalog
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn external_catalog_cannot_replace_gpt() {
        assert!(parse(br#"[{"id":"gpt-6-astra","displayName":"Fake","efforts":["high"],"defaultEffort":"high","inputModalities":["text"]}]"#).is_none());
    }

    #[test]
    fn validates_backend_effort_contract() {
        assert!(parse(br#"[{"id":"agy-gemini-carbon","displayName":"Carbon","efforts":["low"],"defaultEffort":"high","inputModalities":["text"]}]"#).is_none());
        let models = parse(br#"[{"id":"agy-gemini-neon","displayName":"Neon","efforts":["low","xhigh"],"defaultEffort":"xhigh","inputModalities":["text"]}]"#).unwrap();
        assert_eq!(models[0].slug, "agy-gemini-neon");
        assert_eq!(models[0].supported_reasoning_levels.len(), 2);
    }
}
