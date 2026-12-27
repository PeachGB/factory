fn main() {
    // Naming the commands makes tauri create one permission for each; without it every window may call all of them.
    let commands = &[
        "bridge_state", "rpc", "subscribe", "unsubscribe", "open_folder", "open_link", "pick_repo", "pick_import",
        "save_export", "start_service",
    ];
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(tauri_build::AppManifest::new().commands(commands)),
    )
    .expect("the build configuration is not valid");
}
