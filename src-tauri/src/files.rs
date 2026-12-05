use crate::paths::{canonical, key, wide};
use crate::Desktop;
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    ffi::OsString,
    fs::{self, File, OpenOptions},
    io::{self, Read, Write},
    mem::size_of,
    os::windows::{
        ffi::OsStringExt,
        fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        Mutex,
    },
};
use tauri::{
    ipc::{InvokeBody, Request, Response},
    State, WebviewWindow,
};
use windows_sys::Win32::UI::Controls::Dialogs::*;
use windows_sys::Win32::{
    Storage::FileSystem::{
        MoveFileExW, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS,
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES, FILE_SHARE_READ, FILE_SHARE_WRITE,
    },
    System::Com::{CoInitializeEx, CoTaskMemFree, CoUninitialize, COINIT_APARTMENTTHREADED},
    UI::{
        Shell::{
            SHBrowseForFolderW, SHGetPathFromIDListEx, ShellExecuteW, BIF_NEWDIALOGSTYLE,
            BIF_RETURNONLYFSDIRS, BROWSEINFOW, GPFIDL_DEFAULT,
        },
        WindowsAndMessaging::SW_SHOWNORMAL,
    },
};
use winreg::{
    enums::{HKEY_CURRENT_USER, KEY_SET_VALUE},
    RegKey,
};

const MATERIAL: &[&str] = &[
    "pdf", "ofd", "xml", "png", "jpg", "jpeg", "webp", "heic", "heif", "bmp", "tif", "tiff", "gif",
    "avif", "zip", "rar",
];
const IMAGE: &[&str] = &["png", "jpg", "jpeg", "webp"];

#[derive(Clone, Serialize)]
pub struct DroppedFiles {
    #[serde(flatten)]
    selection: ImportSelection,
    backup: Option<PathBuf>,
    x: f64,
    y: f64,
}

#[derive(Clone, Default, Serialize)]
pub struct ImportSelection {
    materials: Vec<PathBuf>,
    limited: bool,
}

fn is_zip(path: &Path) -> bool {
    path.extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("zip"))
}

static NEXT_EXPORT_TICKET: AtomicU64 = AtomicU64::new(1);
const EXPORT_TICKET_PREFIX: &str = "__reimburse_export_ticket__:";
const EXPORT_REPICK_SENTINEL: &str = "__reimburse_export_repick__";
const EXPORT_TICKET_TTL_SECS: u64 = 300;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ExportTarget {
    AutoDir(PathBuf),
    ChosenFile(PathBuf),
}

#[derive(Default)]
pub struct Selection {
    readable: Mutex<HashSet<PathBuf>>,
    last_export: Mutex<Option<PathBuf>>,
    pending_exports: Mutex<Vec<(String, ExportTarget, std::time::Instant)>>,
}

impl Selection {
    pub fn can_reveal(&self, path: &Path) -> bool {
        self.last_export.lock().unwrap().as_deref() == Some(path)
    }

    pub fn mint_export(&self, target: ExportTarget) -> String {
        let now = std::time::Instant::now();
        let seq = NEXT_EXPORT_TICKET.fetch_add(1, Ordering::Relaxed);
        let wall = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let mut hasher = Sha256::new();
        hasher.update(std::process::id().to_le_bytes());
        hasher.update(seq.to_le_bytes());
        hasher.update(wall.to_le_bytes());
        hasher.update(((&now as *const std::time::Instant) as usize).to_le_bytes());
        let token = format!("{:x}", hasher.finalize());
        let mut guard = self.pending_exports.lock().unwrap();
        guard.retain(|(_, _, ts)| now.duration_since(*ts).as_secs() < EXPORT_TICKET_TTL_SECS);
        if guard.len() >= 16 {
            guard.remove(0);
        }
        guard.push((token.clone(), target, now));
        token
    }

    pub fn discard_export(&self, token: &str) -> bool {
        let mut guard = self.pending_exports.lock().unwrap();
        let before = guard.len();
        guard.retain(|(t, _, _)| t != token);
        guard.len() < before
    }

