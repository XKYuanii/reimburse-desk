use crate::paths::{wide, Network, Paths};
use std::{
    collections::BTreeMap,
    env,
    ffi::OsString,
    io::{self, Read, Write},
    mem::size_of,
    net::{Ipv4Addr, SocketAddr, TcpStream},
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::{HANDLE, WAIT_OBJECT_0},
    Security::Cryptography::{BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG},
    System::{JobObjects::*, Threading::*},
};

pub fn resource_paths(exe: &Path) -> Result<(PathBuf, PathBuf), String> {
    if cfg!(debug_assertions) {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        return Ok((repo.to_owned(), repo.join(".venv/Scripts/pythonw.exe")));
    }
    let dir = exe.parent().ok_or("无法定位启动器目录")?;
    for root in [dir.to_owned(), dir.join("resources")] {
        let app = root.join("app");
        let python = root.join("runtime/pythonw.exe");
        if python.is_file()
            && app.join("backend/sidecar.py").is_file()
            && root.join("fonts/NotoSansSC.ttf").is_file()
        {
            return Ok((app, python));
        }
    }
    Err(format!(
        "{} 及其 resources 子目录中均未找到完整侧车、应用及字体",
        dir.display()
    ))
}

pub fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
}

pub struct Engine {
    _job: OwnedHandle,
    process: OwnedHandle,
    stop: OwnedHandle,
    ready: OwnedHandle,
    instance_token: String,
}

impl Drop for Engine {
    fn drop(&mut self) {
        unsafe {
            SetEvent(self.stop.as_raw_handle());
            WaitForSingleObject(self.process.as_raw_handle(), 5500);
        }
        // Dropping the last job handle terminates any remaining descendants.
    }
}

fn new_instance_token() -> io::Result<String> {
    let mut bytes = [0u8; 16];
    let status = unsafe {
        BCryptGenRandom(
            null_mut(),
            bytes.as_mut_ptr(),
            bytes.len() as u32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    };
    if status != 0 {
        return Err(io::Error::other("无法生成侧车实例标识"));
    }
    Ok(format!("{:032x}", u128::from_le_bytes(bytes)))
}

fn environment(
    paths: &Paths,
    exe: &Path,
    app: &Path,
    stop: &str,
    ready: &str,
    instance_token: &str,
) -> Vec<u16> {
    let mut vars: BTreeMap<String, OsString> = env::vars_os()
        .map(|(k, v)| (k.to_string_lossy().to_uppercase(), v))
        .collect();
    vars.remove("PYTHONHOME");
    vars.remove("PYTHONPATH");
    vars.insert("PYTHONNOUSERSITE".into(), "1".into());
    vars.insert(
        "REIMBURSE_PACKAGED".into(),
        if cfg!(debug_assertions) { "0" } else { "1" }.into(),
    );
    vars.insert("REIMBURSE_TAURI".into(), "1".into());
    vars.insert("REIMBURSE_EXE".into(), exe.into());
    if !cfg!(debug_assertions) {
        vars.entry("REIMBURSE_FONT".into())
            .or_insert_with(|| app.with_file_name("fonts").join("NotoSansSC.ttf").into());
    }
    vars.insert("REIMBURSE_DATA".into(), paths.data.clone().into());
    vars.insert("REIMBURSE_STOP_EVENT".into(), stop.into());
    vars.insert("REIMBURSE_READY_EVENT".into(), ready.into());
    vars.insert("REIMBURSE_INSTANCE_TOKEN".into(), instance_token.into());
    let mut block = Vec::new();
    for (key, value) in vars {
        let mut entry = OsString::from(key + "=");
        entry.push(value);
        block.extend(wide(entry));
    }
    block.push(0);
    block
}

impl Engine {
    fn spawn(
        paths: &Paths,
        exe: &Path,
        app: &Path,
        python: &Path,
        net: &Network,
    ) -> io::Result<Self> {
        let instance_token = new_instance_token()?;
        let stop_name = format!(
            r"Local\Reimburse.Stop.{}.{}",
            paths.workspace,
            std::process::id()
        );
        let ready_name = format!(
            r"Local\Reimburse.Ready.{}.{}",
            paths.workspace,
            std::process::id()
        );
        let mut command = wide(format!(
            "\"{}\" -B {}-m backend.sidecar --port {}{}",
            python.display(),
            if cfg!(debug_assertions) { "" } else { "-I " },
            net.port,
            if net.listen_lan { " --listen-lan" } else { "" }
        ));
        let env = environment(paths, exe, app, &stop_name, &ready_name, &instance_token);
        unsafe {
            let stop = owned(CreateEventW(null(), 1, 0, wide(&stop_name).as_ptr()))?;
            let ready = owned(CreateEventW(null(), 0, 0, wide(&ready_name).as_ptr()))?;
            let job = owned(CreateJobObjectW(null(), null()))?;
            let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                job.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                (&limits as *const _ as *const u8).cast(),
                size_of_val(&limits) as u32,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }

            // Atomic assignment at CreateProcess time also covers a shell crash during startup.
            let mut size = 0usize;
            InitializeProcThreadAttributeList(null_mut(), 1, 0, &mut size);
            if size == 0 {
                return Err(io::Error::last_os_error());
            }
            let mut storage = vec![0usize; size.div_ceil(size_of::<usize>())];
            let list = storage.as_mut_ptr().cast();
            if InitializeProcThreadAttributeList(list, 1, 0, &mut size) == 0 {
                return Err(io::Error::last_os_error());
            }
            let h = job.as_raw_handle();
            let mut info = STARTUPINFOEXW::default();
            info.StartupInfo.cb = size_of::<STARTUPINFOEXW>() as u32;
            info.lpAttributeList = list;
            let mut child = PROCESS_INFORMATION::default();
            let ok = UpdateProcThreadAttribute(
                list,
                0,
                PROC_THREAD_ATTRIBUTE_JOB_LIST as usize,
                (&h as *const HANDLE).cast(),
                size_of::<HANDLE>(),
                null_mut(),
                null(),
            ) != 0
                && CreateProcessW(
                    wide(python).as_ptr(),
                    command.as_mut_ptr(),
                    null(),
                    null(),
                    0,
                    CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT,
                    env.as_ptr().cast(),
                    wide(app).as_ptr(),
                    &info.StartupInfo,
                    &mut child,
                ) != 0;
            let err = io::Error::last_os_error();
            DeleteProcThreadAttributeList(list);
            if !ok {
                return Err(err);
            }
            drop(owned(child.hThread)?);
            Ok(Self {
                _job: job,
                stop,
                ready,
                process: owned(child.hProcess)?,
                instance_token,
            })
        }
    }
}

