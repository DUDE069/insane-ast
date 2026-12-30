use std::collections::VecDeque;
use std::path::Path;
use std::time::{Duration, Instant};

#[cfg(windows)]
use windows::core::PCWSTR;
#[cfg(windows)]
use windows::Win32::Foundation::{CloseHandle, GetLastError, BOOL, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM};
#[cfg(windows)]
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
#[cfg(windows)]
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
#[cfg(windows)]
use windows::Win32::System::ProcessStatus::EmptyWorkingSet;
#[cfg(windows)]
use windows::Win32::System::Registry::{
    RegCloseKey, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW, HKEY_CURRENT_USER,
    KEY_READ, KEY_WRITE, REG_SZ,
};
#[cfg(windows)]
use windows::Win32::System::Threading::{
    CreateMutexW, GetCurrentProcess, OpenProcess, TerminateProcess, PROCESS_SET_QUOTA,
    PROCESS_TERMINATE,
};
#[cfg(windows)]
use windows::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
#[cfg(windows)]
use windows::Win32::UI::WindowsAndMessaging::{
    EnumWindows, GetWindowThreadProcessId, GetWindowTextLengthW, GetWindowTextW, IsWindowVisible,
    SetForegroundWindow, ShowWindow, SW_RESTORE, SW_SHOWNORMAL,
};

pub const SINGLE_INSTANCE_MUTEX_NAME: &str = r"Local\INSANE_ASSISTANT_LAUNCHER_SINGLE_INSTANCE";
const RUN_SUBKEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
const RUN_VALUE_NAME: &str = "INSANEAssistant";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RestartDecision {
    CleanStop,
    RestartAfter(Duration),
    CrashLimitReached,
}

/// Supervises assistant exits: clean exit code 0 never auto-restarts; crashes
/// retry with backoff up to 3 attempts within a 2-minute sliding window.
pub struct RestartPolicy {
    crashes: VecDeque<Instant>,
    max_restarts: usize,
    window: Duration,
}

impl Default for RestartPolicy {
    fn default() -> Self {
        Self::new(3, Duration::from_secs(120))
    }
}

impl RestartPolicy {
    pub fn new(max_restarts: usize, window: Duration) -> Self {
        Self {
            crashes: VecDeque::with_capacity(max_restarts + 1),
            max_restarts,
            window,
        }
    }

    pub fn evaluate_at(&mut self, exit_code: Option<i32>, now: Instant) -> RestartDecision {
        if exit_code == Some(0) {
            return RestartDecision::CleanStop;
        }
        while let Some(&oldest) = self.crashes.front() {
            if now.duration_since(oldest) > self.window {
                self.crashes.pop_front();
            } else {
                break;
            }
        }
        if self.crashes.len() >= self.max_restarts {
            return RestartDecision::CrashLimitReached;
        }
        self.crashes.push_back(now);
        let delay_secs = match self.crashes.len() {
            1 => 1,
            2 => 3,
            _ => 6,
        };
        RestartDecision::RestartAfter(Duration::from_secs(delay_secs))
    }

    pub fn reset(&mut self) {
        self.crashes.clear();
    }
}

#[cfg(windows)]
fn to_wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(windows)]
pub struct SingleInstanceGuard {
    handle: HANDLE,
    pub already_exists: bool,
}

#[cfg(windows)]
impl SingleInstanceGuard {
    pub fn acquire(name: &str) -> Result<Self, String> {
        let wide = to_wide(name);
        unsafe {
            let handle = CreateMutexW(None, false, PCWSTR(wide.as_ptr()))
                .map_err(|e| format!("CreateMutexW failed: {e}"))?;
            let already_exists = GetLastError() == ERROR_ALREADY_EXISTS;
            Ok(Self {
                handle,
                already_exists,
            })
        }
    }
}

#[cfg(windows)]
impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        if !self.handle.is_invalid() {
            unsafe {
                let _ = CloseHandle(self.handle);
            }
        }
    }
}

/// Job Object with `KILL_ON_JOB_CLOSE` so supervised Python dies cleanly with launcher.
#[cfg(windows)]
pub struct ChildJobGuard(usize);

#[cfg(windows)]
impl ChildJobGuard {
    pub fn new() -> Option<Self> {
        unsafe {
            let job = CreateJobObjectW(None, None).ok()?;
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let res = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if res.is_err() {
                let _ = CloseHandle(job);
                return None;
            }
            Some(Self(job.0 as usize))
        }
    }

    pub fn assign_pid(&self, pid: u32) {
        unsafe {
            if let Ok(proc_h) = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, false, pid) {
                let _ = AssignProcessToJobObject(HANDLE(self.0 as *mut _), proc_h);
                let _ = CloseHandle(proc_h);
            }
        }
    }
}

#[cfg(windows)]
impl Drop for ChildJobGuard {
    fn drop(&mut self) {
        if self.0 != 0 {
            unsafe {
                let _ = CloseHandle(HANDLE(self.0 as *mut _));
            }
        }
    }
}

