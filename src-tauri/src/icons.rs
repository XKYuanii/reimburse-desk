use crate::paths::canonical;
use ico::{IconDir, IconDirEntry, IconImage};
use serde::Deserialize;
use std::{
    fs,
    io::{self, Cursor, Read},
    path::Path,
    ptr::null,
    sync::Mutex,
};
use tauri::{image::Image, AppHandle, Manager};
use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::UI::{
    HiDpi::{GetDpiForWindow, GetSystemMetricsForDpi},
    WindowsAndMessaging::{
        CreateIconFromResourceEx, DestroyIcon, FindWindowW, SendMessageW, HICON, ICON_BIG,
        ICON_SMALL, SM_CXICON, SM_CXSMICON, WM_SETICON,
    },
};

const SIZES: [u32; 8] = [256, 128, 64, 48, 32, 24, 20, 16];
pub const TRAY: &str = "main-tray";

fn checked_read(path: &Path, limit: u64) -> Result<Vec<u8>, String> {
    if canonical(path)? != path {
        return Err("图标路径发生重定向".into());
    }
    let mut bytes = Vec::new();
    fs::File::open(path)
        .and_then(|f| f.take(limit + 1).read_to_end(&mut bytes))
        .map_err(|e| format!("读取图标配置失败：{e}"))?;
    if bytes.len() as u64 > limit {
        return Err("图标文件过大".into());
    }
    Ok(bytes)
}

pub fn saved_icon(data: &Path) -> Option<String> {
    #[derive(Deserialize)]
    struct Theme {
        app_icon_asset_id: Option<String>,
    }
    let bytes = checked_read(&data.join("themes/theme.json"), 4 * 1024 * 1024).ok()?;
    serde_json::from_slice::<Theme>(&bytes)
        .ok()?
        .app_icon_asset_id
}

fn valid_id(id: &str) -> bool {
    id.len() == 64
        && id
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn frame(data: &Path, id: Option<&str>, size: u32) -> Result<IconImage, String> {
    let source = SIZES
        .iter()
        .rev()
        .copied()
        .find(|&s| s >= size)
        .ok_or("图标尺寸过大")?;
    let image = if let Some(id) = id {
        if !valid_id(id) {
            return Err("应用图标编号无效".into());
        }
        let bytes = checked_read(
            &data
                .join("themes/icons")
                .join(id)
                .join(format!("{source}.png")),
            512 * 1024,
        )?;
        // Bound dimensions before the PNG decoder allocates pixel storage.
        if bytes.get(16..20) != Some(&source.to_be_bytes())
            || bytes.get(20..24) != Some(&source.to_be_bytes())
        {
            return Err("图标缓存尺寸无效".into());
        }
        IconImage::read_png(bytes.as_slice()).map_err(|e| e.to_string())?
    } else {
        let directory = IconDir::read(Cursor::new(include_bytes!("../icons/icon.ico")))
            .map_err(|e| e.to_string())?;
        directory
            .entries()
            .iter()
            .find(|e| e.width() == source && e.height() == source)
            .ok_or("缺少默认图标帧")?
            .decode()
            .map_err(|e| e.to_string())?
    };
    if size == source {
        return Ok(image);
    }
    Ok(downsample(&image, size))
}

// Area-average in premultiplied alpha for intermediate metrics (e.g. 40px at
// 125%). Transparent border colors must not bleed into the visible pixels.
fn downsample(image: &IconImage, size: u32) -> IconImage {
    let src = image.width();
    let pixels = image.rgba_data();
    let mut out = Vec::with_capacity((size * size * 4) as usize);
    for y in 0..size {
        for x in 0..size {
            let (left, top, right, bottom) = (x * src, y * src, (x + 1) * src, (y + 1) * src);
            let mut sum = [0u64; 4];
            for sy in top / size..bottom.div_ceil(size) {
                let h = bottom.min((sy + 1) * size) - top.max(sy * size);
                for sx in left / size..right.div_ceil(size) {
                    let w = right.min((sx + 1) * size) - left.max(sx * size);
                    let offset = ((sy * src + sx) * 4) as usize;
                    let weight = u64::from(w * h) * u64::from(pixels[offset + 3]);
                    for c in 0..3 {
                        sum[c] += weight * u64::from(pixels[offset + c]);
                    }
                    sum[3] += weight;
                }
            }
            for value in &sum[..3] {
                out.push(((value + sum[3] / 2) / sum[3].max(1)) as u8);
            }
            let area = u64::from(src * src);
            out.push(((sum[3] + area / 2) / area) as u8);
        }
    }
    IconImage::from_rgba_data(size, size, out)
}

// WM_SETICON borrows both handles for as long as the window displays them.
struct OwnedIcon(isize);
impl OwnedIcon {
    fn new(image: IconImage) -> Result<Self, String> {
        let size = image.width() as i32;
        let dib = IconDirEntry::encode_as_bmp(&image).map_err(|e| e.to_string())?;
        let bytes = dib.data();
        let raw = unsafe {
            CreateIconFromResourceEx(
                bytes.as_ptr(),
                bytes.len() as u32,
                1,
                0x30000,
                size,
                size,
                0,
            )
        };
        if raw.is_null() {
            return Err(io::Error::last_os_error().to_string());
        }
        Ok(Self(raw as isize))
    }
}
impl Drop for OwnedIcon {
    fn drop(&mut self) {
        unsafe {
            DestroyIcon(self.0 as HICON);
        }
    }
}

struct Applied {
    id: Option<String>,
    sizes: [u32; 3],
    handles: [OwnedIcon; 2],
    tray_pending: bool,
}
#[derive(Default)]
pub struct WindowIcons(Mutex<Option<Applied>>);

impl WindowIcons {
    pub fn refresh(&self, app: &AppHandle, data: &Path) -> Result<(), String> {
        let id = self
            .0
            .lock()
            .unwrap()
            .as_ref()
            .map(|state| state.id.clone());
        if let Some(id) = id {
            self.apply(app, data, id.as_deref())?;
        }
        Ok(())
    }

    pub fn apply(&self, app: &AppHandle, data: &Path, id: Option<&str>) -> Result<(), String> {
        let metrics = Metrics::current(app)?;
        if self
            .0
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|s| s.id.as_deref() == id && s.sizes == metrics.sizes && !s.tray_pending)
        {
            return Ok(());
        }
        let icons = metrics.prepare(data, id)?;
        let result = app
            .tray_by_id(TRAY)
            .ok_or("找不到托盘图标")?
            .set_icon(Some(icons.tray.clone()));
        // Explorer can be absent during login or a shell restart. The window
        // still updates. Focus/DPI events retry delivery once the tray exists.
        let pending = match result {
            Ok(_) => false,
            Err(_) if !metrics.has_taskbar => true,
            Err(e) => return Err(e.to_string()),
        };
        self.install_window(icons, pending);
        Ok(())
    }

    pub fn install_window(&self, mut icons: Prepared, tray_pending: bool) {
        unsafe {
            SendMessageW(
                icons.hwnd,
                WM_SETICON,
                ICON_BIG as usize,
                icons.applied.handles[0].0,
            );
            SendMessageW(
                icons.hwnd,
                WM_SETICON,
                ICON_SMALL as usize,
                icons.applied.handles[1].0,
            );
        }
        icons.applied.tray_pending = tray_pending;
        *self.0.lock().unwrap() = Some(icons.applied);
    }
}

