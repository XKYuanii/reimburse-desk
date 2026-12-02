use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    env,
    ffi::OsStr,
    fs, io,
    os::windows::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::{Path, PathBuf},
    ptr::null_mut,
};
use windows_sys::Win32::Storage::FileSystem::{
    GetVolumeInformationW, GetVolumePathNameW, FILE_ADD_FILE, FILE_ADD_SUBDIRECTORY,
    FILE_FLAG_BACKUP_SEMANTICS,
};
use windows_sys::Win32::System::SystemServices::{FILE_PERSISTENT_ACLS, FILE_SUPPORTS_HARD_LINKS};

pub fn wide(s: impl AsRef<OsStr>) -> Vec<u16> {
    s.as_ref().encode_wide().chain([0]).collect()
}

pub fn canonical(path: &Path) -> Result<PathBuf, String> {
    let path = std::path::absolute(path).map_err(|e| e.to_string())?;
    match fs::canonicalize(&path) {
        Ok(existing) => {
            let text = existing.to_str().ok_or("请选择有效 Unicode 路径")?;
            if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
                return Ok(PathBuf::from(format!(r"\\{unc}")));
            }
            let clean = text.strip_prefix(r"\\?\").unwrap_or(text);
            if !Path::new(clean).is_absolute() {
                return Err("请选择盘符或网络共享下的数据目录".into());
            }
            Ok(clean.into())
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound && fs::symlink_metadata(&path).is_err() => {
            let name = path.file_name().ok_or("路径无效")?;
            Ok(canonical(path.parent().ok_or("找不到数据盘")?)?.join(name))
        }
        Err(e) => Err(format!("无法解析目录 {}：{e}", path.display())),
    }
}

pub(crate) fn key(path: &Path) -> PathBuf {
    PathBuf::from(path.to_string_lossy().to_lowercase())
}
fn overlaps(a: &Path, b: &Path) -> bool {
    let (a, b) = (key(a), key(b));
    a.starts_with(&b) || b.starts_with(&a)
}

pub fn workspace_id(path: &Path) -> String {
    format!(
        "{:x}",
        Sha256::digest(path.to_string_lossy().to_lowercase().as_bytes())
    )[..16]
        .to_owned()
}

pub struct Paths {
    pub data: PathBuf,
    pub portable: bool,
    pub custom: bool,
    pub workspace: String,
}

impl Paths {
    pub fn resolve(exe: &Path, app: &Path) -> Result<Self, String> {
        let folder = canonical(exe.parent().ok_or("启动器路径无效")?)?;
        let supplied =
            env::var_os("REIMBURSE_DATA").filter(|s| !s.to_string_lossy().trim().is_empty());
        let local = env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())
            .map(|path| path.join("报销台/data"));
        Self::select(
            &folder,
            app,
            supplied.as_deref().map(Path::new),
            local.as_deref(),
            writable_directory,
        )
    }

    fn select(
        folder: &Path,
        app: &Path,
        supplied: Option<&Path>,
        local: Option<&Path>,
        writable: impl Fn(&Path) -> io::Result<bool>,
    ) -> Result<Self, String> {
        let sibling = folder.join("data");
        let default = || -> Result<PathBuf, String> {
            if key(&canonical(&sibling)?) != key(&sibling) {
                return Err("同级 data 目录发生重定向".into());
            }
            check_volume(folder)?;
            let can_write =
                |path: &Path| writable(path).map_err(|e| format!("检查目录权限失败：{e}"));
            if can_write(folder)? && (!sibling.exists() || can_write(&sibling)?) {
                Ok(sibling.clone())
            } else {
                canonical(local.ok_or("无法定位用户 LOCALAPPDATA 目录")?)
            }
        };
        let data = if let Some(path) = supplied {
            canonical(path)?
        } else {
            default()?
        };
        if key(&data) != key(&sibling) && overlaps(&data, &folder) {
            return Err("请选择发布目录外的工作区，或使用同级 data 便携目录".into());
        }
        for protected in ["frontend/public", "frontend/src", "frontend/dist"] {
            if overlaps(&data, &canonical(&app.join(protected))?) {
                return Err("数据目录不能与前端源码或静态资源目录重叠".into());
            }
        }
        for base in [folder.to_owned(), folder.join("resources"), app.to_owned()] {
            for name in ["app", "runtime", "fonts"] {
                if overlaps(&data, &canonical(&base.join(name))?) {
                    return Err("数据目录不能与发布目录中的程序资源重叠".into());
                }
            }
        }
        check_volume(&data)?;
        let portable = key(&data) == key(&sibling);
        // An explicit unrelated workspace never probes or creates the default directory.
        let matches_local = local
            .and_then(|p| canonical(p).ok())
            .is_some_and(|p| key(&p) == key(&data));
        let custom = supplied.is_some()
            && !((portable || matches_local) && default().is_ok_and(|p| key(&p) == key(&data)));
        fs::create_dir_all(&data)
            .map_err(|e| format!("无法创建数据目录 {}：{e}", data.display()))?;
        Ok(Self {
            workspace: workspace_id(&data),
            custom,
            portable,
            data,
        })
    }
}