    pub fn take_export(&self, token: &str) -> Option<ExportTarget> {
        let now = std::time::Instant::now();
        let mut guard = self.pending_exports.lock().unwrap();
        guard.retain(|(_, _, ts)| now.duration_since(*ts).as_secs() < EXPORT_TICKET_TTL_SECS);
        let pos = guard.iter().position(|(t, _, _)| t == token)?;
        Some(guard.remove(pos).1)
    }

    pub fn grant(&self, paths: Vec<PathBuf>, extensions: &[&str]) -> Vec<PathBuf> {
        paths
            .into_iter()
            .filter_map(|path| {
                let _pins = pin_directory(path.parent()?).ok()?;
                self.grant_regular(&path, extensions)
            })
            .collect()
    }
    fn grant_regular(&self, path: &Path, extensions: &[&str]) -> Option<PathBuf> {
        let ext = path.extension()?.to_str()?;
        if !extensions.iter().any(|item| ext.eq_ignore_ascii_case(item)) {
            return None;
        }
        let _file = read_regular(path).ok()?;
        let path = canonical(path).ok()?;
        if !ext.eq_ignore_ascii_case("rar") {
            self.readable.lock().unwrap().insert(path.clone());
        }
        Some(path)
    }

    fn collect(
        &self,
        path: &Path,
        depth: usize,
        visited: &mut usize,
        result: &mut ImportSelection,
    ) {
        if *visited >= 1000 {
            result.limited = true;
            return;
        }
        *visited += 1;
        let Ok(metadata) = fs::symlink_metadata(path) else {
            return;
        };
        if metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return;
        }
        if metadata.is_file() {
            if depth != 0
                && path
                    .extension()
                    .is_some_and(|e| e.eq_ignore_ascii_case("rar"))
            {
                return;
            }
            if let Some(file) = self.grant_regular(path, MATERIAL) {
                result.materials.push(file);
            }
        } else if metadata.is_dir() {
            if depth > 8 {
                result.limited = true;
                return;
            }
            let Ok(_pins) = pin_directory(path) else {
                return;
            };
            if let Ok(entries) = fs::read_dir(path) {
                for child in entries.flatten() {
                    if *visited >= 1000 {
                        result.limited = true;
                        break;
                    }
                    self.collect(&child.path(), depth + 1, visited, result);
                }
            }
        }
    }

    fn import_paths(&self, paths: Vec<PathBuf>) -> ImportSelection {
        let mut result = ImportSelection::default();
        let mut visited = 0;
        for path in paths {
            if visited >= 1000 {
                result.limited = true;
                break;
            }
            // Pin ancestors before inspecting even the root of a dropped selection.
            if let Ok(_pins) = pin_directory(path.parent().unwrap_or(&path)) {
                self.collect(&path, 0, &mut visited, &mut result);
            }
        }
        result
    }
    pub fn drop_files(&self, paths: Vec<PathBuf>, x: f64, y: f64) -> DroppedFiles {
        let explicit_zip = paths
            .first()
            .filter(|p| paths.len() == 1 && is_zip(p))
            .map(|p| key(p));
        let selection = self.import_paths(paths);
        DroppedFiles {
            backup: selection
                .materials
                .first()
                .filter(|p| Some(key(p)) == explicit_zip)
                .cloned(),
            selection,
            x,
            y,
        }
    }
}