/// Non-elevated-safe Win32 process lookup by executable file name using
/// `CreateToolhelp32Snapshot`, avoiding `OpenProcess` access errors on UAC-elevated processes.
#[cfg(windows)]
pub fn trim_working_set() {
    unsafe {
        let _ = EmptyWorkingSet(GetCurrentProcess());
    }
}

#[cfg(windows)]
pub fn find_process_pid_by_exe(exe_name: &str) -> Option<u32> {
    let target = Path::new(exe_name)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(exe_name)
        .to_ascii_lowercase();

    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0).ok()?;
        let mut entry = PROCESSENTRY32W {
            dwSize: std::mem::size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };
        let mut matched = None;
        if Process32FirstW(snapshot, &mut entry).is_ok() {
            loop {
                let end = entry
                    .szExeFile
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let name = String::from_utf16_lossy(&entry.szExeFile[..end]).to_ascii_lowercase();
                if name == target {
                    matched = Some(entry.th32ProcessID);
                    break;
                }
                if Process32NextW(snapshot, &mut entry).is_err() {
                    break;
                }
            }
        }
        let _ = CloseHandle(snapshot);
        matched
    }
}

#[cfg(windows)]
pub fn terminate_process_by_pid(pid: u32) -> bool {
    unsafe {
        let Ok(h) = OpenProcess(PROCESS_TERMINATE, false, pid) else {
            return false;
        };
        let ok = TerminateProcess(h, 0).is_ok();
        let _ = CloseHandle(h);
        ok
    }
}

/// Launches an external executable via `ShellExecuteExW` so elevated apps
/// (e.g. `BatteryHealthChecker-Updated.exe`) and regular apps start cleanly.
#[cfg(windows)]
pub fn launch_app_detached(exe_path: &Path, args: Option<&str>) -> Result<Option<u32>, String> {
    if !exe_path.is_file() {
        return Err(format!("Executable not found: {}", exe_path.display()));
    }
    let verb = to_wide("open");
    let file = to_wide(&exe_path.to_string_lossy());
    let params = args.map(to_wide);
    let dir = exe_path
        .parent()
        .map(|p| to_wide(&p.to_string_lossy()));

    unsafe {
        let mut sei = SHELLEXECUTEINFOW {
            cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
            fMask: SEE_MASK_NOCLOSEPROCESS,
            lpVerb: PCWSTR(verb.as_ptr()),
            lpFile: PCWSTR(file.as_ptr()),
            lpParameters: params
                .as_ref()
                .map(|v| PCWSTR(v.as_ptr()))
                .unwrap_or(PCWSTR::null()),
            lpDirectory: dir
                .as_ref()
                .map(|v| PCWSTR(v.as_ptr()))
                .unwrap_or(PCWSTR::null()),
            nShow: SW_SHOWNORMAL.0 as i32,
            ..Default::default()
        };

        if ShellExecuteExW(&mut sei).is_err() {
            return Err(format!(
                "ShellExecuteExW failed for {}",
                exe_path.display()
            ));
        }

        let mut pid = None;
        if !sei.hProcess.is_invalid() {
            pid = Some(windows::Win32::System::Threading::GetProcessId(sei.hProcess));
            let _ = CloseHandle(sei.hProcess);
        }
        Ok(pid)
    }
}

#[cfg(windows)]
struct FocusSearch {
    target_pid: Option<u32>,
    title_hints: Vec<String>,
    found: Option<HWND>,
}

#[cfg(windows)]
unsafe extern "system" fn enum_focus_cb(hwnd: HWND, lparam: LPARAM) -> BOOL {
    let search = &mut *(lparam.0 as *mut FocusSearch);
    if !IsWindowVisible(hwnd).as_bool() {
        return BOOL(1);
    }
    if let Some(pid) = search.target_pid {
        let mut wpid: u32 = 0;
        GetWindowThreadProcessId(hwnd, Some(&mut wpid));
        if wpid == pid {
            search.found = Some(hwnd);
            return BOOL(0);
        }
    }
    if !search.title_hints.is_empty() {
        let len = GetWindowTextLengthW(hwnd);
        if len > 0 {
            let mut buf = vec![0u16; (len + 1) as usize];
            let read = GetWindowTextW(hwnd, &mut buf);
            if read > 0 {
                let title = String::from_utf16_lossy(&buf[..read as usize]).to_ascii_lowercase();
                if search.title_hints.iter().any(|h| title.contains(h)) {
                    search.found = Some(hwnd);
                    return BOOL(0);
                }
            }
        }
    }
    BOOL(1)
}

#[cfg(windows)]
pub fn focus_existing_window(pid: Option<u32>, title_hints: &[&str]) -> bool {
    let mut search = FocusSearch {
        target_pid: pid,
        title_hints: title_hints.iter().map(|s| s.to_ascii_lowercase()).collect(),
        found: None,
    };
    unsafe {
        let _ = EnumWindows(
            Some(enum_focus_cb),
            LPARAM(&mut search as *mut _ as isize),
        );
        if let Some(hwnd) = search.found {
            let _ = ShowWindow(hwnd, SW_RESTORE);
            let _ = SetForegroundWindow(hwnd);
            return true;
        }
    }
    false
}

