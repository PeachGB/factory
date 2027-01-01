//! What the window may ask for. Paths are never accepted from it: folders are named by id and resolved by the service.
use std::collections::BTreeSet;
use std::ffi::{OsStr, OsString};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::Duration;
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

fn is_english(language: Option<&str>) -> bool {
    language == Some("en")
}

fn dialog_strings(language: Option<&str>) -> (&'static str, &'static str, &'static str, &'static str) {
    if is_english(language) {
        ("Choose the repository folder", "Choose what to import", "Pipeline, agent or SKILL.md", "Export")
    } else {
        ("Elegí la carpeta del repositorio", "Elegí qué importar", "Pipeline, agente o SKILL.md", "Exportar")
    }
}

/// The title of the folder dialog: for a repository, or for where a new project goes.
fn folder_title(language: Option<&str>, location: bool) -> &'static str {
    match (location, is_english(language)) {
        (false, _) => dialog_strings(language).0,
        (true, true) => "Choose where to create the project folder",
        (true, false) => "Elegí dónde crear la carpeta del proyecto",
    }
}

#[tauri::command]
pub async fn pick_repo(app: AppHandle, language: Option<String>, location: Option<bool>) -> Result<Option<String>, Value> {
    let (tx, rx) = oneshot::channel();
    let title = folder_title(language.as_deref(), location.unwrap_or(false));
    app.dialog().file().set_title(title).pick_folder(move |p| { let _ = tx.send(p); });
    let picked = rx.await.ok().flatten().and_then(|p| p.into_path().ok());
    Ok(picked.map(|p| p.to_string_lossy().into_owned()))
}