fn dialog(
    window: &WebviewWindow,
    extensions: &[&str],
    multiple: bool,
    suggested: Option<&str>,
) -> Result<Vec<PathBuf>, String> {
    let save = suggested.is_some();
    let label = extensions
        .iter()
        .map(|e| format!("*.{e}"))
        .collect::<Vec<_>>()
        .join(";");
    let filter = wide(format!("{label}\0{label}\0"));
    let mut names = vec![0u16; 65536];
    let default_ext = wide(extensions[0]);
    if let Some(suggested) = suggested {
        let initial = wide(suggested);
        names[..initial.len()].copy_from_slice(&initial);
    }
    let mut options = OPENFILENAMEW::default();
    options.lStructSize = size_of::<OPENFILENAMEW>() as u32;
    options.hwndOwner = window.hwnd().map_err(|e| e.to_string())?.0.cast();
    options.lpstrFilter = filter.as_ptr();
    options.lpstrFile = names.as_mut_ptr();
    options.nMaxFile = names.len() as u32;
    options.lpstrDefExt = default_ext.as_ptr();
    options.Flags = OFN_EXPLORER
        | OFN_NOCHANGEDIR
        | OFN_PATHMUSTEXIST
        | if save {
            OFN_OVERWRITEPROMPT
        } else {
            OFN_FILEMUSTEXIST
        }
        | if multiple { OFN_ALLOWMULTISELECT } else { 0 };
    unsafe {
        if (if save {
            GetSaveFileNameW(&mut options)
        } else {
            GetOpenFileNameW(&mut options)
        }) == 0
        {
            let error = CommDlgExtendedError();
            return if error == 0 {
                Ok(vec![])
            } else {
                Err(format!("文件对话框失败（{error}）"))
            };
        }
    }
    let mut parts = names
        .split(|&c| c == 0)
        .take_while(|s| !s.is_empty())
        .map(|s| PathBuf::from(OsString::from_wide(s)));
    let first = parts.next().ok_or("未选择文件")?;
    let others: Vec<_> = parts.map(|p| first.join(p)).collect();
    Ok(if others.is_empty() {
        vec![first]
    } else {
        others
    })
}

#[tauri::command]
pub fn pick_import_files(
    window: WebviewWindow,
    grants: State<Selection>,
    folder: Option<bool>,
) -> Result<ImportSelection, String> {
    let paths = if folder == Some(true) {
        folder_dialog(&window, "选择材料文件夹")?
            .into_iter()
            .collect()
    } else {
        dialog(&window, MATERIAL, true, None)?
    };
    Ok(grants.import_paths(paths))
}
#[tauri::command]
pub fn pick_theme_image(
    window: WebviewWindow,
    grants: State<Selection>,
) -> Result<Option<PathBuf>, String> {
    Ok(grants
        .grant(dialog(&window, IMAGE, false, None)?, IMAGE)
        .pop())
}

// Only the native dialog and OS drop handler can issue a read grant.
#[tauri::command]
pub async fn read_selected_file(
    path: PathBuf,
    grants: State<'_, Selection>,
    backup: Option<bool>,
) -> Result<Response, String> {
    if !grants.readable.lock().unwrap().remove(&path) {
        return Err("请重新选择或拖入该文件".into());
    }
    let _pins = pin_directory(path.parent().ok_or("文件路径无效")?).map_err(|e| e.to_string())?;
    let (limit, hint) = if is_zip(&path) && backup == Some(true) {
        (512 * 1024 * 1024, "备份包上限为 512 MiB")
    } else if is_zip(&path) {
        (128 * 1024 * 1024, "材料 ZIP 上限为 128 MiB")
    } else {
        (32 * 1024 * 1024, "单份材料上限为 32 MiB")
    };
    let file = read_regular(&path)?;
    if file.metadata().map_err(|e| e.to_string())?.len() > limit {
        return Err(hint.into());
    }
    let mut data = Vec::new();
    file.take(limit + 1)
        .read_to_end(&mut data)
        .map_err(|e| e.to_string())?;
    if data.len() as u64 > limit {
        return Err(hint.into());
    }
    Ok(Response::new(data))
}

fn stage_file(destination: &Path, data: &[u8]) -> io::Result<PathBuf> {
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    let (stage, mut file) = loop {
        let id = SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let stage =
            destination.with_file_name(format!(".reimburse-{}-{id}.tmp", std::process::id()));
        match File::create_new(&stage) {
            Ok(f) => break (stage, f),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    };
    let written = file.write_all(data).and_then(|()| file.sync_all());
    drop(file);
    if let Err(e) = written {
        let _ = fs::remove_file(stage);
        return Err(e);
    }
    Ok(stage)
}

fn save_atomic(destination: &Path, data: &[u8]) -> io::Result<()> {
    let stage = stage_file(destination, data)?;
    let result = fs::rename(&stage, destination);
    if result.is_err() {
        let _ = fs::remove_file(stage);
    }
    result
}

// Keep each directory open without delete sharing while resolving a child by name.
// OPEN_REPARSE_POINT also makes a junction visible in the metadata of that exact handle.
fn pin_directory(path: &Path) -> io::Result<Vec<File>> {
    if !path.is_absolute() {
        return Err(io::Error::other("请选择绝对目录"));
    }
    let mut pins = Vec::new();
    let ancestors: Vec<_> = path.ancestors().collect();
    for dir in ancestors.into_iter().rev() {
        let handle = OpenOptions::new()
            .access_mode(FILE_READ_ATTRIBUTES)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
            .open(dir)?;
        let metadata = handle.metadata()?;
        if !metadata.is_dir() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(io::Error::other("目录已重定向或不可用，请重新选择"));
        }
        pins.push(handle);
    }
    Ok(pins)
}

