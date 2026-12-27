//! Desktop notifications for `notice` events.
use serde_json::Value;
use tauri::AppHandle;
use tauri_plugin_notification::NotificationExt;

/// Notification servers read markup, and titles come from models and repositories.
fn clean(text: &str) -> String {
    let short: String = text.chars().filter(|c| !c.is_control()).take(120).collect();
    short.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
}

fn text(data: &Value) -> Option<(&'static str, String)> {
    let param = |name: &str| data["params"][name].as_str().map(clean).unwrap_or_default();
    let title = match data["code"].as_str()? {
        "ticket_done" => "Ticket terminado",
        "ticket_needs_you" => "La factory te necesita",
        "ticket_failed" => "Un ticket falló",
        "providers_unavailable" => "No hay modelos disponibles",
        "project_paused" => "Proyecto en pausa",
        "merge_ready" => "Merge listo para tu OK",
        _ => return None,
    };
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
}
