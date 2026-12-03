fn main() {
    println!("cargo:rerun-if-changed=icons");
    // Development runs the repository's sidecar. The release resources exist only
    // during a desktop build. Preserve any other overrides supplied by the CLI.
    if std::env::var("PROFILE").as_deref() == Ok("debug") {
        let mut config: serde_json::Value =
            serde_json::from_str(&std::env::var("TAURI_CONFIG").unwrap_or_else(|_| "{}".into()))
                .expect("invalid TAURI_CONFIG");
        config["bundle"]["resources"] = serde_json::json!([]);
        std::env::set_var("TAURI_CONFIG", config.to_string());
    }
    let commands = &[
        "minimize_window",
        "toggle_maximize",
        "is_maximized",
        "hide_to_tray",
        "quit_app",
        "start_window_drag",
        "get_desktop_runtime_info",
        "open_data_dir",
        "reveal_path_in_explorer",
        "pick_import_files",
        "pick_theme_image",
        "read_selected_file",
        "save_export_file",
        "open_original_file",
        "open_upright_file",
        "open_derived_copy",
        "get_export_dir",
        "pick_export_dir",
        "clear_export_dir",
        "get_autostart",
        "set_autostart",
        "set_app_icon",
        "reset_app_icon",
    ];
    tauri_build::try_build(
        tauri_build::Attributes::new()
            .app_manifest(tauri_build::AppManifest::new().commands(commands)),
    )
    .expect("无法生成主窗口权限清单");
}