fn writable_directory(path: &Path) -> io::Result<bool> {
    match fs::OpenOptions::new()
        .access_mode(FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)
    {
        Ok(_) => Ok(true),
        Err(e) if matches!(e.raw_os_error(), Some(5 | 19)) => Ok(false),
        Err(e) => Err(e),
    }
}

fn check_volume(path: &Path) -> Result<(), String> {
    let existing = path
        .ancestors()
        .find(|p| p.exists())
        .ok_or("找不到数据盘")?;
    let mut volume = vec![0u16; 32768];
    let mut flags = 0;
    let mut fs_name = [0u16; 64];
    let ok = unsafe {
        GetVolumePathNameW(
            wide(existing).as_ptr(),
            volume.as_mut_ptr(),
            volume.len() as u32,
        ) != 0
            && GetVolumeInformationW(
                volume.as_ptr(),
                null_mut(),
                0,
                null_mut(),
                null_mut(),
                &mut flags,
                fs_name.as_mut_ptr(),
                fs_name.len() as u32,
            ) != 0
    };
    let required = FILE_PERSISTENT_ACLS | FILE_SUPPORTS_HARD_LINKS;
    if ok && fs_name.starts_with(&wide("NTFS")) && flags & required == required {
        Ok(())
    } else {
        Err("无法使用该数据卷。请选择支持持久 ACL 与硬链接的 NTFS 磁盘。".into())
    }
}

fn default_port() -> u16 {
    8000
}
#[derive(Deserialize)]
#[serde(default)]
pub struct Network {
    pub port: u16,
    pub listen_lan: bool,
}
impl Default for Network {
    fn default() -> Self {
        Self {
            port: default_port(),
            listen_lan: false,
        }
    }
}

pub fn network(data: &Path) -> Result<Network, String> {
    #[derive(Default, Deserialize)]
    struct Settings {
        #[serde(default)]
        desktop: Network,
    }
    match fs::read(data.join("settings.json")) {
        Ok(bytes) => {
            let cfg: Settings =
                serde_json::from_slice(&bytes).map_err(|_| "settings.json 的网络配置无效")?;
            if cfg.desktop.port == 0 {
                return Err("端口必须在 1 到 65535 之间".into());
            }
            Ok(cfg.desktop)
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(Network::default()),
        Err(e) => Err(format!("读取 settings.json 失败：{e}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn workspace_boundaries_use_components_and_case() {
        let data = Path::new(r"C:\Ledger");
        assert!(overlaps(data, Path::new(r"c:\LEDGER\private")));
        assert!(!overlaps(data, Path::new(r"C:\LedgerOther")));
        assert_eq!(workspace_id(data), workspace_id(Path::new(r"c:\ledger")));
    }

    #[test]
    fn default_follows_write_access_and_override_has_priority() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("paths-test-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let folder = root.join("install");
        fs::create_dir(&folder).unwrap();
        let local = root.join("user/报销台/data");
        let select = |override_path, writable| {
            Paths::select(
                &folder,
                &folder.join("app"),
                override_path,
                Some(&local),
                |_| Ok(writable),
            )
        };
        let normal = select(None, true).unwrap();
        assert_eq!(normal.data, folder.join("data"));
        assert!(normal.data.is_dir() && normal.portable && !normal.custom);
        let fallback = select(None, false).unwrap();
        assert_eq!(fallback.data, local);
        assert!(local.is_dir() && !fallback.portable && !fallback.custom);
        assert!(!select(Some(&local), false).unwrap().custom);
        assert!(select(Some(&local), true).unwrap().custom);
        let outside = root.join("other");
        assert!(select(Some(&outside), false).unwrap().custom);
        let protected = folder.join("resources/app/private");
        assert!(select(Some(&protected), true).is_err() && !protected.exists());
        fs::remove_dir_all(root).unwrap();
    }
}
