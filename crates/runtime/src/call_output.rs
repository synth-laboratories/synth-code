//! The `output` of one `function_call_output` input item: a string, or the parts that add a picture.
use serde::Serialize;

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum CallOutput {
    Text(String),
    /// The call's text, then the picture it describes.
    Parts([OutputPart; 2]),
}

#[derive(Debug, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum OutputPart {
    InputText { text: String },
    InputImage { image_url: String },
}

impl CallOutput {
    pub(crate) fn with_png(text: String, png: &[u8]) -> Self {
        let image_url = format!("data:image/png;base64,{}", crate::model_catalog::b64_encode(png));
        Self::Parts([OutputPart::InputText { text }, OutputPart::InputImage { image_url }])
    }
}