pub struct Prepared {
    hwnd: HWND,
    pub tray: Image<'static>,
    applied: Applied,
}

pub struct Metrics {
    hwnd: HWND,
    sizes: [u32; 3],
    has_taskbar: bool,
}

impl Metrics {
    pub fn current(app: &AppHandle) -> Result<Self, String> {
        let hwnd = app
            .get_webview_window("main")
            .ok_or("找不到主窗口")?
            .hwnd()
            .map_err(|e| e.to_string())?
            .0;
        let taskbar = unsafe { FindWindowW(windows_sys::core::w!("Shell_TrayWnd"), null()) };
        let sizes = unsafe {
            let dpi = GetDpiForWindow(hwnd);
            let tray_dpi = GetDpiForWindow(taskbar);
            [
                GetSystemMetricsForDpi(SM_CXICON, dpi),
                GetSystemMetricsForDpi(SM_CXSMICON, dpi),
                GetSystemMetricsForDpi(SM_CXSMICON, if tray_dpi == 0 { dpi } else { tray_dpi }),
            ]
        };
        if sizes.iter().any(|s| !(1..=256).contains(s)) {
            return Err("无法确定系统图标尺寸".into());
        }
        let sizes = sizes.map(|s| s as u32);
        Ok(Self {
            hwnd,
            sizes,
            has_taskbar: !taskbar.is_null(),
        })
    }

    pub fn prepare(&self, data: &Path, id: Option<&str>) -> Result<Prepared, String> {
        let sizes = self.sizes;
        let big = OwnedIcon::new(frame(data, id, sizes[0])?)?;
        let small = OwnedIcon::new(frame(data, id, sizes[1])?)?;
        let tray = frame(data, id, sizes[2])?;
        Ok(Prepared {
            hwnd: self.hwnd,
            tray: Image::new_owned(tray.rgba_data().to_vec(), sizes[2], sizes[2]),
            applied: Applied {
                id: id.map(str::to_owned),
                sizes,
                handles: [big, small],
                tray_pending: false,
            },
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn intermediate_dpi_samples_the_next_larger_frame() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"));
        let expected = IconDir::read(Cursor::new(include_bytes!("../icons/icon.ico"))).unwrap();
        for (size, source) in [
            (16, 16),
            (20, 20),
            (24, 24),
            (40, 48),
            (48, 48),
            (56, 64),
            (64, 64),
            (96, 128),
        ] {
            let exact = expected
                .entries()
                .iter()
                .find(|e| e.width() == source)
                .unwrap()
                .decode()
                .unwrap();
            let actual = frame(root, None, size).unwrap();
            assert_eq!((actual.width(), actual.height()), (size, size));
            assert_eq!(actual.rgba_data(), downsample(&exact, size).rgba_data());
        }
        assert!(frame(root, Some("../theme.json"), 32).is_err());
    }
}
