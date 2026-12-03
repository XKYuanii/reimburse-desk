mod files;
mod icons;
mod paths;
mod sidecar;

use files::{
    clear_export_dir, get_export_dir, open_derived_copy, open_original_file, open_upright_file,
    pick_export_dir, pick_import_files, pick_theme_image, read_selected_file, save_export_file,
    Selection,
};
use paths::{canonical, wide, Paths};
use serde::Serialize;
use std::{
    env, io,
    os::windows::{
        io::{AsRawHandle, OwnedHandle},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::Command,
    ptr::{null, null_mut},
    sync::Mutex,
    thread,
};
use tauri::{
    menu::MenuBuilder,
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, DragDropEvent, Emitter, Manager, RunEvent, State, WebviewWindow, WindowEvent,
};
use windows_sys::Win32::{
    Foundation::{GetLastError, ERROR_ALREADY_EXISTS, WAIT_OBJECT_0},
    System::Threading::{CreateEventW, CreateMutexW, SetEvent, WaitForSingleObject, INFINITE},
    UI::WindowsAndMessaging::{AllowSetForegroundWindow, MessageBoxW, ASFW_ANY, MB_ICONERROR},
};
use winreg::{
    enums::{HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE},
    RegKey,
};

#[derive(Clone, Serialize)]
struct RuntimeInfo {
    backend_url: String,
    app_version: &'static str,
    data_dir: PathBuf,
    is_portable: bool,
    is_tauri: bool,
    workspace_id: String,
    instance_token: String,
}

struct Desktop {
    info: RuntimeInfo,
    program_dir: PathBuf,
    app_dir: PathBuf,
    custom_workspace: bool,
    icons: icons::WindowIcons,
    engine: Mutex<Option<sidecar::Engine>>,
    _instance: OwnedHandle,
}

fn focus(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
        let _ = w.emit_to("main", "desktop-window-visible", true);
    }
}

fn show_error(message: &str) {
    unsafe {
        MessageBoxW(
            null_mut(),
            wide(message).as_ptr(),
            wide("报销台").as_ptr(),
            MB_ICONERROR,
        );
    }
}

fn enter_workspace(id: &str) -> io::Result<Option<(OwnedHandle, OwnedHandle)>> {
    // Open the auto-reset event first so a duplicate can signal even during startup.
    unsafe {
        let wake = sidecar::owned(CreateEventW(
            null(),
            0,
            0,
            wide(format!(r"Local\Reimburse.Focus.{id}")).as_ptr(),
        ))?;
        let mutex = CreateMutexW(
            null(),
            0,
            wide(format!(r"Local\Reimburse.Desk.{id}")).as_ptr(),
        );
        let last = GetLastError();
        let instance = sidecar::owned(mutex)?;
        if last == ERROR_ALREADY_EXISTS {
            AllowSetForegroundWindow(ASFW_ANY);
            if SetEvent(wake.as_raw_handle()) == 0 {
                return Err(io::Error::last_os_error());
            }
            return Ok(None);
        }
        Ok(Some((instance, wake)))
    }
}

#[tauri::command]
fn get_desktop_runtime_info(state: State<Desktop>) -> RuntimeInfo {
    state.info.clone()
}
#[tauri::command]
fn minimize_window(window: WebviewWindow) -> tauri::Result<()> {
    window.minimize()
}
#[tauri::command]
fn toggle_maximize(window: WebviewWindow) -> tauri::Result<()> {
    if window.is_maximized()? {
        window.unmaximize()
    } else {
        window.maximize()
    }
}
#[tauri::command]
fn is_maximized(window: WebviewWindow) -> tauri::Result<bool> {
    window.is_maximized()
}
#[tauri::command]
fn hide_to_tray(window: WebviewWindow) -> tauri::Result<()> {
    window.hide()?;
    window.emit_to("main", "desktop-window-visible", false)
}
#[tauri::command]
fn start_window_drag(window: WebviewWindow) -> tauri::Result<()> {
    window.start_dragging()
}
#[tauri::command]
fn quit_app(app: AppHandle) {
    app.exit(0);
}

#[tauri::command]
fn set_app_icon(asset_id: String, app: AppHandle, state: State<Desktop>) -> Result<(), String> {
    state
        .icons
        .apply(&app, &state.info.data_dir, Some(&asset_id))
}