fn check_export_dir(path: &Path, protected: &[&Path]) -> Result<Vec<File>, String> {
    let pins = pin_directory(path).map_err(|e| e.to_string())?;
    let resolved = key(&canonical(path)?);
    if resolved != key(path) || protected.iter().any(|p| resolved.starts_with(key(p))) {
        return Err("请选择程序和工作区数据目录以外的目录".into());
    }
    Ok(pins)
}

fn export_from_preference(
    dir: &Path,
    protected: &[&Path],
    bytes: &[u8],
) -> Result<PathBuf, String> {
    let _pins = check_export_dir(dir, protected)?;
    let first = dir.join("报销材料.zip");
    let stage = stage_file(&first, bytes).map_err(|e| e.to_string())?;
    let mut destination = first;
    let mut suffix = 1u64;
    loop {
        // Same directory and no MOVEFILE_REPLACE_EXISTING: concurrent exports cannot overwrite.
        if unsafe { MoveFileExW(wide(&stage).as_ptr(), wide(&destination).as_ptr(), 0) } != 0 {
            return Ok(destination);
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::AlreadyExists {
            let _ = fs::remove_file(&stage);
            return Err(error.to_string());
        }
        destination = dir.join(format!("报销材料-{suffix}.zip"));
        suffix += 1;
    }
}

fn registry_path(state: &Desktop) -> String {
    format!(
        r"Software\ReimburseDesk\Workspaces\{}",
        state.info.workspace_id
    )
}

fn valid_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn preview_extension(bytes: &[u8]) -> Option<&'static str> {
    if bytes.starts_with(b"%PDF-") {
        Some("pdf")
    } else if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        Some("png")
    } else if bytes.starts_with(b"\xff\xd8\xff") {
        Some("jpg")
    } else if bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a") {
        Some("gif")
    } else if bytes.starts_with(b"RIFF") && bytes.get(8..12) == Some(b"WEBP") {
        Some("webp")
    } else if bytes.starts_with(b"II*\0") || bytes.starts_with(b"MM\0*") {
        Some("tif")
    } else if bytes.starts_with(b"BM") {
        Some("bmp")
    } else {
        None
    }
}

fn read_regular(path: &Path) -> Result<File, String> {
    let f = OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|e| e.to_string())?;
    let metadata = f.metadata().map_err(|e| e.to_string())?;
    if !metadata.is_file() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err("文件已移动或发生重定向".into());
    }
    Ok(f)
}

