use serde::{Deserialize, Serialize};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static TMP_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LauncherConfig {
    pub assistant_script: String,
    pub python_exe: String,
    pub notch_exe: String,
    pub auto_start_notch: bool,
    pub battery_checker_exe: String,
    pub auto_start_battery_checker: bool,
    pub notes_exe: String,
    pub auto_start_notes: bool,
    pub notes_backup_path: String,
    pub start_with_windows: bool,
}

impl Default for LauncherConfig {
    fn default() -> Self {
        Self {
            assistant_script: r"D:\INSANE-APPS\insane-ast\ai_assistant.py".to_string(),
            python_exe: detect_python_exe(Path::new(r"D:\INSANE-APPS\insane-ast")),
            notch_exe: r"D:\INSANE-APPS\INSANE-ISLAND\INSANE-Notch.exe".to_string(),
            auto_start_notch: true,
            battery_checker_exe:
                r"D:\INSANE-APPS\INSANE-BTY-CHECKER\desktop-app\dist\BatteryHealthChecker-Updated.exe"
                    .to_string(),
            auto_start_battery_checker: true,
            notes_exe: r"D:\INSANE-APPS\INSANE-NOTES\INSANE-NOTES.exe".to_string(),
            auto_start_notes: false,
            notes_backup_path: r"D:\EvernoteClone\Data\notes_backup.json".to_string(),
            start_with_windows: false,
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct NotesBackupStatus {
    pub exists: bool,
    pub valid_json: bool,
    pub note_count: usize,
}

pub fn is_windows_apps_alias(path: &Path) -> bool {
    path.to_string_lossy()
        .to_ascii_lowercase()
        .contains(r"\microsoft\windowsapps\")
}

/// Resolves a real desktop Python executable (preferring local `.venv`, then
/// non-Store `python.exe` entries on `PATH`, then standard Python 3.13/3.12 paths).
pub fn detect_python_exe(app_dir: &Path) -> String {
    let venv_py = app_dir.join(".venv").join("Scripts").join("python.exe");
    if venv_py.is_file() {
        return venv_py.to_string_lossy().to_string();
    }

    if let Some(path_var) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path_var) {
            let candidate = dir.join("python.exe");
            if candidate.is_file() && !is_windows_apps_alias(&candidate) {
                return candidate.to_string_lossy().to_string();
            }
        }
    }

    let common = [
        r"C:\Python313\python.exe",
        r"C:\Python312\python.exe",
        r"C:\Python311\python.exe",
    ];
    for p in common {
        let path = Path::new(p);
        if path.is_file() {
            return p.to_string();
        }
    }

    if let Some(local_app) = std::env::var_os("LOCALAPPDATA") {
        let base = PathBuf::from(local_app).join("Programs").join("Python");
        for ver in ["Python313", "Python312", "Python311"] {
            let candidate = base.join(ver).join("python.exe");
            if candidate.is_file() {
                return candidate.to_string_lossy().to_string();
            }
        }
    }

    "python.exe".to_string()
}

pub fn atomic_write_bytes(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(parent).map_err(|e| format!("Failed to create dir: {e}"))?;

    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let base_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("launcher_config.json");
    let tmp_path = parent.join(format!(".{base_name}.tmp.{pid}.{seq}"));

    let write_res = (|| -> std::io::Result<()> {
        let mut f = fs::OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&tmp_path)?;
        f.write_all(bytes)?;
        let _ = f.sync_all();
        drop(f);
        fs::rename(&tmp_path, path)?;
        Ok(())
    })();

    if let Err(err) = write_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Atomic write failed for {}: {err}", path.display()));
    }
    Ok(())
}

impl LauncherConfig {
    pub fn load_or_create(path: &Path) -> Self {
        if let Ok(raw) = fs::read_to_string(path) {
            if let Ok(mut parsed) = serde_json::from_str::<Self>(&raw) {
                let py_path = Path::new(&parsed.python_exe);
                if parsed.python_exe.trim().is_empty()
                    || (!py_path.is_file() && parsed.python_exe != "python.exe")
                    || is_windows_apps_alias(py_path)
                {
                    let app_dir = path
                        .parent()
                        .unwrap_or_else(|| Path::new(r"D:\INSANE-APPS\insane-ast"));
                    parsed.python_exe = detect_python_exe(app_dir);
                }
                return parsed;
            }
        }
        let mut defaults = Self::default();
        if let Some(dir) = path.parent() {
            let candidate_script = dir.join("ai_assistant.py");
            if candidate_script.is_file() {
                defaults.assistant_script = candidate_script.to_string_lossy().to_string();
            }
            defaults.python_exe = detect_python_exe(dir);
        }
        let _ = defaults.save(path);
        defaults
    }

    pub fn save(&self, path: &Path) -> Result<(), String> {
        let json = serde_json::to_string_pretty(self)
            .map_err(|e| format!("Failed to serialize launcher config: {e}"))?;
        atomic_write_bytes(path, json.as_bytes())
    }
}

pub fn inspect_notes_backup(path: &Path) -> NotesBackupStatus {
    if !path.is_file() {
        return NotesBackupStatus::default();
    }
    let Ok(raw) = fs::read_to_string(path) else {
        return NotesBackupStatus {
            exists: true,
            valid_json: false,
            note_count: 0,
        };
    };
    let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return NotesBackupStatus {
            exists: true,
            valid_json: false,
            note_count: 0,
        };
    };
    let count = val
        .get("notes")
        .and_then(|n| n.as_array())
        .map(|arr| {
            arr.iter()
                .filter(|item| item.get("is_deleted").and_then(|v| v.as_i64()).unwrap_or(0) == 0)
                .count()
        })
        .unwrap_or(0);
    NotesBackupStatus {
        exists: true,
        valid_json: true,
        note_count: count,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn atomic_config_round_trip_and_no_tmp_leftovers() {
        let dir = std::env::temp_dir().join(format!("insane_cfg_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let cfg_path = dir.join("launcher_config.json");

        let cfg = LauncherConfig::load_or_create(&cfg_path);
        assert!(cfg.auto_start_notch);
        assert!(cfg.auto_start_battery_checker);
        assert!(!cfg.auto_start_notes);
        assert!(cfg_path.is_file());

        let mut updated = cfg.clone();
        updated.start_with_windows = true;
        updated.save(&cfg_path).unwrap();

        let reloaded = LauncherConfig::load_or_create(&cfg_path);
        assert!(reloaded.start_with_windows);

        let leftovers: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains(".tmp."))
            .collect();
        assert!(leftovers.is_empty());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_windows_apps_store_alias() {
        assert!(is_windows_apps_alias(Path::new(
            r"C:\Users\ariya\AppData\Local\Microsoft\WindowsApps\python.exe"
        )));
        assert!(!is_windows_apps_alias(Path::new(r"C:\Python313\python.exe")));
    }

    #[test]
    fn inspects_notes_backup_json_safely() {
        let dir = std::env::temp_dir().join(format!("insane_notes_chk_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let p = dir.join("notes_backup.json");
        fs::write(
            &p,
            r#"{"notes":[{"id":"1","is_deleted":0},{"id":"2","is_deleted":1},{"id":"3"}]}"#,
        )
        .unwrap();
        let st = inspect_notes_backup(&p);
        assert!(st.exists);
        assert!(st.valid_json);
        assert_eq!(st.note_count, 2);
        let _ = fs::remove_dir_all(&dir);
    }
}