/// Reads one file that the user chose. A SKILL.md becomes a bundle with that skill; its folder gives the id.
#[tauri::command]
pub async fn pick_import(app: AppHandle, language: Option<String>) -> Result<Option<String>, Value> {
    let (tx, rx) = oneshot::channel();
    let (_, import_title, import_filter, _) = dialog_strings(language.as_deref());
    app.dialog().file().set_title(import_title).add_filter(import_filter, &["json", "md"])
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
pub async fn save_export(app: AppHandle, link: State<'_, Link>, kind: String, id: String, language: Option<String>) -> Result<bool, Value> {
    let bundle = link.call("export.get", json!({"kind": kind, "id": id})).await?;
    let name = bundle["name"].as_str().unwrap_or("export.json").replace('/', "-");
    let (tx, rx) = oneshot::channel();
    let (_, _, _, export_title) = dialog_strings(language.as_deref());
    app.dialog().file().set_title(export_title).set_file_name(name).save_file(move |p| { let _ = tx.send(p); });
    let Some(path) = rx.await.ok().flatten().and_then(|p| p.into_path().ok()) else { return Ok(false) };
    std::fs::write(path, bundle["content"].as_str().unwrap_or_default()).map_err(|e| error("WRITE", &e.to_string()))?;
    Ok(true)
}

const UNIT_NAME: &str = "factory-graph.service";
const PACKAGED_UNIT: &str = "/usr/lib/systemd/user/factory-graph.service";
const SYSTEMCTL_START_TIMEOUT: Duration = Duration::from_secs(10);
const SYSTEMCTL_PROBE_TIMEOUT: Duration = Duration::from_secs(5);
const START_FAILED_MESSAGE: &str = "El servicio no pudo arrancar. Para ver por qué, corré journalctl --user -u factory-graph.service. Antes de intentar de nuevo, corré systemctl --user reset-failed factory-graph.service.";
const START_MASKED_MESSAGE: &str = "El servicio está enmascarado y no pudo arrancar. Para ver por qué, corré journalctl --user -u factory-graph.service. Para habilitarlo de nuevo, corré systemctl --user unmask factory-graph.service.";
const START_FAILED_MESSAGE_EN: &str = "The service could not start. To see why, run journalctl --user -u factory-graph.service. Before trying again, run systemctl --user reset-failed factory-graph.service.";
const START_MASKED_MESSAGE_EN: &str = "The service is masked and could not start. To see why, run journalctl --user -u factory-graph.service. To enable it again, run systemctl --user unmask factory-graph.service.";

fn service_start_messages(language: Option<&str>) -> (&'static str, &'static str) {
    if is_english(language) {
        (START_FAILED_MESSAGE_EN, START_MASKED_MESSAGE_EN)
    } else {
        (START_FAILED_MESSAGE, START_MASKED_MESSAGE)
    }
}

fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(path)
        .map(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}

fn find_program_in(name: &str, path: Option<&OsStr>) -> Option<PathBuf> {
    let search = path?;
    for dir in std::env::split_paths(search) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        let candidate = dir.join(name);
        if is_executable(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn user_unit_path_from(xdg_config_home: Option<&OsStr>, home: Option<&OsStr>) -> Option<PathBuf> {
    if let Some(xdg) = xdg_config_home.filter(|value| !value.is_empty()) {
        return Some(PathBuf::from(xdg).join("systemd/user").join(UNIT_NAME));
    }
    home.filter(|value| !value.is_empty())
        .map(|home| PathBuf::from(home).join(".config/systemd/user").join(UNIT_NAME))
}

fn unit_exists_in(packaged: &Path, user: Option<&Path>) -> bool {
    packaged.is_file() || user.is_some_and(|path| path.is_file())
}

fn systemctl_program() -> Option<PathBuf> {
    let path = std::env::var_os("PATH")
        .unwrap_or_else(|| OsString::from("/usr/local/bin:/usr/bin:/bin"));
    find_program_in("systemctl", Some(path.as_os_str()))
}

fn unit_exists() -> bool {
    let user = user_unit_path_from(
        std::env::var_os("XDG_CONFIG_HOME").as_deref(),
        std::env::var_os("HOME").as_deref(),
    );
    unit_exists_in(Path::new(PACKAGED_UNIT), user.as_deref())
}

fn spawn_detached(program: &OsStr) -> Result<(), Value> {
    std::process::Command::new(program).arg("serve")
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).process_group(0).spawn()
        .map(|_| ())
        .map_err(|_| error("NO_SERVICE", "factory-graph is not installed or not on PATH"))
}

async fn run_systemctl(program: &Path, args: &[&str], timeout: Duration) -> Option<std::process::Output> {
    let mut command = tokio::process::Command::new(program);
    command.args(args)
        .env("LC_ALL", "C")
        .stdin(Stdio::null())
        .kill_on_drop(true);
    match tokio::time::timeout(timeout, command.output()).await {
        Ok(Ok(output)) => Some(output),
        _ => None,
    }
}

struct ManagerProbe {
    load_state: Option<String>,
}

async fn probe_manager(program: &Path, timeout: Duration) -> Option<ManagerProbe> {
    let output = run_systemctl(
        program,
        &["--user", "show", "--property=Version", "--property=LoadState", UNIT_NAME],
        timeout,
    ).await?;
    if !output.status.success() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let load_state = stdout.lines().find_map(|line| {
        line.trim()
            .strip_prefix("LoadState=")
            .map(|value| value.trim().to_ascii_lowercase())
    });
    Some(ManagerProbe { load_state })
}

fn mentions_masked(output: Option<&std::process::Output>) -> bool {
    let Some(output) = output else { return false; };
    let mut text = String::from_utf8_lossy(&output.stdout).into_owned();
    text.push_str(&String::from_utf8_lossy(&output.stderr));
    text.to_ascii_lowercase().contains("masked")
}

async fn start_service_action_lang(
    language: Option<&str>,
    systemctl: Option<&Path>,
    unit_present: bool,
    fallback: &OsStr,
    start_timeout: Duration,
    probe_timeout: Duration,
) -> Result<(), Value> {
    let Some(program) = systemctl else {
        return spawn_detached(fallback);
    };
    let start = run_systemctl(program, &["--user", "start", UNIT_NAME], start_timeout).await;
    if start.as_ref().is_some_and(|output| output.status.success()) {
        return Ok(());
    }
    let Some(probe) = probe_manager(program, probe_timeout).await else {
        return spawn_detached(fallback);
    };
    let load_state = probe.load_state.as_deref();
    let manager_has_unit = load_state.is_some_and(|state| !state.is_empty() && state != "not-found");
    let masked = mentions_masked(start.as_ref()) || load_state.is_some_and(|state| state.starts_with("masked"));
    if unit_present || manager_has_unit {
        let (failed, masked_message) = service_start_messages(language);
        let message = if masked { masked_message } else { failed };
        return Err(error("SERVICE_START", message));
    }
    spawn_detached(fallback)
}

#[cfg(test)]
async fn start_service_action(
    systemctl: Option<&Path>,
    unit_present: bool,
    fallback: &OsStr,
    start_timeout: Duration,
    probe_timeout: Duration,
) -> Result<(), Value> {
    start_service_action_lang(None, systemctl, unit_present, fallback, start_timeout, probe_timeout).await
}

/// Starts the installed unit; without a unit or a user manager, the service itself, detached so that it outlives the window.
#[tauri::command]
pub async fn start_service(link: State<'_, Link>, language: Option<String>) -> Result<(), Value> {
    let systemctl = systemctl_program();
    let fallback = OsString::from("factory-graph");
    start_service_action_lang(
        language.as_deref(),
        systemctl.as_deref(),
        unit_exists(),
        &fallback,
        SYSTEMCTL_START_TIMEOUT,
        SYSTEMCTL_PROBE_TIMEOUT,
    ).await?;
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

    // Forking while another test holds a just-written script open for writing makes exec return ETXTBSY.
    static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    const FAST: Duration = Duration::from_millis(100);

    fn script(dir: &Path, name: &str, body: &str) -> PathBuf {
        let path = dir.join(name);
        std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        use std::os::unix::fs::PermissionsExt;
        let mut perms = std::fs::metadata(&path).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&path, perms).unwrap();
        path
    }

    async fn wait_exists(path: &Path) -> bool {
        for _ in 0..100 {
            if path.exists() {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        path.exists()
    }

    fn fallback_script(dir: &Path, marker: &Path) -> PathBuf {
        script(dir, "factory-graph", &format!("printf '%s' \"$*\" > '{}'", marker.display()))
    }

    #[tokio::test]
    async fn resolves_programs_and_units_from_paths() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let systemctl = script(dir.path(), "systemctl", "exit 0");
        std::fs::write(dir.path().join("not-executable"), "x").unwrap();
        assert_eq!(find_program_in("systemctl", Some(dir.path().as_os_str())), Some(systemctl));
        assert_eq!(find_program_in("not-executable", Some(dir.path().as_os_str())), None);
        assert_eq!(find_program_in("systemctl", None), None);

        let packaged = dir.path().join("packaged.service");
        let user = dir.path().join("user.service");
        assert!(!unit_exists_in(&packaged, Some(&user)));
        std::fs::write(&packaged, "unit").unwrap();
        assert!(unit_exists_in(&packaged, Some(&user)));
        std::fs::remove_file(&packaged).unwrap();
        std::fs::write(&user, "unit").unwrap();
        assert!(unit_exists_in(&packaged, Some(&user)));
        let xdg = dir.path().join("xdg");
        let home = dir.path().join("home");
        assert_eq!(
            user_unit_path_from(Some(xdg.as_os_str()), Some(home.as_os_str())),
            Some(xdg.join("systemd/user/factory-graph.service"))
        );
        assert_eq!(
            user_unit_path_from(Some(OsStr::new("")), Some(home.as_os_str())),
            Some(home.join(".config/systemd/user/factory-graph.service"))
        );
    }

    #[tokio::test]
    async fn starts_the_unit_when_systemctl_succeeds() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        script(dir.path(), "systemctl", &format!("printf '%s\\n' \"$*\" >> '{}'\nexit 0", log.display()));
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        assert!(start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.is_ok());
        assert_eq!(std::fs::read_to_string(&log).unwrap().trim(), "--user start factory-graph.service");
        assert!(!marker.exists());
    }

    fn probe_script(log: &Path, start: &str, load_state: &str) -> String {
        format!(
            r#"printf '%s\n' "$*" >> '{}'
case "$*" in
  "--user start factory-graph.service") {start};;
  "--user show --property=Version --property=LoadState factory-graph.service") echo 'Version=257'; echo 'LoadState={load_state}'; exit 0;;
esac
exit 1"#,
            log.display()
        )
    }

    #[tokio::test]
    async fn refuses_to_fall_back_when_a_unit_fails_to_start() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        let body = probe_script(&log, "echo 'Failed to start factory-graph.service' >&2; exit 1", "loaded");
        script(dir.path(), "systemctl", &body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let failed = start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        assert_eq!(failed["data"]["kind"], "SERVICE_START");
        assert!(failed["message"].as_str().unwrap().contains("journalctl --user -u factory-graph.service"));
        assert!(failed["message"].as_str().unwrap().contains("systemctl --user reset-failed factory-graph.service"));
        let calls = std::fs::read_to_string(&log).unwrap();
        assert!(calls.contains("--user start factory-graph.service"));
        assert!(calls.contains("--user show --property=Version --property=LoadState factory-graph.service"));
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn falls_back_to_detached_when_manager_does_not_answer() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        script(dir.path(), "systemctl", "exit 1");
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        assert!(start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.is_ok());
        assert!(wait_exists(&marker).await);
        assert_eq!(std::fs::read_to_string(&marker).unwrap(), "serve");
    }

    #[tokio::test]
    async fn falls_back_to_detached_when_manager_answers_without_a_unit() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        let body = probe_script(&log, "exit 1", "not-found");
        script(dir.path(), "systemctl", &body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        assert!(start_service_action(Some(&found), false, fallback.as_os_str(), FAST, FAST).await.is_ok());
        assert!(wait_exists(&marker).await);
        assert_eq!(std::fs::read_to_string(&marker).unwrap(), "serve");
    }

    #[tokio::test]
    async fn refuses_detached_when_manager_knows_a_unit_file_lookup_misses() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        let body = probe_script(&log, "exit 1", "loaded");
        script(dir.path(), "systemctl", &body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let failed = start_service_action(Some(&found), false, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        assert_eq!(failed["data"]["kind"], "SERVICE_START");
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn masked_load_state_counts_as_existing_and_suggests_unmask() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        let body = probe_script(&log, "exit 1", "masked");
        script(dir.path(), "systemctl", &body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let failed = start_service_action(Some(&found), false, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        let message = failed["message"].as_str().unwrap();
        assert!(message.contains("systemctl --user unmask factory-graph.service"));
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn falls_back_to_detached_without_user_systemd() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        assert!(start_service_action(None, true, fallback.as_os_str(), FAST, FAST).await.is_ok());
        assert!(wait_exists(&marker).await);
        assert_eq!(std::fs::read_to_string(&marker).unwrap(), "serve");
    }

    #[tokio::test]
    async fn suggests_unmask_when_the_unit_is_masked() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let body = r#"case "$*" in
  "--user start factory-graph.service") echo 'Failed to start factory-graph.service: Unit factory-graph.service is masked.' >&2; exit 1;;
  "--user show --property=Version --property=LoadState factory-graph.service") echo 'Version=257'; echo 'LoadState=loaded'; exit 0;;
esac
exit 1"#;
        script(dir.path(), "systemctl", body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let failed = start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        let message = failed["message"].as_str().unwrap();
        assert!(message.contains("systemctl --user unmask factory-graph.service"));
        assert!(!message.contains("reset-failed"));
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn bounds_a_hung_start_call() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let body = r#"case "$*" in
  "--user start factory-graph.service") exec sleep 5;;
  "--user show --property=Version --property=LoadState factory-graph.service") echo 'Version=257'; echo 'LoadState=loaded'; exit 0;;
