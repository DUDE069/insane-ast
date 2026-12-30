#![windows_subsystem = "windows"]

mod config;
mod log_buffer;
mod process_mgr;

use config::{inspect_notes_backup, LauncherConfig, NotesBackupStatus};
use log_buffer::{LiveLogBuffer, RotatingFileLogger};
use process_mgr::{
    find_process_pid_by_exe, focus_or_launch_app, is_run_registry_enabled, launch_app_detached,
    sync_run_registry, terminate_process_by_pid, trim_working_set, ChildJobGuard, RestartDecision,
    RestartPolicy, SingleInstanceGuard, SINGLE_INSTANCE_MUTEX_NAME,
};
use std::io::{Read, Write};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU32, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateFontW, CreatePen, CreateSolidBrush, DeleteObject, DrawTextW, EndPaint,
    FillRect, InvalidateRect, RoundRect, SelectObject, SetBkColor, SetBkMode, SetTextColor,
    CLEARTYPE_QUALITY, DEFAULT_CHARSET, DEFAULT_PITCH, DT_CENTER, DT_END_ELLIPSIS, DT_LEFT,
    DT_SINGLELINE, DT_VCENTER, FF_DONTCARE, HBRUSH, HDC, HFONT, PAINTSTRUCT, PS_SOLID, TRANSPARENT,
};
use windows::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
use windows::Win32::UI::Controls::{DRAWITEMSTRUCT, EM_LINESCROLL, EM_SETSEL, ODS_SELECTED};
use windows::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NIM_MODIFY,
    NOTIFYICONDATAW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CallWindowProcW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu,
    DestroyWindow, DispatchMessageW, FindWindowW, GetClientRect, GetCursorPos, GetMessageW,
    GetParent, GetSystemMetrics, GetWindowTextLengthW, GetWindowTextW, LoadCursorW, LoadIconW,
    PostMessageW, PostQuitMessage, RegisterClassW, SendMessageW, SetForegroundWindow, SetTimer,
    SetWindowLongPtrW, SetWindowTextW, ShowWindow, TrackPopupMenu, TranslateMessage, BS_OWNERDRAW,
    CREATESTRUCTW, ES_AUTOHSCROLL, ES_AUTOVSCROLL, ES_MULTILINE, ES_READONLY, GWLP_WNDPROC,
    GWL_USERDATA, IDC_ARROW, MF_CHECKED, MF_GRAYED, MF_SEPARATOR, MF_STRING, MF_UNCHECKED, MSG,
    SM_CXSCREEN, SM_CYSCREEN, SW_HIDE, SW_RESTORE, SW_SHOW, TPM_BOTTOMALIGN, TPM_LEFTALIGN,
    TPM_RIGHTBUTTON, WM_APP, WM_CHAR, WM_CLOSE, WM_COMMAND, WM_CREATE, WM_CTLCOLOREDIT,
    WM_CTLCOLORSTATIC, WM_DESTROY, WM_DRAWITEM, WM_KEYDOWN, WM_LBUTTONDBLCLK, WM_LBUTTONUP,
    WM_PAINT, WM_RBUTTONUP, WM_SIZE, WM_TIMER, WNDCLASSW, WNDPROC, WS_BORDER, WS_CHILD,
    WS_CLIPCHILDREN, WS_OVERLAPPEDWINDOW, WS_TABSTOP, WS_VISIBLE, WS_VSCROLL,
};

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const WND_CLASS_NAME: PCWSTR = w!("INSANE_ASSISTANT_ORCHESTRATOR_WND");

const WM_TRAY_CALLBACK: u32 = WM_APP + 1;
const WM_APP_SHOW_CONSOLE: u32 = WM_APP + 2;
const WM_APP_LOGS_UPDATED: u32 = WM_APP + 3;
const WM_APP_STATE_CHANGED: u32 = WM_APP + 4;

const TIMER_STATUS_REFRESH: usize = 1;
const TIMER_LOG_FLUSH: usize = 2;

const ID_TRAY_STATUS: usize = 1001;
const ID_TRAY_SHOW_HIDE: usize = 1002;
const ID_TRAY_RESTART: usize = 1003;
const ID_TRAY_NOTCH: usize = 1004;
const ID_TRAY_BATTERY: usize = 1005;
const ID_TRAY_NOTES: usize = 1006;
const ID_TRAY_AUTOSTART: usize = 1007;
const ID_TRAY_QUIT_ASSISTANT: usize = 1008;
const ID_TRAY_QUIT_SUITE: usize = 1009;

const ID_BTN_START_STOP: i32 = 2001;
const ID_BTN_RESTART: i32 = 2002;
const ID_BTN_OPEN_NOTES: i32 = 2003;
const ID_BTN_OPEN_BATTERY: i32 = 2004;
const ID_BTN_CLEAR_LOG: i32 = 2005;
const ID_BTN_COPY_LOG: i32 = 2006;
const ID_BTN_HIDE_TRAY: i32 = 2007;
const ID_BTN_CMD_SEND: i32 = 2008;
const ID_EDIT_LOG: i32 = 2100;
const ID_EDIT_CMD_INPUT: i32 = 2101;

const HEADER_HEIGHT: i32 = 94;
const INPUT_BAR_HEIGHT: i32 = 42;
const EM_SETCUEBANNER: u32 = 0x1501;

static ORIG_CMD_EDIT_PROC: AtomicIsize = AtomicIsize::new(0);

pub fn format_stdin_command_line(raw: &str) -> Option<String> {
    let normalized = raw.replace(['\r', '\n'], " ");
    let trimmed = normalized.trim();
    if trimmed.is_empty() {
        return None;
    }
    let body = if trimmed.len() >= 4 && trimmed[..4].eq_ignore_ascii_case("cmd:") {
        trimmed[4..].trim()
    } else {
        trimmed
    };
    if body.is_empty() {
        return None;
    }
    Some(format!("CMD:{body}\n"))
}

fn rgb(r: u8, g: u8, b: u8) -> windows::Win32::Foundation::COLORREF {
    windows::Win32::Foundation::COLORREF((r as u32) | ((g as u32) << 8) | ((b as u32) << 16))
}

fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn app_root_dir() -> PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            if dir.join("ai_assistant.py").is_file() {
                return dir.to_path_buf();
            }
        }
    }
    PathBuf::from(r"D:\INSANE-APPS\insane-ast")
}

#[derive(Clone)]
struct EcosystemStatusSnapshot {
    assistant_running: bool,
    assistant_pid: u32,
    assistant_label: String,
    notch_running: bool,
    battery_running: bool,
    notes_backup: NotesBackupStatus,
}

struct Orchestrator {
    root_dir: PathBuf,
    config_path: PathBuf,
    config: Mutex<LauncherConfig>,
    log_buffer: Mutex<LiveLogBuffer>,
    file_logger: Mutex<RotatingFileLogger>,
    hwnd: AtomicUsize,
    assistant_running: AtomicBool,
    assistant_desired: AtomicBool,
    assistant_pid: AtomicU32,
    assistant_state_label: Mutex<String>,
    restart_requested: AtomicBool,
    suite_exit_requested: AtomicBool,
    active_child: Mutex<Option<Child>>,
    active_stdin: Mutex<Option<ChildStdin>>,
    job_guard: Option<ChildJobGuard>,
    wake_supervisor: (Mutex<bool>, Condvar),
    owned_notch_pid: AtomicU32,
    owned_battery_pid: AtomicU32,
    owned_notes_pid: AtomicU32,
    last_rendered_log_version: AtomicU32,
    tray_added: AtomicBool,
    status_cache: Mutex<EcosystemStatusSnapshot>,
}

