use crate::paths::{canonical, wide};
use serde::Serialize;
use std::{
    collections::HashSet,
    ffi::OsString,
    fs::{self, File},
    io::{self, Read, Write},
    mem::size_of,
    os::windows::ffi::OsStringExt,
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

const MATERIAL: &[&str] = &[
    "pdf", "ofd", "xml", "png", "jpg", "jpeg", "webp", "heic", "heif", "bmp", "tif", "tiff", "gif",
    "avif",
];
const IMAGE: &[&str] = &["png", "jpg", "jpeg", "webp"];

#[derive(Clone, Serialize)]
pub struct DroppedFiles {
    materials: Vec<PathBuf>,
    backup: Option<PathBuf>,
    x: f64,
    y: f64,
}

fn is_zip(path: &Path) -> bool {
    path.extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("zip"))
}

#[derive(Default)]
pub struct Selection {
    readable: Mutex<HashSet<PathBuf>>,
    last_export: Mutex<Option<PathBuf>>,
}

impl Selection {
    pub fn can_reveal(&self, path: &Path) -> bool {
        self.last_export.lock().unwrap().as_deref() == Some(path)
    }

    pub fn grant(&self, paths: Vec<PathBuf>, extensions: &[&str]) -> Vec<PathBuf> {
        let mut allowed = self.readable.lock().unwrap();
        paths
            .into_iter()
            .filter_map(|p| canonical(&p).ok())
            .filter(|p| {
                p.is_file()
                    && p.extension()
                        .and_then(|v| v.to_str())
                        .is_some_and(|ext| extensions.iter().any(|e| ext.eq_ignore_ascii_case(e)))
            })
            .inspect(|p| {
                allowed.insert(p.clone());
            })
            .collect()
    }
    pub fn drop_files(&self, paths: Vec<PathBuf>, x: f64, y: f64) -> DroppedFiles {
        if paths.len() == 1 && is_zip(&paths[0]) {
            return DroppedFiles {
                materials: vec![],
                backup: self.grant(paths, &["zip"]).pop(),
                x,
                y,
            };
        }
        DroppedFiles {
            materials: self.grant(paths, MATERIAL),
            backup: None,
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
) -> Result<Vec<PathBuf>, String> {
    Ok(grants.grant(dialog(&window, MATERIAL, true, None)?, MATERIAL))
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
) -> Result<Response, String> {
    let path = canonical(&path)?;
    if !grants.readable.lock().unwrap().remove(&path) {
        return Err("请重新选择或拖入该文件".into());
    }
    let (limit, hint) = if is_zip(&path) {
        (512 * 1024 * 1024, "备份包上限为 512 MiB")
    } else {
        (32 * 1024 * 1024, "单份材料上限为 32 MiB")
    };
    let file = File::open(path).map_err(|e| e.to_string())?;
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

fn save_atomic(destination: &Path, data: &[u8]) -> io::Result<()> {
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
    let result = written.and_then(|()| fs::rename(&stage, destination));
    if result.is_err() {
        let _ = fs::remove_file(stage);
    }
    result
}

#[tauri::command]
pub fn save_export_file(
    window: WebviewWindow,
    request: Request<'_>,
    grants: State<'_, Selection>,
) -> Result<Option<PathBuf>, String> {
    let InvokeBody::Raw(bytes) = request.body() else {
        return Err("缺少导出的 ZIP 数据".into());
    };
    let suggested = request
        .headers()
        .get("X-Export-Filename")
        .and_then(|v| v.to_str().ok())
        .filter(|s| {
            s.starts_with("backup")
                && s.ends_with(".zip")
                && s.len() < 64
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'.')
        })
        .unwrap_or("报销材料.zip");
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
    fn dropped_backup_is_exclusive_to_single_zip() {
        let dir = std::env::temp_dir().join(format!("reimburse-drop-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let zip = dir.join("backup.ZIP");
        let png = dir.join("receipt.png");
        File::create_new(&zip).unwrap();
        File::create_new(&png).unwrap();
        let selection = Selection::default();
        let backup = selection.drop_files(vec![zip.clone()], 1.0, 2.0);
        assert_eq!(backup.backup, Some(canonical(&zip).unwrap()));
        assert!(backup.materials.is_empty());
        let mixed = selection.drop_files(vec![zip.clone(), png.clone()], 1.0, 2.0);
        assert!(mixed.backup.is_none());
        assert_eq!(mixed.materials, vec![canonical(&png).unwrap()]);
        fs::remove_file(zip).unwrap();
        fs::remove_file(png).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
