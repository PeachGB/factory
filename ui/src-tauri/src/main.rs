#![forbid(unsafe_code)]
mod bridge;
mod commands;
mod notify;

use serde_json::json;
use tauri::{Emitter, Manager};
use tokio::sync::{mpsc, oneshot};

use bridge::{Bridge, Command};
use commands::Link;

fn main() {
    tauri::Builder::default()
        // First, so that a second start only brings the window forward.
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .setup(|app| {
            let (tx, rx) = mpsc::unbounded_channel();
            app.manage(Link::new(tx.clone()));
            let handle = app.handle().clone();
            let state = move |value: serde_json::Value| {
                let link = handle.state::<Link>();
                let connected = value["connected"] == true;
                *link.state.lock().unwrap() = value.clone();
                let _ = handle.emit("bridge", value);
                if connected {
                    listen_for_notices(&handle);
                }
            };
            tauri::async_runtime::spawn(Bridge::new(bridge::socket_path(), rx, state).run());
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            commands::bridge_state, commands::rpc, commands::subscribe, commands::unsubscribe, commands::open_folder,
            commands::open_link, commands::pick_repo, commands::pick_import, commands::save_export,
            commands::start_service,
        ])
        .run(tauri::generate_context!())
        .expect("the window could not be created");
}

/// Subscription 0 exists once; after a reconnection the bridge resumes it by itself.
fn listen_for_notices(app: &tauri::AppHandle) {
    static ONCE: std::sync::Once = std::sync::Once::new();
    ONCE.call_once(|| {
        let handle = app.clone();
        let sink = Box::new(move |batch: serde_json::Value| {
            let events: Vec<serde_json::Value> = batch["events"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|event| event["data"].clone())
                .collect();
            if events.is_empty() {
                return true;
            }
            let handle = handle.clone();
            tauri::async_runtime::spawn(async move {
                let tx = handle.state::<Link>().tx.clone();
                let (reply, answer) = oneshot::channel();
                if tx.send(Command::Call { method: "settings.get".into(), params: json!({}), reply }).is_err() {
                    return;
                }
                if let Ok(Ok(settings)) = answer.await {
                    if notify::enabled(&settings) {
                        for data in &events {
                            notify::show(&handle, data);
                        }
                    }
                }
            });
            true
        });
        let (reply, _) = oneshot::channel();
        let _ = app.state::<Link>().tx.send(Command::Subscribe { id: 0, params: json!({"kinds": ["notice"]}), sink, reply });
    });
}