fn dev_port(value: &str) -> Result<u16, String> {
    let value = value.trim_end_matches('/');
    ["http://127.0.0.1:", "http://localhost:"]
        .iter()
        .find_map(|base| value.strip_prefix(base))
        .and_then(|p| p.parse().ok())
        .filter(|&p| p != 0)
        .ok_or_else(|| "REIMBURSE_DEV_BACKEND 必须是带端口的本机 HTTP 回环地址".into())
}

fn health_token(body: &[u8], workspace: &str, expected: Option<&str>) -> Option<String> {
    let v: serde_json::Value = serde_json::from_slice(body).ok()?;
    let token = v["instance_token"].as_str()?;
    (v["service"] == "reimburse-desk"
        && v["app"] == "reimburse-desk"
        && v["workspace_id"] == workspace
        && !token.is_empty()
        && token.bytes().all(|b| b.is_ascii_graphic())
        && expected.is_none_or(|id| token == id))
    .then(|| token.to_owned())
}

fn local_request(
    stream: &mut TcpStream,
    port: u16,
    request: &str,
    workspace: &str,
    instance: Option<&str>,
    timeout: Duration,
) -> io::Result<Vec<u8>> {
    let deadline = Instant::now() + timeout;
    stream.set_write_timeout(Some(timeout))?;
    write!(
        stream,
        "{request} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nX-Reimburse-Workspace: {workspace}\r\n"
    )?;
    if let Some(token) = instance {
        write!(stream, "X-Reimburse-Instance: {token}\r\n")?;
    }
    stream.write_all(b"Connection: close\r\n\r\n")?;
    let mut reply = Vec::new();
    let mut buf = [0u8; 2048];
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        stream.set_read_timeout(Some(remaining))?;
        let count = stream.read(&mut buf)?;
        if count == 0 {
            break;
        }
        if reply.len() + count > 16384 {
            return Err(io::ErrorKind::InvalidData.into());
        }
        reply.extend_from_slice(&buf[..count]);
    }
    Ok(reply)
}

pub(super) fn check_copy(info: &crate::RuntimeInfo, path: &str) -> Result<(), String> {
    let port = dev_port(&info.backend_url)?;
    let timeout = Duration::from_secs(3);
    let mut stream =
        TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, port)), timeout)
            .map_err(|_| "无法连接本地服务")?;
    let reply = local_request(
        &mut stream,
        port,
        &format!("HEAD {path}"),
        &info.workspace_id,
        Some(&info.instance_token),
        timeout,
    )
    .map_err(|_| "无法核对材料副本")?;
    if reply.starts_with(b"HTTP/1.1 204 ") || reply.starts_with(b"HTTP/1.0 204 ") {
        Ok(())
    } else {
        Err("材料副本已变更或不可用，请刷新预览".into())
    }
}