static ORCH: OnceLock<Arc<Orchestrator>> = OnceLock::new();

impl Orchestrator {
    fn new(root_dir: PathBuf) -> Arc<Self> {
        let config_path = root_dir.join("launcher_config.json");
        let mut cfg = LauncherConfig::load_or_create(&config_path);
        cfg.start_with_windows = is_run_registry_enabled();
        let _ = cfg.save(&config_path);

        let log_path = root_dir.join("logs").join("assistant.log");
        let notes_backup = inspect_notes_backup(Path::new(&cfg.notes_backup_path));

        Arc::new(Self {
            root_dir,
            config_path,
            config: Mutex::new(cfg),
            log_buffer: Mutex::new(LiveLogBuffer::new()),
            file_logger: Mutex::new(RotatingFileLogger::new(log_path)),
            hwnd: AtomicUsize::new(0),
            assistant_running: AtomicBool::new(false),
            assistant_desired: AtomicBool::new(true),
            assistant_pid: AtomicU32::new(0),
            assistant_state_label: Mutex::new("Starting".to_string()),
            restart_requested: AtomicBool::new(false),
            suite_exit_requested: AtomicBool::new(false),
            active_child: Mutex::new(None),
            active_stdin: Mutex::new(None),
            job_guard: ChildJobGuard::new(),
            wake_supervisor: (Mutex::new(false), Condvar::new()),
            owned_notch_pid: AtomicU32::new(0),
            owned_battery_pid: AtomicU32::new(0),
            owned_notes_pid: AtomicU32::new(0),
            last_rendered_log_version: AtomicU32::new(0),
            tray_added: AtomicBool::new(false),
            status_cache: Mutex::new(EcosystemStatusSnapshot {
                assistant_running: false,
                assistant_pid: 0,
                assistant_label: "Starting".to_string(),
                notch_running: false,
                battery_running: false,
                notes_backup,
            }),
        })
    }

    fn append_launcher_log(&self, line: &str) {
        if let Ok(mut buf) = self.log_buffer.lock() {
            buf.push_system_line(line);
        }
        if let Ok(mut f) = self.file_logger.lock() {
            f.append_line(line);
        }
        self.notify_ui(WM_APP_LOGS_UPDATED);
    }

    fn push_child_chunk(&self, chunk: &str) {
        let finalized = if let Ok(mut buf) = self.log_buffer.lock() {
            buf.push_stream_chunk(chunk)
        } else {
            Vec::new()
        };
        if !finalized.is_empty() {
            if let Ok(mut f) = self.file_logger.lock() {
                for line in finalized {
                    f.append_line(&line);
                }
            }
        }
        self.notify_ui(WM_APP_LOGS_UPDATED);
    }

    fn notify_ui(&self, msg: u32) {
        let raw = self.hwnd.load(Ordering::Acquire);
        if raw != 0 {
            let hwnd = HWND(raw as *mut _);
            unsafe {
                let _ = PostMessageW(hwnd, msg, WPARAM(0), LPARAM(0));
            }
        }
    }

    fn wake_supervisor_thread(&self) {
        let (lock, cvar) = &self.wake_supervisor;
        if let Ok(mut flag) = lock.lock() {
            *flag = true;
            cvar.notify_all();
        }
    }

    fn refresh_status_snapshot(&self) -> EcosystemStatusSnapshot {
        let cfg = self.config.lock().map(|g| g.clone()).unwrap_or_default();
        let notch_running = find_process_pid_by_exe("INSANE-Notch.exe").is_some()
            || find_process_pid_by_exe("rea-notch.exe").is_some();
        let battery_running = find_process_pid_by_exe("BatteryHealthChecker-Updated.exe").is_some()
            || find_process_pid_by_exe("battery-health-checker.exe").is_some();
        let notes_backup = inspect_notes_backup(Path::new(&cfg.notes_backup_path));
        let label = self
            .assistant_state_label
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| "Unknown".to_string());
        let snap = EcosystemStatusSnapshot {
            assistant_running: self.assistant_running.load(Ordering::Acquire),
            assistant_pid: self.assistant_pid.load(Ordering::Acquire),
            assistant_label: label,
            notch_running,
            battery_running,
            notes_backup,
        };
        if let Ok(mut cache) = self.status_cache.lock() {
            *cache = snap.clone();
        }
        snap
    }

    fn set_assistant_label(&self, label: &str) {
        if let Ok(mut g) = self.assistant_state_label.lock() {
            *g = label.to_string();
        }
        self.notify_ui(WM_APP_STATE_CHANGED);
    }

    fn kill_assistant_child(&self) {
        if let Ok(mut sin) = self.active_stdin.lock() {
            *sin = None;
        }
        if let Ok(mut guard) = self.active_child.lock() {
            if let Some(mut child) = guard.take() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
        self.assistant_running.store(false, Ordering::Release);
        self.assistant_pid.store(0, Ordering::Release);
    }

    fn send_text_command(&self, raw: &str) -> bool {
        let Some(payload) = format_stdin_command_line(raw) else {
            return false;
        };
        let display = payload.strip_prefix("CMD:").unwrap_or(&payload).trim().to_string();
        let mut sent = false;
        if let Ok(mut guard) = self.active_stdin.lock() {
            if let Some(ref mut stdin) = *guard {
                if stdin.write_all(payload.as_bytes()).is_ok() && stdin.flush().is_ok() {
                    sent = true;
                } else {
                    *guard = None;
                }
            }
        }
        if sent {
            self.append_launcher_log(&format!("[TEXT_CMD] > {display}"));
        } else {
            self.append_launcher_log(
                "[ORCHESTRATOR] Assistant is stopped — start it before sending text commands.",
            );
        }
        sent
    }

    fn request_start_assistant(&self) {
        self.assistant_desired.store(true, Ordering::Release);
        self.restart_requested.store(true, Ordering::Release);
        self.wake_supervisor_thread();
    }

    fn request_stop_assistant(&self) {
        self.assistant_desired.store(false, Ordering::Release);
        self.restart_requested.store(false, Ordering::Release);
        self.kill_assistant_child();
        self.set_assistant_label("Stopped");
        self.append_launcher_log("[ORCHESTRATOR] Assistant stopped by user.");
        self.wake_supervisor_thread();
    }

    fn request_restart_assistant(&self) {
        self.append_launcher_log("[ORCHESTRATOR] Restarting INSANE Assistant...");
        self.assistant_desired.store(true, Ordering::Release);
        self.restart_requested.store(true, Ordering::Release);
        self.kill_assistant_child();
        self.wake_supervisor_thread();
    }

    fn start_ecosystem_apps(&self) {
        let cfg = self.config.lock().map(|g| g.clone()).unwrap_or_default();

        if cfg.auto_start_notch {
            let notch_path = Path::new(&cfg.notch_exe);
            if find_process_pid_by_exe("INSANE-Notch.exe").is_none()
                && find_process_pid_by_exe("rea-notch.exe").is_none()
            {
                match launch_app_detached(notch_path, None) {
                    Ok(pid_opt) => {
                        if let Some(pid) = pid_opt {
                            self.owned_notch_pid.store(pid, Ordering::Release);
                        }
                        self.append_launcher_log("[ORCHESTRATOR] Launched INSANE-Notch.exe");
                    }
                    Err(e) => {
                        self.append_launcher_log(&format!("[ORCHESTRATOR] Notch launch skipped: {e}"));
                    }
                }
            } else {
                self.append_launcher_log("[ORCHESTRATOR] INSANE-Notch.exe already running (Synced)");
            }
        }

        if cfg.auto_start_battery_checker {
            let bty_path = Path::new(&cfg.battery_checker_exe);
            if let Some(existing_pid) =
                find_process_pid_by_exe("BatteryHealthChecker-Updated.exe")
                    .or_else(|| find_process_pid_by_exe("battery-health-checker.exe"))
            {
                self.append_launcher_log(&format!(
                    "[ORCHESTRATOR] BatteryHealthChecker-Updated.exe already running (PID {existing_pid}) — Synced"
                ));
            } else {
                match launch_app_detached(bty_path, Some("--minimized")) {
                    Ok(pid_opt) => {
                        if let Some(pid) = pid_opt {
                            self.owned_battery_pid.store(pid, Ordering::Release);
                        }
                        self.append_launcher_log(
                            "[ORCHESTRATOR] Launched BatteryHealthChecker-Updated.exe --minimized",
                        );
                    }
                    Err(e) => {
                        self.append_launcher_log(&format!(
                            "[ORCHESTRATOR] Battery checker launch skipped: {e}"
                        ));
                    }
                }
            }
        }

        let notes_status = inspect_notes_backup(Path::new(&cfg.notes_backup_path));
        if notes_status.valid_json {
            self.append_launcher_log(&format!(
                "[ORCHESTRATOR] Notes backup synced ({} active notes in {})",
                notes_status.note_count, cfg.notes_backup_path
            ));
        } else {
            self.append_launcher_log(&format!(
                "[ORCHESTRATOR] Notes backup check: missing or invalid at {}",
                cfg.notes_backup_path
            ));
        }

        if cfg.auto_start_notes {
            let notes_path = Path::new(&cfg.notes_exe);
            if find_process_pid_by_exe("INSANE-NOTES.exe").is_none() {
                if let Ok(Some(pid)) = launch_app_detached(notes_path, None) {
                    self.owned_notes_pid.store(pid, Ordering::Release);
                }
            }
        }
        self.refresh_status_snapshot();
        self.notify_ui(WM_APP_STATE_CHANGED);
    }

    fn shutdown_assistant_only(&self) {
        self.suite_exit_requested.store(true, Ordering::Release);
        self.assistant_desired.store(false, Ordering::Release);
        self.kill_assistant_child();
        self.wake_supervisor_thread();
    }

    fn shutdown_entire_suite(&self) {
        self.suite_exit_requested.store(true, Ordering::Release);
        self.assistant_desired.store(false, Ordering::Release);
        self.kill_assistant_child();

        for name in ["INSANE-Notch.exe", "rea-notch.exe"] {
            if let Some(pid) = find_process_pid_by_exe(name) {
                let _ = terminate_process_by_pid(pid);
            }
        }
        let notch_owned = self.owned_notch_pid.swap(0, Ordering::AcqRel);
        if notch_owned != 0 {
            let _ = terminate_process_by_pid(notch_owned);
        }
        let bty_owned = self.owned_battery_pid.swap(0, Ordering::AcqRel);
        if bty_owned != 0 {
            let _ = terminate_process_by_pid(bty_owned);
        }
        let notes_owned = self.owned_notes_pid.swap(0, Ordering::AcqRel);
        if notes_owned != 0 {
            let _ = terminate_process_by_pid(notes_owned);
        }
        self.wake_supervisor_thread();
    }
}

