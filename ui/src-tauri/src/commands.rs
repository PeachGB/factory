//! What the window may ask for. Paths are never accepted from it: folders are named by id and resolved by the service.
use std::collections::BTreeSet;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Stdio;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{LazyLock, Mutex};

use serde_json::{Value, json};
use tauri::ipc::Channel;
use tauri::{AppHandle, State};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_opener::OpenerExt;
use tokio::sync::{mpsc, oneshot};

use crate::bridge::{self, Command, Reply, error};

const MAX_IMPORT: u64 = 1024 * 1024;

/// Generated from the API schema. The two that are missing here belong to the bridge itself.
static METHODS: LazyLock<BTreeSet<String>> = LazyLock::new(|| {
    let all: BTreeSet<String> = serde_json::from_str(include_str!("../methods.gen.json")).expect("a list of names");
    let own = ["system.hello", "system.path", "event.subscribe", "event.unsubscribe"];
    all.into_iter().filter(|name| !own.contains(&name.as_str())).collect()
});

pub struct Link {
    pub tx: mpsc::UnboundedSender<Command>,
    pub state: Mutex<Value>,
    next: AtomicU32,
}

impl Link {
    pub fn new(tx: mpsc::UnboundedSender<Command>) -> Self {
        // 0 is the bridge's own subscription, for notifications.
        Self { tx, state: Mutex::new(json!({"connected": false})), next: AtomicU32::new(1) }
    }

    pub async fn call(&self, method: &str, params: Value) -> Reply {
        let (reply, answer) = oneshot::channel();
        self.push(Command::Call { method: method.into(), params, reply })?;
        answer.await.unwrap_or_else(|_| Err(error("DISCONNECTED", "the bridge stopped")))
    }

    fn push(&self, command: Command) -> Result<(), Value> {
        self.tx.send(command).map_err(|_| error("DISCONNECTED", "the bridge stopped"))
    }
}

fn allowed(method: &str) -> bool {
    METHODS.contains(method)
}

#[tauri::command]
pub fn bridge_state(link: State<'_, Link>) -> Value {
    link.state.lock().unwrap().clone()
}

#[tauri::command]
pub async fn rpc(link: State<'_, Link>, method: String, params: Value) -> Reply {
    if !allowed(&method) {
        return Err(error("UNKNOWN_METHOD", "this method is not available to the window"));
    }
    link.call(&method, params).await
}

#[tauri::command]
pub async fn subscribe(link: State<'_, Link>, params: Value, channel: Channel<Value>) -> Result<u32, Value> {
    let id = link.next.fetch_add(1, Ordering::Relaxed);
    let (reply, answer) = oneshot::channel();
    let sink = Box::new(move |batch| channel.send(batch).is_ok());
    link.push(Command::Subscribe { id, params, sink, reply })?;
    answer.await.unwrap_or_else(|_| Err(error("DISCONNECTED", "the bridge stopped")))?;
    Ok(id)
}

#[tauri::command]
pub fn unsubscribe(link: State<'_, Link>, id: u32) -> Result<(), Value> {
    link.push(Command::Unsubscribe { id })
}

#[tauri::command]
pub async fn open_folder(app: AppHandle, link: State<'_, Link>, kind: String, id: String) -> Result<(), Value> {
    let found = link.call("system.path", json!({"kind": kind, "id": id})).await?;
    let path = found["path"].as_str().unwrap_or_default();
    if !Path::new(path).is_dir() {
        return Err(error("NOT_FOUND", "the folder does not exist"));
    }
    app.opener().open_path(path, None::<&str>).map_err(|e| error("OPEN", &e.to_string()))
}

/// http or https with a host, and nothing that could hide where the link goes.
fn safe_link(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("https://").or_else(|| url.strip_prefix("http://")) else { return false };
    let host = rest.split(['/', '?', '#']).next().unwrap_or_default();
    url.len() <= 2048 && !host.is_empty() && !host.contains(['@', '\\']) && url.chars().all(|c| c.is_ascii_graphic())
}

#[tauri::command]
pub fn open_link(app: AppHandle, url: String) -> Result<(), Value> {
    if !safe_link(&url) {
        return Err(error("BAD_LINK", "only plain http and https links are opened"));
    }
    app.opener().open_url(url, None::<&str>).map_err(|e| error("OPEN", &e.to_string()))
}