fn open_preview(
    window: &WebviewWindow,
    root: &Path,
    area: &str,
    digest: &str,
) -> Result<(), String> {
    if !valid_hex(digest, 64) {
        return Err("文件标识无效".into());
    }
    let shard = root.join(area).join(&digest[..2]);
    let _source_dirs = pin_directory(&shard).map_err(|e| format!("无法读取材料目录：{e}"))?;
    let original = read_regular(&shard.join(digest))?;
    let mut data = Vec::new();
    // The original upload limit is 32 MiB; leave room for annotated PDF copies.
    original
        .take(64 * 1024 * 1024 + 1)
        .read_to_end(&mut data)
        .map_err(|e| e.to_string())?;
    if data.len() > 64 * 1024 * 1024 || format!("{:x}", Sha256::digest(&data)) != digest {
        return Err("文件完整性校验失败".into());
    }
    let ext = preview_extension(&data).ok_or("此格式不支持打开预览")?;
    if area == "derived" && ext != "pdf" {
        return Err("事由副本格式无效".into());
    }
    if area.starts_with("upright-cache/") && ext != "png" {
        return Err("回正副本格式无效".into());
    }
    let cache = root.join("preview-cache");
    match fs::create_dir(&cache) {
        Ok(()) => (),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.to_string()),
    }
    let _cache_dirs = pin_directory(&cache).map_err(|e| e.to_string())?;
    let path = cache.join(format!("{digest}.{ext}"));
    if !path.exists() {
        let stage = stage_file(&path, &data).map_err(|e| e.to_string())?;
        if unsafe { MoveFileExW(wide(&stage).as_ptr(), wide(&path).as_ptr(), 0) } == 0 {
            let error = io::Error::last_os_error();
            let _ = fs::remove_file(stage);
            if error.kind() != io::ErrorKind::AlreadyExists {
                return Err(error.to_string());
            }
        }
    }
    let mut pinned = read_regular(&path)?;
    if pinned.metadata().map_err(|e| e.to_string())?.len() != data.len() as u64 {
        return Err("预览缓存完整性校验失败".into());
    }
    let mut hash = Sha256::new();
    io::copy(&mut pinned, &mut hash).map_err(|e| e.to_string())?;
    if format!("{:x}", hash.finalize()) != digest {
        return Err("预览缓存完整性校验失败".into());
    }
    let owner = window.hwnd().map_err(|e| e.to_string())?.0.cast();
    let result = unsafe {
        ShellExecuteW(
            owner,
            wide("open").as_ptr(),
            wide(&path).as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    } as isize;
    match result {
        31 | 27 => Err("没有可打开此格式的默认应用，请在 Windows 中设置默认应用".into()),
        n if n <= 32 => Err(format!("无法打开文件（系统错误 {n}）")),
        _ => Ok(()),
    }
}

#[tauri::command]
pub async fn open_original_file(
    window: WebviewWindow,
    state: State<'_, Desktop>,
    digest: String,
) -> Result<(), String> {
    open_preview(&window, &state.info.data_dir, "originals", &digest)
}

#[tauri::command]
pub async fn open_upright_file(
    window: WebviewWindow,
    state: State<'_, Desktop>,
    digest: String,
    copy_hash: String,
    rotation_version: u64,
) -> Result<(), String> {
    if !valid_hex(&digest, 64) || !valid_hex(&copy_hash, 64) {
        return Err("材料或副本标识无效".into());
    }
    let path = format!(
        "/api/files/{digest}/upright?copy_hash={copy_hash}&rotation_version={rotation_version}"
    );
    crate::sidecar::check_copy(&state.info, &path)?;
    let area = format!("upright-cache/{}/{digest}/blobs", &digest[..2]);
    open_preview(&window, &state.info.data_dir, &area, &copy_hash)
}

#[tauri::command]
pub async fn open_derived_copy(
    window: WebviewWindow,
    state: State<'_, Desktop>,
    expense_id: String,
    digest: String,
    copy_hash: String,
) -> Result<(), String> {
    if !valid_hex(&expense_id, 32) || !valid_hex(&digest, 64) || !valid_hex(&copy_hash, 64) {
        return Err("事项或副本标识无效".into());
    }
    let path =
        format!("/api/expenses/{expense_id}/attachments/{digest}/preview?copy_hash={copy_hash}");
    crate::sidecar::check_copy(&state.info, &path)?;
    open_preview(&window, &state.info.data_dir, "derived", &copy_hash)
}

fn export_preference(state: &Desktop) -> Result<Option<PathBuf>, String> {
    match RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(registry_path(state))
        .and_then(|k| k.get_value::<String, _>("ExportDir"))
    {
        Ok(dir) => Ok(Some(dir.into())),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(format!("读取导出目录失败：{e}")),
    }
}

#[tauri::command]
pub fn get_export_dir(state: State<Desktop>) -> Result<Option<PathBuf>, String> {
    export_preference(&state)
}

#[tauri::command]
pub fn clear_export_dir(state: State<Desktop>) -> Result<(), String> {
    match RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey_with_flags(registry_path(&state), KEY_SET_VALUE)
        .and_then(|k| k.delete_value("ExportDir"))
    {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("清除导出目录失败：{e}")),
    }
}

