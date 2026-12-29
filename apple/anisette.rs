//! Linux bridge for WirDrop. The worker owns the short-lived local provider.
use std::path::Path;

pub struct Anisette;

impl Anisette {
    pub async fn start(_: &Path) -> Result<Self, String> {
        Ok(Self)
    }

    pub fn headers(&mut self) -> Result<Vec<(&'static str, String)>, String> {
        crate::event(serde_json::json!({"ev":"device"}));
        let response = crate::read_request();
        [
            "X-Apple-I-Client-Time", "X-Apple-I-MD", "X-Apple-I-MD-M",
            "X-Apple-I-MD-LU", "X-Apple-I-MD-RINFO", "X-Apple-I-SRL-NO",
            "X-Apple-I-TimeZone", "X-Apple-Locale", "X-Mme-Device-Id",
        ].into_iter().map(|name| {
            let value = response[name].as_str().filter(|v| !v.is_empty()).ok_or("missing device header")?;
            Ok((name, value.to_owned()))
        }).collect()
    }

    pub fn client_data(&mut self) -> Result<plist::Dictionary, String> {
        let mut data: plist::Dictionary = self.headers()?.into_iter()
            .map(|(k, v)| (k.to_owned(), plist::Value::String(v))).collect();
        for (k, v) in [("bootstrap", "true"), ("icscrec", "true"), ("loc", self.locale()),
                       ("pbe", "false"), ("prkgen", "true"), ("svct", "iCloud")] {
            data.insert(k.into(), v.into());
        }
        Ok(data)
    }

    pub fn locale(&self) -> &str {
        "en_GB"
    }
}
