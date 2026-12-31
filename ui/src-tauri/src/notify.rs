//! Desktop notifications for `notice` events.
use serde_json::Value;
use tauri::AppHandle;
use tauri_plugin_notification::NotificationExt;

/// Notification servers read markup, and titles come from models and repositories.
fn clean(text: &str) -> String {
    let short: String = text.chars().filter(|c| !c.is_control()).take(120).collect();
    short.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

fn title_for(code: &str, lang: &str) -> Option<&'static str> {
    match (lang, code) {
        ("en", "ticket_done") => Some("Ticket finished"),
        ("en", "ticket_needs_you") => Some("The factory needs you"),
        ("en", "ticket_failed") => Some("A ticket failed"),
        ("en", "ticket_split") => Some("Ticket split"),
        ("en", "providers_unavailable") => Some("No models available"),
        ("en", "project_paused") => Some("Project paused"),
        ("en", "merge_ready") => Some("Merge ready for your OK"),
        (_, "ticket_done") => Some("Ticket terminado"),
        (_, "ticket_needs_you") => Some("La factory te necesita"),
        (_, "ticket_failed") => Some("Un ticket falló"),
        (_, "ticket_split") => Some("Ticket partido"),
        (_, "providers_unavailable") => Some("No hay modelos disponibles"),
        (_, "project_paused") => Some("Proyecto en pausa"),
        (_, "merge_ready") => Some("Merge listo para tu OK"),
        _ => None,
    }
}

fn text(data: &Value) -> Option<(&'static str, String)> {
    let param = |name: &str| data["params"][name].as_str().map(clean).unwrap_or_default();
    let lang = if data["language"].as_str() == Some("en") { "en" } else { "es" };
    let title = title_for(data["code"].as_str()?, lang)?;
    let body = [param("title"), param("project")].into_iter().filter(|s| !s.is_empty()).collect::<Vec<_>>().join("\n");
    Some((title, body))
}

/// Whether `service.notify` is on in a `settings.get` answer.
pub fn enabled(settings: &Value) -> bool {
    settings["values"]["service"]["notify"].as_bool().unwrap_or(false)
}

pub fn show(app: &AppHandle, data: &Value) {
    if let Some((title, body)) = text(data) {
        let _ = app.notification().builder().title(title).body(body).show();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn notices_are_shown_only_when_the_switch_is_on() {
        assert!(enabled(&json!({"values": {"service": {"notify": true}}})));
        assert!(!enabled(&json!({"values": {"service": {"notify": false}}})));
        assert!(!enabled(&json!({"values": {}})));
    }

    #[test]
    fn markup_and_control_characters_do_not_reach_the_desktop() {
        let data = json!({"code": "ticket_done", "params": {"title": "<b>x</b>\u{1b}[31m & y", "project": "app"}});
        assert_eq!(text(&data).unwrap().1, "&lt;b&gt;x&lt;/b&gt;[31m &amp; y\napp");
        assert!(text(&json!({"code": "other"})).is_none());
    }

    #[test]
    fn notification_titles_follow_the_language_setting() {
        let es = json!({"code": "ticket_needs_you", "language": "es", "params": {"title": "x", "project": "app"}});
        let en = json!({"code": "ticket_needs_you", "language": "en", "params": {"title": "x", "project": "app"}});
        assert_eq!(text(&es).unwrap().0, "La factory te necesita");
        assert_eq!(text(&en).unwrap().0, "The factory needs you");
        let splitEs = json!({"code": "ticket_split", "language": "es", "params": {"title": "x", "project": "app"}});
        let splitEn = json!({"code": "ticket_split", "language": "en", "params": {"title": "x", "project": "app"}});
        assert_eq!(text(&splitEs).unwrap().0, "Ticket partido");
        assert_eq!(text(&splitEn).unwrap().0, "Ticket split");
    }
}