fn spawn_pipe_reader<R: Read + Send + 'static>(mut reader: R, orch: Arc<Orchestrator>) {
    std::thread::spawn(move || {
        let mut buf = [0u8; 2048];
        let mut pending_bytes: Vec<u8> = Vec::new();
        loop {
            match reader.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    pending_bytes.extend_from_slice(&buf[..n]);
                    match std::str::from_utf8(&pending_bytes) {
                        Ok(valid) => {
                            orch.push_child_chunk(valid);
                            pending_bytes.clear();
                        }
                        Err(err) => {
                            let valid_up_to = err.valid_up_to();
                            if valid_up_to > 0 {
                                if let Ok(valid) =
                                    std::str::from_utf8(&pending_bytes[..valid_up_to])
                                {
                                    orch.push_child_chunk(valid);
                                }
                                pending_bytes.drain(..valid_up_to);
                            }
                            if err.error_len().is_some() {
                                let text = String::from_utf8_lossy(&pending_bytes).to_string();
                                orch.push_child_chunk(&text);
                                pending_bytes.clear();
                            }
                        }
                    }
                }
            }
        }
    });
}

fn run_supervisor_loop(orch: Arc<Orchestrator>) {
    orch.start_ecosystem_apps();
    let mut policy = RestartPolicy::default();

    loop {
        if orch.suite_exit_requested.load(Ordering::Acquire) {
            break;
        }

        if !orch.assistant_desired.load(Ordering::Acquire) {
            orch.set_assistant_label("Stopped");
            let (lock, cvar) = &orch.wake_supervisor;
            if let Ok(mut woken) = lock.lock() {
                if !*woken {
                    match cvar.wait_timeout_while(woken, Duration::from_secs(1), |w| {
                        !*w && !orch.suite_exit_requested.load(Ordering::Acquire)
                    }) {
                        Ok((mut guard, _)) => *guard = false,
                        Err(poisoned) => *poisoned.into_inner().0 = false,
                    }
                } else {
                    *woken = false;
                }
            }
            continue;
        }

        orch.restart_requested.store(false, Ordering::Release);
        let cfg = orch.config.lock().map(|g| g.clone()).unwrap_or_default();
        let script = Path::new(&cfg.assistant_script);
        if !script.is_file() {
            orch.append_launcher_log(&format!(
                "[ORCHESTRATOR] Missing script: {}",
                script.display()
            ));
            orch.assistant_desired.store(false, Ordering::Release);
            orch.set_assistant_label("Missing");
            continue;
        }

        orch.append_launcher_log(&format!(
            "[ORCHESTRATOR] Starting ai_assistant.py via {}",
            cfg.python_exe
        ));

        let mut cmd = Command::new(&cfg.python_exe);
        cmd.arg("-u")
            .arg("-X")
            .arg("utf8")
            .arg(script)
            .current_dir(&orch.root_dir)
            .env("PYTHONUTF8", "1")
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("AUTO_LAUNCH_NOTCH", "false")
            .env("INSANE_LAUNCHER_MANAGED", "1")
            .env("INSANE_STDIN_COMMANDS", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW);

        match cmd.spawn() {
            Ok(mut child) => {
                let pid = child.id();
                if let Some(ref job) = orch.job_guard {
                    job.assign_pid(pid);
                }
                orch.assistant_pid.store(pid, Ordering::Release);
                orch.assistant_running.store(true, Ordering::Release);
                orch.append_launcher_log(&format!(
                    "[ORCHESTRATOR] Assistant started (PID {pid})"
                ));
                trim_working_set();
                orch.set_assistant_label("Running");
                orch.refresh_status_snapshot();
                orch.notify_ui(WM_APP_STATE_CHANGED);

                if let Some(stdin) = child.stdin.take() {
                    if let Ok(mut slot) = orch.active_stdin.lock() {
                        *slot = Some(stdin);
                    }
                }
                if let Some(stdout) = child.stdout.take() {
                    spawn_pipe_reader(stdout, Arc::clone(&orch));
                }
                if let Some(stderr) = child.stderr.take() {
                    spawn_pipe_reader(stderr, Arc::clone(&orch));
                }

                if let Ok(mut slot) = orch.active_child.lock() {
                    *slot = Some(child);
                }

                let exit_code = loop {
                    if orch.suite_exit_requested.load(Ordering::Acquire)
                        || !orch.assistant_desired.load(Ordering::Acquire)
                    {
                        break Some(0);
                    }
                    let wait_res = {
                        if let Ok(mut guard) = orch.active_child.lock() {
                            if let Some(ref mut ch) = *guard {
                                match ch.try_wait() {
                                    Ok(Some(status)) => Some(Ok(status.code())),
                                    Ok(None) => None,
                                    Err(e) => Some(Err(e)),
                                }
                            } else {
                                Some(Ok(Some(0)))
                            }
                        } else {
                            Some(Ok(None))
                        }
                    };
                    if let Some(done) = wait_res {
                        if let Ok(mut guard) = orch.active_child.lock() {
                            *guard = None;
                        }
                        match done {
                            Ok(code) => break code,
                            Err(_) => break None,
                        }
                    }
                    std::thread::sleep(Duration::from_millis(120));
                };

                orch.assistant_running.store(false, Ordering::Release);
                orch.assistant_pid.store(0, Ordering::Release);
                if let Ok(mut slot) = orch.active_stdin.lock() {
                    *slot = None;
                }
                orch.refresh_status_snapshot();

                if orch.suite_exit_requested.load(Ordering::Acquire) {
                    break;
                }
                if orch.restart_requested.swap(false, Ordering::AcqRel) {
                    policy.reset();
                    continue;
                }
                if !orch.assistant_desired.load(Ordering::Acquire) {
                    orch.set_assistant_label("Stopped");
                    continue;
                }

                match policy.evaluate_at(exit_code, Instant::now()) {
                    RestartDecision::CleanStop => {
                        orch.append_launcher_log(
                            "[ORCHESTRATOR] Assistant exited cleanly (code 0); staying Stopped.",
                        );
                        orch.assistant_desired.store(false, Ordering::Release);
                        orch.set_assistant_label("Stopped");
                    }
                    RestartDecision::RestartAfter(delay) => {
                        orch.append_launcher_log(&format!(
                            "[ORCHESTRATOR] Assistant exited unexpectedly (code={exit_code:?}); restarting in {}s...",
                            delay.as_secs()
                        ));
                        orch.set_assistant_label("Restarting");
                        std::thread::sleep(delay);
                    }
                    RestartDecision::CrashLimitReached => {
                        orch.append_launcher_log(
                            "[ORCHESTRATOR] Crash limit reached (3 crashes in 2m); assistant paused.",
                        );
                        orch.assistant_desired.store(false, Ordering::Release);
                        orch.set_assistant_label("Crash Limit");
                    }
                }
            }
            Err(err) => {
                orch.append_launcher_log(&format!(
                    "[ORCHESTRATOR] Failed to spawn Python assistant: {err}"
                ));
                orch.assistant_desired.store(false, Ordering::Release);
                orch.set_assistant_label("Spawn Error");
            }
        }
    }
}