fn healthy(port: u16, workspace: &str, instance: Option<&str>) -> Result<Option<String>, String> {
    let timeout = Duration::from_millis(450);
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, timeout) else {
        return Ok(None);
    };
    let reply = match local_request(
        &mut stream,
        port,
        "GET /api/health",
        workspace,
        instance,
        timeout,
    ) {
        Ok(reply) => reply,
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
            ) =>
        {
            return Ok(None)
        }
        Err(_) => return Err(format!("端口 {port} 上的服务未返回健康信息")),
    };
    if let Some(pos) = reply.windows(4).position(|s| s == b"\r\n\r\n") {
        if reply.starts_with(b"HTTP/1.1 200 ") || reply.starts_with(b"HTTP/1.0 200 ") {
            if let Some(token) = health_token(&reply[pos + 4..], workspace, instance) {
                return Ok(Some(token));
            }
        }
    }
    Err(format!(
        "端口 {port} 已被其他服务或工作区占用，请检查端口设置"
    ))
}

pub fn start(
    paths: &Paths,
    exe: &Path,
    app: &Path,
    python: &Path,
    net: &Network,
) -> Result<(String, String, Option<Engine>), String> {
    let reuse = cfg!(debug_assertions)
        .then(|| env::var("REIMBURSE_DEV_BACKEND").ok())
        .flatten()
        .filter(|s| !s.trim().is_empty());
    let port = reuse
        .as_deref()
        .map(dev_port)
        .transpose()?
        .unwrap_or(net.port);
    let engine = if reuse.is_some() {
        None
    } else {
        Some(
            Engine::spawn(paths, exe, app, python, net)
                .map_err(|e| format!("无法启动 Python 侧车 {}：{e}", python.display()))?,
        )
    };
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut signaled_ready = engine.is_none();
    let mut waits = 0u32;
    loop {
        let mut probe = signaled_ready;
        if let Some(ref e) = engine {
            if !signaled_ready {
                let handles = [e.process.as_raw_handle(), e.ready.as_raw_handle()];
                let wait_ms = deadline
                    .saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(250))
                    .as_millis() as u32;
                let status = unsafe { WaitForMultipleObjects(2, handles.as_ptr(), 0, wait_ms) };
                if status == WAIT_OBJECT_0 {
                    return Err(format!(
                        "侧车已退出，请检查端口 {port}、工作区或 Python 运行时"
                    ));
                }
                if status == WAIT_OBJECT_0 + 1 {
                    signaled_ready = true;
                    probe = true;
                } else {
                    waits = waits.saturating_add(1);
                    probe = waits % 4 == 0;
                }
            } else if unsafe { WaitForSingleObject(e.process.as_raw_handle(), 0) } == WAIT_OBJECT_0
            {
                return Err(format!(
                    "侧车已退出，请检查端口 {port}、工作区或 Python 运行时"
                ));
            }
        }
        if probe {
            if let Some(token) = healthy(
                port,
                &paths.workspace,
                engine.as_ref().map(|e| e.instance_token.as_str()),
            )? {
                return Ok((format!("http://127.0.0.1:{port}"), token, engine));
            }
        }
        if Instant::now() >= deadline {
            return Err(format!("等待端口 {port} 的本工作区服务超时"));
        }
        if signaled_ready {
            thread::sleep(Duration::from_millis(20));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn health_probe_rejects_another_process_for_the_same_workspace() {
        let listener = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = thread::spawn(move || {
            use std::io::{BufRead, BufReader};
            for incoming in listener.incoming().take(2) {
                let mut client = incoming.unwrap();
                let mut lines = BufReader::new(&client).lines();
                assert!(lines
                    .next()
                    .unwrap()
                    .unwrap()
                    .starts_with("GET /api/health "));
                while lines.next().unwrap().unwrap() != "" {}
                client.write_all(b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\n\
                    {\"service\":\"reimburse-desk\",\"app\":\"reimburse-desk\",\"workspace_id\":\"one\",\"instance_token\":\"owner\"}").unwrap();
            }
        });
        assert!(healthy(port, "one", Some("other")).is_err());
        assert_eq!(
            healthy(port, "one", Some("owner")).unwrap().as_deref(),
            Some("owner")
        );
        server.join().unwrap();
    }

    #[test]
    fn reuse_only_loopback_and_matching_ledger() {
        assert_eq!(dev_port("http://localhost:9000/").unwrap(), 9000);
        assert!(dev_port("http://192.168.1.1:9000").is_err());
        let body = br#"{"service":"reimburse-desk","app":"reimburse-desk","workspace_id":"one","instance_token":"owned"}"#;
        assert_eq!(health_token(body, "one", None).as_deref(), Some("owned"));
        assert!(health_token(body, "two", None).is_none());
        assert!(health_token(body, "one", Some("another")).is_none());
        assert_ne!(new_instance_token().unwrap(), new_instance_token().unwrap());
    }
}