esac
exit 1"#;
        script(dir.path(), "systemctl", body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let began = std::time::Instant::now();
        let failed = start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        assert_eq!(failed["data"]["kind"], "SERVICE_START");
        assert!(began.elapsed() < Duration::from_secs(2));
        assert!(!marker.exists());
    }

    #[tokio::test]
    async fn bounds_a_hung_manager_probe() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let body = r#"case "$*" in
  "--user start factory-graph.service") exit 1;;
  "--user show --property=Version --property=LoadState factory-graph.service") exec sleep 5;;
esac
exit 1"#;
        script(dir.path(), "systemctl", body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let began = std::time::Instant::now();
        assert!(start_service_action(Some(&found), true, fallback.as_os_str(), FAST, FAST).await.is_ok());
        assert!(began.elapsed() < Duration::from_secs(2));
        assert!(wait_exists(&marker).await);
    }

    #[test]
    fn dialog_and_start_messages_follow_language() {
        assert_eq!(dialog_strings(None).0, "Elegí la carpeta del repositorio");
        assert_eq!(dialog_strings(Some("en")).0, "Choose the repository folder");
        assert_eq!(dialog_strings(Some("en")).3, "Export");
        assert_eq!(folder_title(None, false), "Elegí la carpeta del repositorio");
        assert_eq!(folder_title(None, true), "Elegí dónde crear la carpeta del proyecto");
        assert_eq!(folder_title(Some("en"), true), "Choose where to create the project folder");
        assert!(service_start_messages(Some("en")).0.starts_with("The service could not start."));
        assert!(service_start_messages(Some("en")).1.contains("unmask"));
        assert!(service_start_messages(None).0.starts_with("El servicio no pudo arrancar."));
    }

    #[tokio::test]
    async fn english_start_failure_message_is_english() {
        let _guard = TEST_LOCK.lock().await;
        let dir = tempfile::tempdir().unwrap();
        let log = dir.path().join("systemctl.log");
        let body = probe_script(&log, "echo 'Failed to start factory-graph.service' >&2; exit 1", "loaded");
        script(dir.path(), "systemctl", &body);
        let marker = dir.path().join("detached");
        let fallback = fallback_script(dir.path(), &marker);
        let found = find_program_in("systemctl", Some(dir.path().as_os_str())).unwrap();
        let failed = start_service_action_lang(Some("en"), Some(&found), true, fallback.as_os_str(), FAST, FAST).await.unwrap_err();
        let message = failed["message"].as_str().unwrap();
        assert!(message.starts_with("The service could not start."));
        assert!(message.contains("reset-failed"));
    }
}