struct UiControls {
    hfont_ui: HFONT,
    hfont_bold: HFONT,
    hfont_mono: HFONT,
    brush_bg: HBRUSH,
    brush_edit: HBRUSH,
    brush_input: HBRUSH,
    edit_log: HWND,
    edit_cmd: HWND,
    btn_send: HWND,
    buttons: [(i32, &'static str); 7],
}

fn submit_command_input(hwnd: HWND, orch: &Orchestrator) {
    unsafe {
        let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
        if ptr == 0 {
            return;
        }
        let ui = &*(ptr as *const UiControls);
        let len = GetWindowTextLengthW(ui.edit_cmd);
        if len <= 0 {
            return;
        }
        let mut buf = vec![0u16; (len as usize) + 2];
        let copied = GetWindowTextW(ui.edit_cmd, &mut buf);
        let text = String::from_utf16_lossy(&buf[..copied as usize]);
        let empty = to_wide("");
        let _ = SetWindowTextW(ui.edit_cmd, PCWSTR(empty.as_ptr()));
        orch.send_text_command(&text);
        sync_log_edit_control(hwnd, orch, true);
    }
}

unsafe extern "system" fn cmd_edit_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    if msg == WM_KEYDOWN && wparam.0 == 0x0D {
        if let Some(orch) = ORCH.get() {
            if let Ok(parent) = GetParent(hwnd) {
                submit_command_input(parent, orch);
            }
        }
        return LRESULT(0);
    }
    if msg == WM_CHAR && wparam.0 == 0x0D {
        return LRESULT(0);
    }
    let orig_ptr = ORIG_CMD_EDIT_PROC.load(Ordering::Acquire);
    if orig_ptr != 0 {
        let prev_proc: WNDPROC = Some(std::mem::transmute::<
            isize,
            unsafe extern "system" fn(HWND, u32, WPARAM, LPARAM) -> LRESULT,
        >(orig_ptr));
        return CallWindowProcW(prev_proc, hwnd, msg, wparam, lparam);
    }
    DefWindowProcW(hwnd, msg, wparam, lparam)
}

fn copy_text_to_clipboard(hwnd: HWND, text: &str) {
    let wide = to_wide(text);
    let byte_len = wide.len() * std::mem::size_of::<u16>();
    unsafe {
        if OpenClipboard(hwnd).is_err() {
            return;
        }
        let _ = EmptyClipboard();
        if let Ok(hmem) = GlobalAlloc(GMEM_MOVEABLE, byte_len) {
            let ptr = GlobalLock(hmem);
            if !ptr.is_null() {
                std::ptr::copy_nonoverlapping(wide.as_ptr() as *const u8, ptr as *mut u8, byte_len);
                let _ = GlobalUnlock(hmem);
                let _ = SetClipboardData(13, windows::Win32::Foundation::HANDLE(hmem.0));
            }
        }
        let _ = CloseClipboard();
    }
}

fn update_tray_icon(hwnd: HWND, add: bool, tip: &str) {
    let hinst = unsafe { GetModuleHandleW(None).unwrap_or_default() };
    let icon = unsafe {
        LoadIconW(HINSTANCE(hinst.0), PCWSTR(1usize as *const u16))
            .unwrap_or_else(|_| LoadIconW(None, PCWSTR(32512usize as *const u16)).unwrap_or_default())
    };
    let mut nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        uFlags: NIF_MESSAGE | NIF_ICON | NIF_TIP,
        uCallbackMessage: WM_TRAY_CALLBACK,
        hIcon: icon,
        ..Default::default()
    };
    let wide_tip: Vec<u16> = tip.encode_utf16().collect();
    let copy_len = wide_tip.len().min(nid.szTip.len() - 1);
    nid.szTip[..copy_len].copy_from_slice(&wide_tip[..copy_len]);
    nid.szTip[copy_len] = 0;

    unsafe {
        let _ = Shell_NotifyIconW(if add { NIM_ADD } else { NIM_MODIFY }, &nid);
    }
}

fn remove_tray_icon(hwnd: HWND) {
    let nid = NOTIFYICONDATAW {
        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
        hWnd: hwnd,
        uID: 1,
        ..Default::default()
    };
    unsafe {
        let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
    }
}