#[cfg(windows)]
pub fn focus_or_launch_app(
    exe_path: &Path,
    launch_args: Option<&str>,
    title_hints: &[&str],
) -> Result<&'static str, String> {
    let exe_name = exe_path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or_default();
    if let Some(pid) = find_process_pid_by_exe(exe_name) {
        if focus_existing_window(Some(pid), title_hints) {
            return Ok("focused");
        }
        // Tray-hidden app (e.g., Battery Health Checker / Notch): re-invoking or leaving intact
        if launch_args.is_none() {
            let _ = launch_app_detached(exe_path, None);
            return Ok("launched_or_activated");
        }
        return Ok("already_running");
    }
    launch_app_detached(exe_path, launch_args)?;
    Ok("launched")
}

#[cfg(windows)]
pub fn is_run_registry_enabled() -> bool {
    let subkey = to_wide(RUN_SUBKEY);
    let val_name = to_wide(RUN_VALUE_NAME);
    unsafe {
        let mut hkey = windows::Win32::System::Registry::HKEY::default();
        if RegOpenKeyExW(
            HKEY_CURRENT_USER,
            PCWSTR(subkey.as_ptr()),
            0,
            KEY_READ,
            &mut hkey,
        )
        .is_err()
        {
            return false;
        }
        let res = RegQueryValueExW(
            hkey,
            PCWSTR(val_name.as_ptr()),
            None,
            None,
            None,
            None,
        );
        let _ = RegCloseKey(hkey);
        res.is_ok()
    }
}

#[cfg(windows)]
pub fn sync_run_registry(enable: bool, exe_path: &Path) -> Result<(), String> {
    let subkey = to_wide(RUN_SUBKEY);
    let val_name = to_wide(RUN_VALUE_NAME);
    unsafe {
        let mut hkey = windows::Win32::System::Registry::HKEY::default();
        let open_err = RegOpenKeyExW(
            HKEY_CURRENT_USER,
            PCWSTR(subkey.as_ptr()),
            0,
            KEY_WRITE,
            &mut hkey,
        );
        if open_err.is_err() {
            return Err(format!("RegOpenKeyExW failed: {:?}", open_err));
        }

        let result = if enable {
            let quoted = format!("\"{}\"", exe_path.display());
            let wval = to_wide(&quoted);
            let bytes = std::slice::from_raw_parts(
                wval.as_ptr() as *const u8,
                wval.len() * std::mem::size_of::<u16>(),
            );
            let set_err = RegSetValueExW(hkey, PCWSTR(val_name.as_ptr()), 0, REG_SZ, Some(bytes));
            if set_err.is_err() {
                Err(format!("RegSetValueExW failed: {:?}", set_err))
            } else {
                Ok(())
            }
        } else {
            let _ = RegDeleteValueW(hkey, PCWSTR(val_name.as_ptr()));
            Ok(())
        };
        let _ = RegCloseKey(hkey);
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clean_exit_zero_does_not_auto_restart_and_crashes_cap_at_three() {
        let mut policy = RestartPolicy::default();
        let t0 = Instant::now();

        assert_eq!(policy.evaluate_at(Some(0), t0), RestartDecision::CleanStop);
        assert_eq!(
            policy.evaluate_at(Some(1), t0),
            RestartDecision::RestartAfter(Duration::from_secs(1))
        );
        assert_eq!(
            policy.evaluate_at(Some(-1), t0 + Duration::from_secs(5)),
            RestartDecision::RestartAfter(Duration::from_secs(3))
        );
        assert_eq!(
            policy.evaluate_at(None, t0 + Duration::from_secs(10)),
            RestartDecision::RestartAfter(Duration::from_secs(6))
        );
        assert_eq!(
            policy.evaluate_at(Some(1), t0 + Duration::from_secs(15)),
            RestartDecision::CrashLimitReached
        );

        // Clean exit still respected
        assert_eq!(
            policy.evaluate_at(Some(0), t0 + Duration::from_secs(20)),
            RestartDecision::CleanStop
        );
    }

    #[cfg(windows)]
    #[test]
    fn single_instance_mutex_blocks_duplicate_acquisition() {
        let unique = format!("Local\\INSANE_AST_TEST_MUTEX_{}", std::process::id());
        let first = SingleInstanceGuard::acquire(&unique).unwrap();
        assert!(!first.already_exists);
        let second = SingleInstanceGuard::acquire(&unique).unwrap();
        assert!(second.already_exists);
    }

    #[cfg(windows)]
    #[test]
    fn toolhelp_detects_current_process_and_missing_process() {
        let current = std::env::current_exe().unwrap();
        let name = current.file_name().unwrap().to_string_lossy().to_string();
        assert!(find_process_pid_by_exe(&name).is_some());
        assert!(find_process_pid_by_exe("nonexistent_insane_binary_xyz.exe").is_none());
    }
}