#[tauri::command]
fn reset_app_icon(app: AppHandle, state: State<Desktop>) -> Result<(), String> {
    state.icons.apply(&app, &state.info.data_dir, None)
}

fn explorer(path: &Path, select: bool) -> Result<(), String> {
    let path = canonical(path)?;
    if !path.exists() {
        return Err("文件或目录不存在".into());
    }
    let windows = env::var_os("SystemRoot").ok_or("无法定位 Windows 目录")?;
    let mut cmd = Command::new(Path::new(&windows).join("explorer.exe"));
    if select {
        cmd.raw_arg(format!(r#"/select,"{}""#, path.display()));
    } else {
        cmd.arg(path);
    }
    cmd.spawn()
        .map(|_| ())
        .map_err(|e| format!("打开资源管理器失败：{e}"))
}

#[tauri::command]
fn open_data_dir(state: State<Desktop>) -> Result<(), String> {
    explorer(&state.info.data_dir, false)
}
#[tauri::command]
fn reveal_path_in_explorer(
    path: PathBuf,
    state: State<Desktop>,
    grants: State<Selection>,
) -> Result<(), String> {
    let path = canonical(&path)?;
    if !path.starts_with(&state.info.data_dir) && !grants.can_reveal(&path) {
        return Err("只能定位当前工作区文件或刚保存的导出文件".into());
    }
    explorer(&path, true)
}

const RUN_KEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const ENTRY: &str = "ReimburseDesktop";

fn login_command() -> io::Result<String> {
    let exe = env::current_exe()?.display().to_string();
    Ok(if exe.contains([' ', '\t']) {
        format!("\"{exe}\"")
    } else {
        exe
    })
}

#[tauri::command]
fn get_autostart(state: State<Desktop>) -> Result<bool, String> {
    if state.custom_workspace {
        return Ok(false);
    }
    let result = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey_with_flags(RUN_KEY, KEY_READ)
        .and_then(|key| key.get_value::<String, _>(ENTRY));
    match result {
        Ok(value) => Ok(value == login_command().map_err(|e| e.to_string())?),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(format!("读取自启动设置失败：{e}")),
    }
}

#[tauri::command]
fn set_autostart(enabled: bool, state: State<Desktop>) -> Result<(), String> {
    if state.custom_workspace {
        return if enabled {
            Err("自定义数据目录无法绑定开机自启动，请改用默认目录或便携模式后再开启".into())
        } else {
            Ok(())
        };
    }
    let update = || -> io::Result<()> {
        let (key, _) =
            RegKey::predef(HKEY_CURRENT_USER).create_subkey_with_flags(RUN_KEY, KEY_SET_VALUE)?;
        if enabled {
            key.set_value(ENTRY, &login_command()?)
        } else {
            match key.delete_value(ENTRY) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
                result => result,
            }
        }
    };
    update().map_err(|e| format!("更新自启动设置失败：{e}"))
}

fn launch() -> Result<(), String> {
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    let (app, python) = sidecar::resource_paths(&exe)?;
    let paths = Paths::resolve(&exe, &app)?;
    let Some((instance, wake)) =
        enter_workspace(&paths.workspace).map_err(|e| format!("无法建立工作区互斥体：{e}"))?
    else {
        return Ok(());
    };
    let network = paths::network(&paths.data)?;
    let (backend_url, instance_token, engine) =
        sidecar::start(&paths, &exe, &app, &python, &network)?;
    let mut context = tauri::generate_context!();
    context.config_mut().app.windows[0].data_directory =
        Some(PathBuf::from("workspaces").join(&paths.workspace));
    let desktop = Desktop {
        program_dir: canonical(exe.parent().ok_or("无法定位程序目录")?)?,
        app_dir: canonical(&app)?,
        info: RuntimeInfo {
            backend_url,
            app_version: env!("CARGO_PKG_VERSION"),
            data_dir: paths.data,
            is_portable: paths.portable,
            is_tauri: true,
            workspace_id: paths.workspace,
            instance_token,
        },
        custom_workspace: paths.custom,
        icons: icons::WindowIcons::default(),
        engine: Mutex::new(engine),
        _instance: instance,
    };

    let app = tauri::Builder::default()
        .manage(desktop)
        .manage(Selection::default())
        .invoke_handler(tauri::generate_handler![
            minimize_window,
            toggle_maximize,
            is_maximized,
            hide_to_tray,
            start_window_drag,
            quit_app,
            open_data_dir,
            reveal_path_in_explorer,
            get_desktop_runtime_info,
            pick_import_files,
            pick_theme_image,
            read_selected_file,
            save_export_file,
            open_original_file,
            open_upright_file,
            open_derived_copy,
            get_export_dir,
            pick_export_dir,
            clear_export_dir,
            get_autostart,
            set_autostart,
            set_app_icon,
            reset_app_icon
        ])
        .setup(move |app| {
            let menu = MenuBuilder::new(app)
                .text("open", "打开报销台")
                .text("data", "打开数据目录")
                .separator()
                .text("exit", "完全退出")
                .build()?;
            let desktop = app.state::<Desktop>();
            let data = &desktop.info.data_dir;
            let metrics = icons::Metrics::current(app.handle())?;
            let initial = match icons::saved_icon(data) {
                Some(id) => metrics
                    .prepare(data, Some(&id))
                    .or_else(|_| metrics.prepare(data, None))?,
                None => metrics.prepare(data, None)?,
            };
            TrayIconBuilder::with_id(icons::TRAY)
                .icon(initial.tray.clone())
                .tooltip("报销台")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, e| match e.id.as_ref() {
                    "open" => focus(app),
                    "data" => {
                        if let Err(e) = open_data_dir(app.state()) {
                            show_error(&e);
                        }
                    }
                    "exit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, e| {
                    if matches!(
                        e,
                        TrayIconEvent::Click {
                            button: MouseButton::Left,
                            button_state: MouseButtonState::Up,
                            ..
                        }
                    ) {
                        focus(tray.app_handle());
                    }
                })
                .build(app)?;
            desktop.icons.install_window(initial, false);
            let handle = app.handle().clone();
            thread::spawn(move || {
                while unsafe { WaitForSingleObject(wake.as_raw_handle(), INFINITE) }
                    == WAIT_OBJECT_0
                {
                    focus(&handle);
                }
            });
            focus(app.handle());
            Ok(())
        })
        .on_window_event(|win, e| match e {
            WindowEvent::ScaleFactorChanged { .. } | WindowEvent::Focused(true) => {
                if matches!(e, WindowEvent::Focused(true)) && win.is_visible().unwrap_or(false) {
                    let _ = win.emit_to("main", "desktop-window-visible", true);
                }
                let desktop = win.state::<Desktop>();
                let _ = desktop
                    .icons
                    .refresh(win.app_handle(), &desktop.info.data_dir);
            }
            WindowEvent::CloseRequested { api, .. } => {
                api.prevent_close();
                if win.hide().is_ok() {
                    let _ = win.emit_to("main", "desktop-window-visible", false);
                }
            }
            WindowEvent::DragDrop(DragDropEvent::Enter { .. }) => {
                let _ = win.emit_to("main", "desktop-drop-hover", true);
            }
            WindowEvent::DragDrop(DragDropEvent::Leave) => {
                let _ = win.emit_to("main", "desktop-drop-hover", false);
            }
            WindowEvent::DragDrop(DragDropEvent::Drop { paths, position }) => {
                let window = win.clone();
                let paths = paths.clone();
                let (x, y) = (position.x, position.y);
                tauri::async_runtime::spawn_blocking(move || {
                    let granted = window.state::<Selection>().drop_files(paths, x, y);
                    let _ = window.emit_to("main", "desktop-file-drop", granted);
                });
            }
            _ => {}
        })
        .build(context)
        .map_err(|e| format!("无法创建报销台窗口：{e}"))?;
    app.run(|handle, event| {
        if let RunEvent::Exit = event {
            drop(handle.state::<Desktop>().engine.lock().unwrap().take());
        }
    });
    Ok(())
}

pub fn run() {
    if let Err(e) = launch() {
        show_error(&e);
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn codegen_embeds_the_full_size_default_window_icon() {
        let context: tauri::Context<tauri::Wry> = tauri::generate_context!();
        let icon = context.default_window_icon().unwrap();
        assert_eq!((icon.width(), icon.height()), (256, 256));
    }
}