fn show_tray_menu(hwnd: HWND, orch: &Orchestrator) {
    let snap = orch.refresh_status_snapshot();
    let autostart = orch
        .config
        .lock()
        .map(|g| g.start_with_windows)
        .unwrap_or(false);

    unsafe {
        let Ok(hmenu) = CreatePopupMenu() else {
            return;
        };

        let header = if snap.assistant_running {
            format!("INSANE Suite — Running (PID {})", snap.assistant_pid)
        } else {
            format!("INSANE Suite — {}", snap.assistant_label)
        };
        let w_header = to_wide(&header);
        let w_show = to_wide("Show / Hide Live Console");
        let w_restart = to_wide("Restart INSANE Assistant");
        let w_notch = to_wide("Launch / Focus INSANE Notch");
        let w_battery = to_wide("Launch / Focus Battery Health Checker");
        let w_notes = to_wide("Launch / Focus INSANE Notes");
        let w_auto = to_wide("Start with Windows");
        let w_quit_ast = to_wide("Quit Assistant Only");
        let w_quit_all = to_wide("Quit Entire INSANE Suite");

        let _ = AppendMenuW(hmenu, MF_STRING | MF_GRAYED, ID_TRAY_STATUS, PCWSTR(w_header.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_SHOW_HIDE, PCWSTR(w_show.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_RESTART, PCWSTR(w_restart.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_NOTCH, PCWSTR(w_notch.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_BATTERY, PCWSTR(w_battery.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_NOTES, PCWSTR(w_notes.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_SEPARATOR, 0, PCWSTR::null());
        let auto_flags = MF_STRING | if autostart { MF_CHECKED } else { MF_UNCHECKED };
        let _ = AppendMenuW(hmenu, auto_flags, ID_TRAY_AUTOSTART, PCWSTR(w_auto.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_QUIT_ASSISTANT, PCWSTR(w_quit_ast.as_ptr()));
        let _ = AppendMenuW(hmenu, MF_STRING, ID_TRAY_QUIT_SUITE, PCWSTR(w_quit_all.as_ptr()));

        let mut pt = windows::Win32::Foundation::POINT::default();
        let _ = GetCursorPos(&mut pt);
        let _ = SetForegroundWindow(hwnd);
        let _ = TrackPopupMenu(
            hmenu,
            TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
            pt.x,
            pt.y,
            0,
            hwnd,
            None,
        );
        let _ = DestroyMenu(hmenu);
    }
}

fn toggle_console_window(hwnd: HWND, force_show: Option<bool>, orch: &Orchestrator) {
    unsafe {
        let visible = windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(hwnd).as_bool();
        let show = force_show.unwrap_or(!visible);
        if show {
            let _ = ShowWindow(hwnd, SW_RESTORE);
            let _ = ShowWindow(hwnd, SW_SHOW);
            let _ = SetForegroundWindow(hwnd);
            orch.refresh_status_snapshot();
            sync_log_edit_control(hwnd, orch, true);
            let _ = InvalidateRect(hwnd, None, false);
        } else {
            let _ = ShowWindow(hwnd, SW_HIDE);
        }
    }
}

fn sync_log_edit_control(hwnd: HWND, orch: &Orchestrator, force: bool) {
    unsafe {
        if !windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(hwnd).as_bool() {
            return;
        }
        let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
        if ptr == 0 {
            return;
        }
        let ui = &*(ptr as *const UiControls);
        let (version, text) = if let Ok(buf) = orch.log_buffer.lock() {
            let v = buf.version() as u32;
            if !force && v == orch.last_rendered_log_version.load(Ordering::Relaxed) {
                return;
            }
            (v, buf.render_crlf())
        } else {
            return;
        };

        orch.last_rendered_log_version.store(version, Ordering::Relaxed);
        let wide = to_wide(&text);
        let _ = SetWindowTextW(ui.edit_log, PCWSTR(wide.as_ptr()));
        let len = wide.len().saturating_sub(1);
        let _ = SendMessageW(ui.edit_log, EM_SETSEL, WPARAM(len), LPARAM(len as isize));
        let _ = SendMessageW(ui.edit_log, EM_LINESCROLL, WPARAM(0), LPARAM(5000));
    }
}

fn paint_header(hwnd: HWND, ui: &UiControls, orch: &Orchestrator) {
    unsafe {
        let mut ps = PAINTSTRUCT::default();
        let hdc: HDC = BeginPaint(hwnd, &mut ps);
        let mut rc = RECT::default();
        let _ = GetClientRect(hwnd, &mut rc);

        let bg_rect = RECT {
            left: 0,
            top: 0,
            right: rc.right,
            bottom: HEADER_HEIGHT,
        };
        let _ = FillRect(hdc, &bg_rect, ui.brush_bg);
        let _ = SetBkMode(hdc, TRANSPARENT);

        let title = to_wide("INSANE ASSISTANT — SUITE ORCHESTRATOR");
        SelectObject(hdc, ui.hfont_bold);
        SetTextColor(hdc, rgb(226, 232, 240));
        let mut title_rc = RECT {
            left: 16,
            top: 10,
            right: 340,
            bottom: 34,
        };
        DrawTextW(hdc, &mut title.clone(), &mut title_rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE);

        let snap = orch
            .status_cache
            .lock()
            .map(|g| g.clone())
            .unwrap_or_else(|_| orch.refresh_status_snapshot());

        let pills: [(String, (u8, u8, u8), (u8, u8, u8)); 4] = [
            (
                if snap.assistant_running {
                    format!("Assistant: Running ({})", snap.assistant_pid)
                } else {
                    format!("Assistant: {}", snap.assistant_label)
                },
                if snap.assistant_running { (16, 62, 46) } else { (68, 28, 38) },
                if snap.assistant_running { (52, 211, 153) } else { (251, 113, 133) },
            ),
            (
                if snap.notch_running {
                    "Notch: Synced".to_string()
                } else {
                    "Notch: Offline".to_string()
                },
                if snap.notch_running { (14, 52, 68) } else { (34, 41, 54) },
                if snap.notch_running { (34, 211, 238) } else { (148, 163, 184) },
            ),
            (
                if snap.battery_running {
                    "Battery: Synced".to_string()
                } else {
                    "Battery: Offline".to_string()
                },
                if snap.battery_running { (16, 62, 46) } else { (34, 41, 54) },
                if snap.battery_running { (52, 211, 153) } else { (148, 163, 184) },
            ),
            (
                if snap.notes_backup.valid_json {
                    format!("Notes: Synced ({})", snap.notes_backup.note_count)
                } else {
                    "Notes: Missing".to_string()
                },
                if snap.notes_backup.valid_json { (24, 54, 44) } else { (66, 48, 20) },
                if snap.notes_backup.valid_json { (110, 231, 183) } else { (251, 191, 36) },
            ),
        ];

        SelectObject(hdc, ui.hfont_ui);
        let mut x = 350;
        let max_right = rc.right - 12;
        for (text, fill_c, fg_c) in pills {
            if x + 110 > max_right {
                break;
            }
            let w = (text.len() as i32 * 7 + 22).clamp(96, 178).min(max_right - x);
            let brush = CreateSolidBrush(rgb(fill_c.0, fill_c.1, fill_c.2));
            let pen = CreatePen(PS_SOLID, 1, rgb(fg_c.0, fg_c.1, fg_c.2));
            let old_b = SelectObject(hdc, brush);
            let old_p = SelectObject(hdc, pen);
            let _ = RoundRect(hdc, x, 11, x + w, 35, 12, 12);
            SelectObject(hdc, old_b);
            SelectObject(hdc, old_p);
            let _ = DeleteObject(brush);
            let _ = DeleteObject(pen);

            SetTextColor(hdc, rgb(fg_c.0, fg_c.1, fg_c.2));
            let mut prc = RECT {
                left: x + 6,
                top: 11,
                right: x + w - 6,
                bottom: 35,
            };
            let mut wt = to_wide(&text);
            DrawTextW(hdc, &mut wt, &mut prc, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS);
            x += w + 8;
        }

        // Bottom hairline divider under button bar
        let line_brush = CreateSolidBrush(rgb(42, 50, 66));
        let line_rc = RECT {
            left: 0,
            top: HEADER_HEIGHT - 1,
            right: rc.right,
            bottom: HEADER_HEIGHT,
        };
        let _ = FillRect(hdc, &line_rc, line_brush);
        let _ = DeleteObject(line_brush);

        let _ = EndPaint(hwnd, &ps);
    }
}

unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let Some(orch) = ORCH.get() else {
        return DefWindowProcW(hwnd, msg, wparam, lparam);
    };

    match msg {
        WM_CREATE => {
            let cs = &*(lparam.0 as *const CREATESTRUCTW);
            let hfont_ui = CreateFontW(
                -13, 0, 0, 0, 500, 0, 0, 0, DEFAULT_CHARSET.0 as u32, 0, 0,
                CLEARTYPE_QUALITY.0 as u32, (DEFAULT_PITCH.0 | FF_DONTCARE.0) as u32, w!("Segoe UI"),
            );
            let hfont_bold = CreateFontW(
                -14, 0, 0, 0, 700, 0, 0, 0, DEFAULT_CHARSET.0 as u32, 0, 0,
                CLEARTYPE_QUALITY.0 as u32, (DEFAULT_PITCH.0 | FF_DONTCARE.0) as u32, w!("Segoe UI"),
            );
            let hfont_mono = CreateFontW(
                -13, 0, 0, 0, 400, 0, 0, 0, DEFAULT_CHARSET.0 as u32, 0, 0,
                CLEARTYPE_QUALITY.0 as u32, (DEFAULT_PITCH.0 | FF_DONTCARE.0) as u32, w!("Consolas"),
            );
            let brush_bg = CreateSolidBrush(rgb(18, 23, 34));
            let brush_edit = CreateSolidBrush(rgb(11, 14, 20));
            let brush_input = CreateSolidBrush(rgb(20, 27, 40));

            let buttons: [(i32, &'static str); 7] = [
                (ID_BTN_START_STOP, "Stop"),
                (ID_BTN_RESTART, "Restart"),
                (ID_BTN_OPEN_NOTES, "Open Notes"),
                (ID_BTN_OPEN_BATTERY, "Open Battery"),
                (ID_BTN_CLEAR_LOG, "Clear Log"),
                (ID_BTN_COPY_LOG, "Copy Log"),
                (ID_BTN_HIDE_TRAY, "Hide to Tray"),
            ];

            let mut bx = 16;
            for (id, label) in buttons {
                let bw = match id {
                    ID_BTN_OPEN_BATTERY | ID_BTN_HIDE_TRAY => 106,
                    ID_BTN_OPEN_NOTES => 98,
                    _ => 84,
                };
                let wl = to_wide(label);
                let btn = CreateWindowExW(
                    Default::default(),
                    w!("BUTTON"),
                    PCWSTR(wl.as_ptr()),
                    WS_CHILD | WS_VISIBLE | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(BS_OWNERDRAW as u32),
                    bx,
                    50,
                    bw,
                    30,
                    hwnd,
                    windows::Win32::UI::WindowsAndMessaging::HMENU(id as isize as *mut _),
                    cs.hInstance,
                    None,
                )
                .unwrap_or_default();
                let _ = SendMessageW(btn, windows::Win32::UI::WindowsAndMessaging::WM_SETFONT, WPARAM(hfont_ui.0 as usize), LPARAM(1));
                bx += bw + 8;
            }

            let edit_log = CreateWindowExW(
                Default::default(),
                w!("EDIT"),
                w!(""),
                WS_CHILD
                    | WS_VISIBLE
                    | WS_VSCROLL
                    | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(
                        (ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL) as u32,
                    ),
                0,
                HEADER_HEIGHT,
                840,
                400,
                hwnd,
                windows::Win32::UI::WindowsAndMessaging::HMENU(ID_EDIT_LOG as isize as *mut _),
                cs.hInstance,
                None,
            )
            .unwrap_or_default();
            let _ = SendMessageW(edit_log, windows::Win32::UI::WindowsAndMessaging::WM_SETFONT, WPARAM(hfont_mono.0 as usize), LPARAM(1));

            let edit_cmd = CreateWindowExW(
                Default::default(),
                w!("EDIT"),
                w!(""),
                WS_CHILD
                    | WS_VISIBLE
                    | WS_BORDER
                    | WS_TABSTOP
                    | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(ES_AUTOHSCROLL as u32),
                12,
                480,
                750,
                30,
                hwnd,
                windows::Win32::UI::WindowsAndMessaging::HMENU(ID_EDIT_CMD_INPUT as isize as *mut _),
                cs.hInstance,
                None,
            )
            .unwrap_or_default();
            let _ = SendMessageW(
                edit_cmd,
                windows::Win32::UI::WindowsAndMessaging::WM_SETFONT,
                WPARAM(hfont_ui.0 as usize),
                LPARAM(1),
            );
            let cue = to_wide("Type a command (e.g. battery status, down the volume, y) and press Enter...");
            let _ = SendMessageW(edit_cmd, EM_SETCUEBANNER, WPARAM(1), LPARAM(cue.as_ptr() as isize));
            let orig_proc = SetWindowLongPtrW(edit_cmd, GWLP_WNDPROC, cmd_edit_proc as *const () as isize);
            ORIG_CMD_EDIT_PROC.store(orig_proc, Ordering::Release);

            let btn_lbl = to_wide("Send");
            let btn_send = CreateWindowExW(
                Default::default(),
                w!("BUTTON"),
                PCWSTR(btn_lbl.as_ptr()),
                WS_CHILD | WS_VISIBLE | windows::Win32::UI::WindowsAndMessaging::WINDOW_STYLE(BS_OWNERDRAW as u32),
                770,
                480,
                84,
                30,
                hwnd,
                windows::Win32::UI::WindowsAndMessaging::HMENU(ID_BTN_CMD_SEND as isize as *mut _),
                cs.hInstance,
                None,
            )
            .unwrap_or_default();
            let _ = SendMessageW(
                btn_send,
                windows::Win32::UI::WindowsAndMessaging::WM_SETFONT,
                WPARAM(hfont_ui.0 as usize),
                LPARAM(1),
            );

            let ui = Box::new(UiControls {
                hfont_ui,
                hfont_bold,
                hfont_mono,
                brush_bg,
                brush_edit,
                brush_input,
                edit_log,
                edit_cmd,
                btn_send,
                buttons,
            });
            windows::Win32::UI::WindowsAndMessaging::SetWindowLongPtrW(
                hwnd,
                GWL_USERDATA,
                Box::into_raw(ui) as isize,
            );

            SetTimer(hwnd, TIMER_STATUS_REFRESH, 2000, None);
            SetTimer(hwnd, TIMER_LOG_FLUSH, 120, None);

            update_tray_icon(hwnd, true, "INSANE Assistant Suite");
            orch.tray_added.store(true, Ordering::Release);
            LRESULT(0)
        }
        WM_SIZE => {
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 {
                let ui = &*(ptr as *const UiControls);
                let mut rc = RECT::default();
                let _ = GetClientRect(hwnd, &mut rc);
                let log_h = (rc.bottom - HEADER_HEIGHT - INPUT_BAR_HEIGHT - 16).max(80);
                let _ = windows::Win32::UI::WindowsAndMessaging::MoveWindow(
                    ui.edit_log,
                    12,
                    HEADER_HEIGHT + 8,
                    (rc.right - 24).max(100),
                    log_h,
                    true,
                );
                let input_y = (rc.bottom - INPUT_BAR_HEIGHT + 2).max(HEADER_HEIGHT + 92);
                let send_w = 82;
                let input_w = (rc.right - 24 - send_w - 8).max(120);
                let _ = windows::Win32::UI::WindowsAndMessaging::MoveWindow(
                    ui.edit_cmd,
                    12,
                    input_y,
                    input_w,
                    30,
                    true,
                );
                let _ = windows::Win32::UI::WindowsAndMessaging::MoveWindow(
                    ui.btn_send,
                    12 + input_w + 8,
                    input_y,
                    send_w,
                    30,
                    true,
                );
            }
            LRESULT(0)
        }
        WM_PAINT => {
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 {
                let ui = &*(ptr as *const UiControls);
                paint_header(hwnd, ui, orch);
                return LRESULT(0);
            }
            DefWindowProcW(hwnd, msg, wparam, lparam)
        }
        WM_CTLCOLORSTATIC => {
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 {
                let ui = &*(ptr as *const UiControls);
                let hdc = HDC(wparam.0 as *mut _);
                SetTextColor(hdc, rgb(226, 232, 240));
                SetBkColor(hdc, rgb(11, 14, 20));
                return LRESULT(ui.brush_edit.0 as isize);
            }
            DefWindowProcW(hwnd, msg, wparam, lparam)
        }
        WM_CTLCOLOREDIT => {
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 {
                let ui = &*(ptr as *const UiControls);
                let hdc = HDC(wparam.0 as *mut _);
                SetTextColor(hdc, rgb(241, 245, 249));
                SetBkColor(hdc, rgb(20, 27, 40));
                return LRESULT(ui.brush_input.0 as isize);
            }
            DefWindowProcW(hwnd, msg, wparam, lparam)
        }
        WM_DRAWITEM => {
            let dis = &*(lparam.0 as *const DRAWITEMSTRUCT);
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 && dis.CtlID >= ID_BTN_START_STOP as u32 && dis.CtlID <= ID_BTN_CMD_SEND as u32 {
                let ui = &*(ptr as *const UiControls);
                let id = dis.CtlID as i32;
                let mut text = if id == ID_BTN_CMD_SEND {
                    "Send".to_string()
                } else {
                    ui.buttons
                        .iter()
                        .find(|(bid, _)| *bid == id)
                        .map(|(_, l)| *l)
                        .unwrap_or("")
                        .to_string()
                };
                if id == ID_BTN_START_STOP {
                    text = if orch.assistant_running.load(Ordering::Acquire) {
                        "Stop".to_string()
                    } else {
                        "Start".to_string()
                    };
                }
                let pressed = (dis.itemState.0 & ODS_SELECTED.0) != 0;
                let (bg, border) = if id == ID_BTN_CMD_SEND {
                    if pressed { (rgb(14, 116, 144), rgb(34, 211, 238)) } else { (rgb(14, 86, 112), rgb(34, 211, 238)) }
                } else if id == ID_BTN_START_STOP && !orch.assistant_running.load(Ordering::Acquire) {
                    if pressed { (rgb(16, 125, 85), rgb(52, 211, 153)) } else { (rgb(18, 92, 66), rgb(52, 211, 153)) }
                } else if pressed {
                    (rgb(45, 55, 72), rgb(56, 189, 248))
                } else {
                    (rgb(30, 38, 52), rgb(64, 78, 102))
                };

                let brush = CreateSolidBrush(bg);
                let pen = CreatePen(PS_SOLID, 1, border);
                let old_b = SelectObject(dis.hDC, brush);
                let old_p = SelectObject(dis.hDC, pen);
                let _ = RoundRect(
                    dis.hDC,
                    dis.rcItem.left,
                    dis.rcItem.top,
                    dis.rcItem.right,
                    dis.rcItem.bottom,
                    8,
                    8,
                );
                SelectObject(dis.hDC, old_b);
                SelectObject(dis.hDC, old_p);
                let _ = DeleteObject(brush);
                let _ = DeleteObject(pen);

                SetBkMode(dis.hDC, TRANSPARENT);
                SelectObject(dis.hDC, ui.hfont_ui);
                SetTextColor(dis.hDC, rgb(241, 245, 249));
                let mut trc = dis.rcItem;
                let mut wt = to_wide(&text);
                DrawTextW(dis.hDC, &mut wt, &mut trc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
                return LRESULT(1);
            }
            DefWindowProcW(hwnd, msg, wparam, lparam)
        }
        WM_TRAY_CALLBACK => {
            let ev = (lparam.0 & 0xFFFF) as u32;
            if ev == WM_LBUTTONUP || ev == WM_LBUTTONDBLCLK {
                toggle_console_window(hwnd, None, orch);
            } else if ev == WM_RBUTTONUP {
                show_tray_menu(hwnd, orch);
            }
            LRESULT(0)
        }
        WM_APP_SHOW_CONSOLE => {
            toggle_console_window(hwnd, Some(true), orch);
            LRESULT(0)
        }
        WM_APP_STATE_CHANGED => {
            if windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(hwnd).as_bool() {
                let _ = InvalidateRect(hwnd, None, false);
            }
            let tip = if orch.assistant_running.load(Ordering::Acquire) {
                "INSANE Assistant Suite — Running"
            } else {
                "INSANE Assistant Suite — Stopped"
            };
            if orch.tray_added.load(Ordering::Acquire) {
                update_tray_icon(hwnd, false, tip);
            }
            LRESULT(0)
        }
        WM_APP_LOGS_UPDATED => LRESULT(0),
        WM_TIMER => {
            let tid = wparam.0;
            if tid == TIMER_LOG_FLUSH {
                sync_log_edit_control(hwnd, orch, false);
            } else if tid == TIMER_STATUS_REFRESH {
                if windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(hwnd).as_bool() {
                    orch.refresh_status_snapshot();
                    let _ = InvalidateRect(hwnd, None, false);
                }
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            let cmd = (wparam.0 & 0xFFFF) as usize;
            let cfg = orch.config.lock().map(|g| g.clone()).unwrap_or_default();
            match cmd {
                ID_TRAY_SHOW_HIDE => toggle_console_window(hwnd, None, orch),
                ID_TRAY_RESTART => orch.request_restart_assistant(),
                ID_TRAY_NOTCH => {
                    let _ = focus_or_launch_app(
                        Path::new(&cfg.notch_exe),
                        None,
                        &["insane-notch", "insane notch", "dynamic island"],
                    );
                    orch.refresh_status_snapshot();
                    let _ = InvalidateRect(hwnd, None, false);
                }
                ID_TRAY_BATTERY => {
                    let _ = focus_or_launch_app(
                        Path::new(&cfg.battery_checker_exe),
                        None,
                        &["battery health checker"],
                    );
                    orch.refresh_status_snapshot();
                    let _ = InvalidateRect(hwnd, None, false);
                }
                ID_TRAY_NOTES => {
                    if let Ok(status) = focus_or_launch_app(
                        Path::new(&cfg.notes_exe),
                        None,
                        &["insane-notes"],
                    ) {
                        if status == "launched" {
                            if let Some(pid) = find_process_pid_by_exe("INSANE-NOTES.exe") {
                                orch.owned_notes_pid.store(pid, Ordering::Release);
                            }
                        }
                    }
                }
                ID_TRAY_AUTOSTART => {
                    if let Ok(exe) = std::env::current_exe() {
                        let next = !cfg.start_with_windows;
                        if sync_run_registry(next, &exe).is_ok() {
                            if let Ok(mut g) = orch.config.lock() {
                                g.start_with_windows = next;
                                let _ = g.save(&orch.config_path);
                            }
                            orch.append_launcher_log(&format!(
                                "[ORCHESTRATOR] Start with Windows -> {next}"
                            ));
                        }
                    }
                }
                ID_TRAY_QUIT_ASSISTANT => {
                    orch.shutdown_assistant_only();
                    let _ = DestroyWindow(hwnd);
                }
                ID_TRAY_QUIT_SUITE => {
                    orch.shutdown_entire_suite();
                    let _ = DestroyWindow(hwnd);
                }
                _ => match cmd as i32 {
                    ID_BTN_START_STOP => {
                        if orch.assistant_running.load(Ordering::Acquire) {
                            orch.request_stop_assistant();
                        } else {
                            orch.request_start_assistant();
                        }
                        let _ = InvalidateRect(hwnd, None, false);
                    }
                    ID_BTN_RESTART => orch.request_restart_assistant(),
                    ID_BTN_OPEN_NOTES => {
                        let _ = focus_or_launch_app(
                            Path::new(&cfg.notes_exe),
                            None,
                            &["insane-notes"],
                        );
                    }
                    ID_BTN_OPEN_BATTERY => {
                        let _ = focus_or_launch_app(
                            Path::new(&cfg.battery_checker_exe),
                            None,
                            &["battery health checker"],
                        );
                    }
                    ID_BTN_CLEAR_LOG => {
                        if let Ok(mut buf) = orch.log_buffer.lock() {
                            buf.clear();
                        }
                        sync_log_edit_control(hwnd, orch, true);
                    }
                    ID_BTN_COPY_LOG => {
                        if let Ok(buf) = orch.log_buffer.lock() {
                            let text = buf.render_crlf();
                            copy_text_to_clipboard(hwnd, &text);
                        }
                    }
                    ID_BTN_HIDE_TRAY => {
                        let _ = ShowWindow(hwnd, SW_HIDE);
                    }
                    ID_BTN_CMD_SEND => {
                        submit_command_input(hwnd, orch);
                    }
                    _ => {}
                },
            }
            LRESULT(0)
        }
        WM_CLOSE => {
            // Closing [X] hides cleanly to System Tray instead of killing the assistant
            let _ = ShowWindow(hwnd, SW_HIDE);
            LRESULT(0)
        }
        WM_DESTROY => {
            remove_tray_icon(hwnd);
            let ptr = windows::Win32::UI::WindowsAndMessaging::GetWindowLongPtrW(hwnd, GWL_USERDATA);
            if ptr != 0 {
                let ui = Box::from_raw(ptr as *mut UiControls);
                let _ = DeleteObject(ui.hfont_ui);
                let _ = DeleteObject(ui.hfont_bold);
                let _ = DeleteObject(ui.hfont_mono);
                let _ = DeleteObject(ui.brush_bg);
                let _ = DeleteObject(ui.brush_edit);
                let _ = DeleteObject(ui.brush_input);
                windows::Win32::UI::WindowsAndMessaging::SetWindowLongPtrW(hwnd, GWL_USERDATA, 0);
            }
            PostQuitMessage(0);
            LRESULT(0)
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

fn main() {
    let Ok(single_guard) = SingleInstanceGuard::acquire(SINGLE_INSTANCE_MUTEX_NAME) else {
        return;
    };
    if single_guard.already_exists {
        unsafe {
            if let Ok(existing) = FindWindowW(WND_CLASS_NAME, PCWSTR::null()) {
                if !existing.0.is_null() {
                    let _ = PostMessageW(existing, WM_APP_SHOW_CONSOLE, WPARAM(0), LPARAM(0));
                }
            }
        }
        return;
    }

    let orch = Orchestrator::new(app_root_dir());
    let _ = ORCH.set(Arc::clone(&orch));

    let supervisor_orch = Arc::clone(&orch);
    let supervisor_handle = std::thread::Builder::new()
        .name("insane-ast-supervisor".to_string())
        .spawn(move || run_supervisor_loop(supervisor_orch))
        .ok();

    unsafe {
        let hinst = GetModuleHandleW(None).unwrap_or_default();
        let icon = LoadIconW(HINSTANCE(hinst.0), PCWSTR(1usize as *const u16))
            .unwrap_or_else(|_| LoadIconW(None, PCWSTR(32512usize as *const u16)).unwrap_or_default());
        let cursor = LoadCursorW(None, IDC_ARROW).unwrap_or_default();

        let wc = WNDCLASSW {
            lpfnWndProc: Some(wnd_proc),
            hInstance: HINSTANCE(hinst.0),
            lpszClassName: WND_CLASS_NAME,
            hIcon: icon,
            hCursor: cursor,
            hbrBackground: CreateSolidBrush(rgb(11, 14, 20)),
            ..Default::default()
        };
        let atom = RegisterClassW(&wc);
        let reg_err = if atom == 0 {
            Some(windows::Win32::Foundation::GetLastError().0)
        } else {
            None
        };

        let win_w = 880;
        let win_h = 540;
        let sx = GetSystemMetrics(SM_CXSCREEN);
        let sy = GetSystemMetrics(SM_CYSCREEN);
        let wx = ((sx - win_w) / 2).max(40);
        let wy = ((sy - win_h) / 2).max(40);

        let hwnd = CreateWindowExW(
            Default::default(),
            WND_CLASS_NAME,
            w!("INSANE Assistant — Control & Live Console"),
            WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN,
            wx,
            wy,
            win_w,
            win_h,
            None,
            None,
            HINSTANCE(hinst.0),
            None,
        )
        .unwrap_or_default();

        if hwnd.0.is_null() {
            let err = windows::Win32::Foundation::GetLastError().0;
            orch.append_launcher_log(&format!(
                "[ORCHESTRATOR] Window init failed (atom={atom} reg_err={reg_err:?} win_err={err})"
            ));
        } else {
            orch.hwnd.store(hwnd.0 as usize, Ordering::Release);
            orch.append_launcher_log(&format!(
                "[ORCHESTRATOR] Control & Tray ready (hwnd=0x{:X})",
                hwnd.0 as usize
            ));
            // Hidden by default on double-click; Tray Left-Click reveals Console
            let _ = ShowWindow(hwnd, SW_HIDE);
            trim_working_set();

            let mut msg = MSG::default();
            while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                let _ = TranslateMessage(&msg);
                let _ = DispatchMessageW(&msg);
            }
        }
    }

    orch.shutdown_assistant_only();
    if let Some(h) = supervisor_handle {
        let _ = h.join();
    }
}

#[cfg(test)]
mod tests {
    use super::format_stdin_command_line;

    #[test]
    fn test_format_stdin_command_line() {
        assert_eq!(format_stdin_command_line(""), None);
        assert_eq!(format_stdin_command_line("   \r\n  "), None);
        assert_eq!(format_stdin_command_line("CMD:   "), None);
        assert_eq!(
            format_stdin_command_line("  down the volume \r\n"),
            Some("CMD:down the volume\n".to_string())
        );
        assert_eq!(
            format_stdin_command_line("CMD:battery status"),
            Some("CMD:battery status\n".to_string())
        );
    }
}