fn folder_dialog(window: &WebviewWindow, title: &str) -> Result<Option<PathBuf>, String> {
    let title = wide(title);
    let mut display = [0u16; 260];
    let options = BROWSEINFOW {
        hwndOwner: window.hwnd().map_err(|e| e.to_string())?.0.cast(),
        pszDisplayName: display.as_mut_ptr(),
        lpszTitle: title.as_ptr(),
        ulFlags: BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE,
        ..Default::default()
    };
    let mut buffer = vec![0u16; 32768];
    unsafe {
        if CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) < 0 {
            return Err("无法打开目录选择器".into());
        }
        let pidl = SHBrowseForFolderW(&options);
        if pidl.is_null() {
            CoUninitialize();
            return Ok(None);
        }
        let ok = SHGetPathFromIDListEx(
            pidl,
            buffer.as_mut_ptr(),
            buffer.len() as u32,
            GPFIDL_DEFAULT,
        );
        CoTaskMemFree(pidl.cast());
        CoUninitialize();
        if ok == 0 {
            return Err("请选择文件系统目录".into());
        }
    }
    let length = buffer.iter().position(|&c| c == 0).ok_or("目录路径过长")?;
    Ok(Some(PathBuf::from(OsString::from_wide(&buffer[..length]))))
}

#[tauri::command]
pub fn pick_export_dir(
    window: WebviewWindow,
    state: State<Desktop>,
) -> Result<Option<PathBuf>, String> {
    let Some(path) = folder_dialog(&window, "选择报销材料的默认导出目录")? else {
        return Ok(None);
    };
    let _pins = check_export_dir(
        &path,
        &[&state.program_dir, &state.app_dir, &state.info.data_dir],
    )?;
    let key = RegKey::predef(HKEY_CURRENT_USER)
        .create_subkey(registry_path(&state))
        .map_err(|e| e.to_string())?
        .0;
    key.set_value(
        "ExportDir",
        &path.to_str().ok_or("请选择有效 Unicode 路径")?,
    )
    .map_err(|e| e.to_string())?;
    Ok(Some(path))
}

