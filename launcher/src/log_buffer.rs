use std::collections::VecDeque;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;

pub const MAX_RING_LINES: usize = 500;
pub const MAX_LOG_FILE_BYTES: u64 = 2 * 1024 * 1024;

#[derive(Debug, Clone)]
struct RingEntry {
    text: String,
    ephemeral_cr: bool,
}

/// Bounded 500-line log ring buffer that understands `\r` partial overwrites
/// (e.g., `[LIVE] Insane...`) so real-time STT previews update cleanly in-place.
pub struct LiveLogBuffer {
    lines: VecDeque<RingEntry>,
    partial_buf: String,
    last_ended_cr: bool,
    version: u64,
}

impl Default for LiveLogBuffer {
    fn default() -> Self {
        Self::new()
    }
}

impl LiveLogBuffer {
    pub fn new() -> Self {
        Self {
            lines: VecDeque::with_capacity(MAX_RING_LINES),
            partial_buf: String::new(),
            last_ended_cr: false,
            version: 0,
        }
    }

    pub fn version(&self) -> u64 {
        self.version
    }

    #[cfg(test)]
    pub fn len(&self) -> usize {
        self.lines.len()
    }

    pub fn clear(&mut self) {
        self.lines.clear();
        self.partial_buf.clear();
        self.last_ended_cr = false;
        self.version = self.version.wrapping_add(1);
    }

    /// Appends one finalized launcher status/event line directly.
    pub fn push_system_line(&mut self, line: impl Into<String>) {
        let s = line.into();
        let trimmed = s.trim_end_matches(['\r', '\n']).to_string();
        if trimmed.is_empty() {
            return;
        }
        if self.lines.back().map(|e| e.ephemeral_cr).unwrap_or(false) {
            self.lines.pop_back();
        }
        self.push_entry(RingEntry {
            text: trimmed,
            ephemeral_cr: false,
        });
        self.version = self.version.wrapping_add(1);
    }

    /// Processes streamed UTF-8 output chunks from `ai_assistant.py`, handling
    /// `\r` in-place live preview updates vs `\n` finalized lines.
    /// Returns any newly finalized lines (suitable for rotating disk log).
    pub fn push_stream_chunk(&mut self, chunk: &str) -> Vec<String> {
        let mut finalized = Vec::new();
        for ch in chunk.chars() {
            if ch == '\r' {
                let text = self.partial_buf.trim_end().to_string();
                self.partial_buf.clear();
                if !text.is_empty() {
                    self.upsert_cr_line(text);
                    self.version = self.version.wrapping_add(1);
                }
                self.last_ended_cr = true;
            } else if ch == '\n' {
                if self.last_ended_cr && self.partial_buf.is_empty() {
                    // Standard `\r\n`: finalize the line already placed at back.
                    if let Some(last) = self.lines.back_mut() {
                        last.ephemeral_cr = false;
                        finalized.push(last.text.clone());
                    }
                } else {
                    let text = std::mem::take(&mut self.partial_buf);
                    if !text.is_empty() {
                        if self.lines.back().map(|e| e.ephemeral_cr).unwrap_or(false) {
                            if let Some(last) = self.lines.back_mut() {
                                last.text = text.clone();
                                last.ephemeral_cr = false;
                            }
                        } else {
                            self.push_entry(RingEntry {
                                text: text.clone(),
                                ephemeral_cr: false,
                            });
                        }
                        finalized.push(text);
                        self.version = self.version.wrapping_add(1);
                    } else if self.lines.back().map(|e| e.ephemeral_cr).unwrap_or(false) {
                        if let Some(last) = self.lines.back_mut() {
                            last.ephemeral_cr = false;
                            finalized.push(last.text.clone());
                        }
                    }
                }
                self.last_ended_cr = false;
            } else {
                self.last_ended_cr = false;
                self.partial_buf.push(ch);
            }
        }
        finalized
    }

    fn upsert_cr_line(&mut self, text: String) {
        if let Some(last) = self.lines.back_mut() {
            if last.ephemeral_cr {
                last.text = text;
                return;
            }
        }
        self.push_entry(RingEntry {
            text,
            ephemeral_cr: true,
        });
    }

    fn push_entry(&mut self, entry: RingEntry) {
        while self.lines.len() >= MAX_RING_LINES {
            self.lines.pop_front();
        }
        self.lines.push_back(entry);
    }

    pub fn render_crlf(&self) -> String {
        let mut out = String::with_capacity(self.lines.len() * 64);
        for (i, entry) in self.lines.iter().enumerate() {
            if i > 0 {
                out.push_str("\r\n");
            }
            out.push_str(&entry.text);
        }
        out
    }

    #[cfg(test)]
    pub fn lines_snapshot(&self) -> Vec<String> {
        self.lines.iter().map(|e| e.text.clone()).collect()
    }
}

/// Rotating file logger (`max_bytes`, 1 backup `.1`).
pub struct RotatingFileLogger {
    path: PathBuf,
    max_bytes: u64,
    writes_since_check: u64,
}

impl RotatingFileLogger {
    pub fn new(path: PathBuf) -> Self {
        Self::with_max_bytes(path, MAX_LOG_FILE_BYTES)
    }

    pub fn with_max_bytes(path: PathBuf, max_bytes: u64) -> Self {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        Self {
            path,
            max_bytes,
            writes_since_check: 0,
        }
    }

    pub fn append_line(&mut self, line: &str) {
        if line.trim().is_empty() {
            return;
        }
        self.writes_since_check = self.writes_since_check.wrapping_add(1);
        if self.writes_since_check % 16 == 1 {
            if let Ok(meta) = fs::metadata(&self.path) {
                if meta.len() >= self.max_bytes {
                    let backup = PathBuf::from(format!("{}.1", self.path.display()));
                    let _ = fs::remove_file(&backup);
                    let _ = fs::rename(&self.path, &backup);
                }
            }
        }
        if let Some(parent) = self.path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(mut f) = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)
        {
            let _ = writeln!(f, "{line}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ring_buffer_handles_cr_overwrite_without_spam_and_caps_500() {
        let mut buf = LiveLogBuffer::new();
        buf.push_stream_chunk("[LIVE] Insane...");
        buf.push_stream_chunk("\r[LIVE] Insane open Chrome\r");
        assert_eq!(buf.len(), 1);
        assert_eq!(buf.lines_snapshot()[0], "[LIVE] Insane open Chrome");

        // Next finalized line supersedes the ephemeral [LIVE] preview cleanly
        let fin = buf.push_stream_chunk("[HEARD] Insane open Chrome\n");
        assert_eq!(fin, vec!["[HEARD] Insane open Chrome".to_string()]);
        assert_eq!(buf.len(), 1);

        for i in 0..550 {
            buf.push_system_line(format!("line {i}"));
        }
        assert_eq!(buf.len(), MAX_RING_LINES);
        assert_eq!(buf.lines_snapshot().first().unwrap(), "line 50");
        assert_eq!(buf.lines_snapshot().last().unwrap(), "line 549");
    }

    #[test]
    fn rotating_file_logger_keeps_single_backup_at_limit() {
        let dir = std::env::temp_dir().join(format!("insane_rot_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let log_path = dir.join("assistant.log");
        let mut logger = RotatingFileLogger::with_max_bytes(log_path.clone(), 120);

        for i in 0..40 {
            logger.append_line(&format!("sample log line number {i:02} padding text"));
        }
        let backup = PathBuf::from(format!("{}.1", log_path.display()));
        assert!(log_path.exists());
        assert!(backup.exists());
        let _ = fs::remove_dir_all(&dir);
    }
}