#[tauri::command]
pub async fn pick_repo(app: AppHandle) -> Result<Option<String>, Value> {
    let (tx, rx) = oneshot::channel();
    app.dialog().file().set_title("Elegí la carpeta del repositorio").pick_folder(move |p| { let _ = tx.send(p); });
    let picked = rx.await.ok().flatten().and_then(|p| p.into_path().ok());
    Ok(picked.map(|p| p.to_string_lossy().into_owned()))
}

/// Reads one file that the user chose. A SKILL.md becomes a bundle with that skill; its folder gives the id.
#[tauri::command]
pub async fn pick_import(app: AppHandle) -> Result<Option<String>, Value> {
    let (tx, rx) = oneshot::channel();
    app.dialog().file().set_title("Elegí qué importar").add_filter("Pipeline, agente o SKILL.md", &["json", "md"])
        .pick_file(move |p| { let _ = tx.send(p); });
    let Some(path) = rx.await.ok().flatten().and_then(|p| p.into_path().ok()) else { return Ok(None) };
    let meta = std::fs::metadata(&path).map_err(|e| error("READ", &e.to_string()))?;
    if !meta.is_file() || meta.len() > MAX_IMPORT {
        return Err(error("TOO_LARGE", "only a regular file of up to 1 MiB can be imported"));
    }
    let text = std::fs::read_to_string(&path).map_err(|_| error("READ", "the file is not UTF-8 text"))?;
    Ok(Some(import_text(&path, text)))
}

fn import_text(path: &Path, text: String) -> String {
    if path.extension().is_none_or(|e| !e.eq_ignore_ascii_case("md")) {
        return text;
    }
    let folder = path.parent().and_then(Path::file_name).map(|n| n.to_string_lossy().to_lowercase()).unwrap_or_default();
    let mut id: String = folder.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '-' }).collect();
    id = id.trim_matches(|c: char| !c.is_ascii_lowercase()).chars().take(32).collect();
    if id.is_empty() {
        id = "skill".into();
    }
    json!({"factory_graph_bundle": 1, "pipelines": [], "agents": [], "skills": [{"id": id, "text": text}]}).to_string()
}

#[tauri::command]
pub async fn save_export(app: AppHandle, link: State<'_, Link>, kind: String, id: String) -> Result<bool, Value> {
    let bundle = link.call("export.get", json!({"kind": kind, "id": id})).await?;
    let name = bundle["name"].as_str().unwrap_or("export.json").replace('/', "-");
    let (tx, rx) = oneshot::channel();
    app.dialog().file().set_title("Exportar").set_file_name(name).save_file(move |p| { let _ = tx.send(p); });
    let Some(path) = rx.await.ok().flatten().and_then(|p| p.into_path().ok()) else { return Ok(false) };
    std::fs::write(path, bundle["content"].as_str().unwrap_or_default()).map_err(|e| error("WRITE", &e.to_string()))?;
    Ok(true)
}

/// Starts the installed unit; without one, the service itself, detached so that it outlives the window.
#[tauri::command]
pub async fn start_service(link: State<'_, Link>) -> Result<(), Value> {
    let unit = tokio::process::Command::new("systemctl").args(["--user", "start", "factory-graph.service"])
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).status().await;
    if !unit.is_ok_and(|status| status.success()) {
        std::process::Command::new("factory-graph").arg("serve")
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).process_group(0).spawn()
            .map_err(|_| error("NO_SERVICE", "factory-graph is not installed or not on PATH"))?;
    }
    bridge::settle().await;
    link.push(Command::Retry)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_listed_methods_pass() {
        assert!(allowed("ticket.list"));
        for name in ["system.path", "system.hello", "event.subscribe", "ticket.nope", "", "../ticket.list"] {
            assert!(!allowed(name), "{name}");
        }
    }

    #[test]
    fn links_that_hide_their_target_are_refused() {
        assert!(safe_link("https://example.com/a?b=c#d"));
        for url in ["file:///etc/passwd", "javascript:alert(1)", "https://", "https://bank.com@evil.test/", "https://a b",
                    "https://ex\u{202e}ample.com", "http:///x"] {
            assert!(!safe_link(url), "{url}");
        }
    }

    #[test]
    fn a_skill_file_becomes_a_bundle() {
        let text = import_text(Path::new("/x/My Skill/SKILL.md"), "# hi".into());
        let bundle: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(bundle["skills"][0], json!({"id": "my-skill", "text": "# hi"}));
        assert_eq!(import_text(Path::new("/x/p.json"), "{}".into()), "{}");
    }
}