#[tauri::command]
pub fn save_export_file(
    window: WebviewWindow,
    request: Request<'_>,
    grants: State<'_, Selection>,
    state: State<'_, Desktop>,
) -> Result<Option<PathBuf>, String> {
    let phase = request
        .headers()
        .get("X-Export-Phase")
        .and_then(|v| v.to_str().ok());
    let ticket_hdr = request
        .headers()
        .get("X-Export-Ticket")
        .and_then(|v| v.to_str().ok());
    if phase == Some("discard") {
        if let Some(tok) = ticket_hdr {
            grants.discard_export(tok);
        }
        return Ok(None);
    }
    let filename = request
        .headers()
        .get("X-Export-Filename")
        .and_then(|v| v.to_str().ok());
    let backup = filename.is_some_and(|v| {
        v.to_ascii_lowercase().starts_with("backup") && v.to_ascii_lowercase().ends_with(".zip")
    });
    let suggested = filename
        .filter(|s| {
            s.starts_with("backup")
                && s.ends_with(".zip")
                && s.len() < 64
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'.')
        })
        .unwrap_or(if backup {
            "backup.zip"
        } else {
            "报销材料.zip"
        });
    let force_dialog = request
        .headers()
        .get("X-Export-Force-Dialog")
        .and_then(|v| v.to_str().ok())
        == Some("1");
    if phase == Some("pick") {
        if !backup && !force_dialog {
            if let Ok(Some(dir)) = export_preference(&state) {
                if check_export_dir(
                    &dir,
                    &[&state.program_dir, &state.app_dir, &state.info.data_dir],
                )
                .is_ok()
                {
                    let tok = grants.mint_export(ExportTarget::AutoDir(dir));
                    return Ok(Some(PathBuf::from(format!("{EXPORT_TICKET_PREFIX}{tok}"))));
                }
            }
        }
        let Some(path) = dialog(&window, &["zip"], false, Some(suggested))?.pop() else {
            return Ok(None);
        };
        if !path
            .extension()
            .is_some_and(|e| e.eq_ignore_ascii_case("zip"))
        {
            return Err("请选择 .zip 文件".into());
        }
        let tok = grants.mint_export(ExportTarget::ChosenFile(path));
        return Ok(Some(PathBuf::from(format!("{EXPORT_TICKET_PREFIX}{tok}"))));
    }

    let InvokeBody::Raw(bytes) = request.body() else {
        return Err("缺少导出的 ZIP 数据".into());
    };
    if phase == Some("commit") {
        let tok = ticket_hdr.ok_or("缺少导出保存凭据")?;
        let target = grants
            .take_export(tok)
            .ok_or("导出保存授权已失效，请重新导出")?;
        return match target {
            ExportTarget::AutoDir(dir) => match export_from_preference(
                &dir,
                &[&state.program_dir, &state.app_dir, &state.info.data_dir],
                bytes,
            ) {
                Ok(path) => {
                    *grants.last_export.lock().unwrap() = Some(path.clone());
                    Ok(Some(path))
                }
                Err(_) => Ok(Some(PathBuf::from(EXPORT_REPICK_SENTINEL))),
            },
            ExportTarget::ChosenFile(path) => {
                save_atomic(&path, bytes).map_err(|e| format!("保存导出文件失败：{e}"))?;
                let saved = canonical(&path)?;
                *grants.last_export.lock().unwrap() = Some(saved.clone());
                Ok(Some(saved))
            }
        };
    }
    if !backup {
        if let Ok(Some(dir)) = export_preference(&state) {
            if let Ok(path) = export_from_preference(
                &dir,
                &[&state.program_dir, &state.app_dir, &state.info.data_dir],
                bytes,
            ) {
                *grants.last_export.lock().unwrap() = Some(path.clone());
                return Ok(Some(path));
            }
        }
    }
    let Some(path) = dialog(&window, &["zip"], false, Some(suggested))?.pop() else {
        return Ok(None);
    };
    if !path
        .extension()
        .is_some_and(|e| e.eq_ignore_ascii_case("zip"))
    {
        return Err("请选择 .zip 文件".into());
    }
    save_atomic(&path, bytes).map_err(|e| format!("保存导出文件失败：{e}"))?;
    let saved = canonical(&path)?;
    *grants.last_export.lock().unwrap() = Some(saved.clone());
    Ok(Some(saved))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preview_accepts_only_lowercase_digests_and_known_signatures() {
        let digest = "a3".repeat(32);
        assert!(valid_hex(&digest, 64));
        for value in [
            digest.to_uppercase(),
            digest[1..].into(),
            format!("../{digest}"),
        ] {
            assert!(!valid_hex(&value, 64));
        }
        for (data, ext) in [
            (&b"%PDF-1.7"[..], "pdf"),
            (&b"\x89PNG\r\n\x1a\n"[..], "png"),
            (&b"\xff\xd8\xff"[..], "jpg"),
            (&b"GIF89a"[..], "gif"),
            (&b"RIFF1234WEBP"[..], "webp"),
            (&b"II*\0"[..], "tif"),
            (&b"MM\0*"[..], "tif"),
        ] {
            assert_eq!(preview_extension(data), Some(ext));
        }
        assert_eq!(preview_extension(b"RIFF1234WAVE"), None);
        assert_eq!(preview_extension(b"MZfake.pdf"), None);
    }

    #[test]
    fn export_rejects_protected_trees_and_publishes_concurrently_without_overwrite() {
        let root =
            std::env::temp_dir().join(format!("reimburse-export-test-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let program = root.join("program");
        let data = root.join("ledger");
        let output = root.join("ledger-exports");
        for path in [
            program.join("resources"),
            data.join("originals"),
            output.clone(),
        ] {
            fs::create_dir_all(path).unwrap();
        }
        let protected = [program.as_path(), data.as_path()];
        for path in [
            &program,
            &program.join("resources"),
            &data,
            &data.join("originals"),
            &root.join("missing"),
        ] {
            assert!(check_export_dir(path, &protected).is_err());
        }
        let existing = output.join("报销材料.zip");
        fs::write(&existing, b"existing").unwrap();
        std::thread::scope(|scope| {
            let first =
                scope.spawn(|| export_from_preference(&output, &protected, b"first").unwrap());
            let second = export_from_preference(&output, &protected, b"second").unwrap();
            let first = first.join().unwrap();
            assert_ne!(first, second);
            assert_eq!(fs::read(first).unwrap(), b"first");
            assert_eq!(fs::read(second).unwrap(), b"second");
        });
        assert_eq!(fs::read(existing).unwrap(), b"existing");
        assert_eq!(fs::read_dir(&output).unwrap().count(), 3);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_a_single_explicit_zip_is_also_offered_to_backup_settings() {
        let dir = std::env::temp_dir().join(format!("reimburse-drop-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let zip = dir.join("backup.ZIP");
        let png = dir.join("receipt.png");
        File::create_new(&zip).unwrap();
        File::create_new(&png).unwrap();
        let selection = Selection::default();
        let backup = selection.drop_files(vec![zip.clone()], 1.0, 2.0);
        assert_eq!(backup.backup, Some(canonical(&zip).unwrap()));
        assert_eq!(backup.selection.materials, vec![canonical(&zip).unwrap()]);
        let mixed = selection.drop_files(vec![zip.clone(), png.clone()], 1.0, 2.0);
        assert!(mixed.backup.is_none());
        assert_eq!(
            mixed.selection.materials,
            vec![canonical(&zip).unwrap(), canonical(&png).unwrap()]
        );
        fs::remove_file(zip).unwrap();
        fs::remove_file(png).unwrap();
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn folder_grants_stop_at_depth_and_skip_redirects() {
        let dir = std::env::temp_dir().join(format!("reimburse-folder-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let root = dir.join("selected");
        let outside = dir.join("outside");
        fs::create_dir(&root).unwrap();
        fs::create_dir(&outside).unwrap();
        let secret = outside.join("outside.pdf");
        fs::write(&secret, b"fixture").unwrap();
        let link = root.join("link");
        // A junction covers Windows installations without symlink privileges.
        if std::os::windows::fs::symlink_dir(&outside, &link).is_err() {
            let status = std::process::Command::new("cmd.exe")
                .args(["/d", "/c", "mklink", "/J"])
                .arg(&link)
                .arg(&outside)
                .output()
                .unwrap();
            assert!(status.status.success());
        }
        let mut nested = root.clone();
        for _ in 0..8 {
            nested = nested.join("child");
        }
        fs::create_dir_all(nested.join("deep")).unwrap();
        let archive = nested.join("sample.ZIP");
        fs::write(&archive, b"fixture").unwrap();
        fs::write(nested.join("deep").join("deep.pdf"), b"fixture").unwrap();
        fs::write(root.join("notes.txt"), b"fixture").unwrap();
        let selection = Selection::default();
        let result = selection.import_paths(vec![root.clone()]);
        assert_eq!(result.materials, vec![canonical(&archive).unwrap()]);
        assert!(result.limited);
        assert!(!selection
            .readable
            .lock()
            .unwrap()
            .contains(&canonical(&secret).unwrap()));
        let mut count = 999;
        let mut last = ImportSelection::default();
        selection.collect(&root, 0, &mut count, &mut last);
        assert!(last.limited && last.materials.is_empty() && count == 1000);
        fs::remove_dir(&link).unwrap();
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn export_tickets_are_single_use_and_discardable_before_disk_write() {
        let selection = Selection::default();
        let chosen = PathBuf::from(r"C:\Temp\backup-20261205.zip");
        let t1 = selection.mint_export(ExportTarget::ChosenFile(chosen.clone()));
        assert!(selection.discard_export(&t1));
        assert!(selection.take_export(&t1).is_none());
        assert!(selection.last_export.lock().unwrap().is_none());

        let t2 = selection.mint_export(ExportTarget::ChosenFile(chosen.clone()));
        assert_eq!(
            selection.take_export(&t2),
            Some(ExportTarget::ChosenFile(chosen))
        );
        assert!(selection.take_export(&t2).is_none());
    }
}
