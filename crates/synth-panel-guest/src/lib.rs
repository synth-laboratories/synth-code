//! Native zero-dependency Rust guest SDK for the Synth Code `panel-surface.v1` protocol.
//!
//! This crate intentionally depends only on the Rust standard library (`std`) and forbids
//! `unsafe` code (`#![forbid(unsafe_code)]`), allowing native Rust applications (such as
//! Rune panels or local visualizers) to:
//!
//! 1. Read their host-provisioned configuration from `SYNTH_PANEL_*` environment variables
//!    via [`GuestConfig::from_env`].
//! 2. Connect to the host's Unix domain control socket (`SYNTH_PANEL_MUX_SOCK`), authenticate
//!    with their per-panel bearer nonce (`SYNTH_PANEL_NONCE`), receive host [`ControlEvent`]s,
//!    and send structured JSON-line acknowledgments.
//! 3. Publish double-buffered BGRA pixel frames into `SYNTH_PANEL_SHM_PATH` using the exact
//!    24-byte little-endian `SPV1` binary header layout compatible with
//!    `python/synth_code/panel_mux_runner.py` and `python/synth_code/panel_screenshot.py`.

#![forbid(unsafe_code)]

mod json;

use std::env;
use std::fmt;
use std::fs::{File, OpenOptions};
use std::io::{self, ErrorKind, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::os::fd::AsFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

use crate::json::{JsonValue, json_string, parse_json};

/// Wire protocol identifier for Synth Code out-of-process panels.
pub const PANEL_SURFACE_PROTOCOL: &str = "panel-surface.v1";

/// 4-byte SHM header magic (`b"SPV1"`).
pub const PANEL_SURFACE_MAGIC: [u8; 4] = *b"SPV1";

/// Fixed byte length of the `panel-surface.v1` SHM header (`<4sIIIII`).
pub const PANEL_SURFACE_HEADER_LEN: usize = 24;

/// Flag indicating at least one complete frame has been published.
pub const PANEL_SURFACE_FLAG_READY: u32 = 1 << 0;

/// Flag indicating the SHM file uses two alternating frame slots (slot 0 and slot 1).
pub const PANEL_SURFACE_FLAG_DOUBLE_BUFFERED: u32 = 1 << 1;

/// Flag selecting the currently active slot when [`PANEL_SURFACE_FLAG_DOUBLE_BUFFERED`] is set:
/// cleared => slot 0, set => slot 1.
pub const PANEL_SURFACE_FLAG_ACTIVE_BACK: u32 = 1 << 2;

/// Bytes per BGRA pixel.
pub const BGRA_BYTES_PER_PIXEL: usize = 4;

/// Environment variable carrying the panel identifier.
pub const ENV_PANEL_ID: &str = "SYNTH_PANEL_ID";

/// Environment variable carrying the `0o600` SHM framebuffer file path.
pub const ENV_PANEL_SHM_PATH: &str = "SYNTH_PANEL_SHM_PATH";

/// Environment variable carrying the `0o600` Unix domain control socket path, or [`PANEL_MUX_STDIN`].
pub const ENV_PANEL_MUX_SOCK: &str = "SYNTH_PANEL_MUX_SOCK";

/// The value of [`ENV_PANEL_MUX_SOCK`] for a guest whose standard input is the connected control socket.
pub const PANEL_MUX_STDIN: &str = "fd:0";

/// Environment variable carrying the per-panel 256-bit hex bearer nonce.
pub const ENV_PANEL_NONCE: &str = "SYNTH_PANEL_NONCE";

/// Optional environment variable carrying the panel kind (for example `"rune_app"`).
pub const ENV_PANEL_KIND: &str = "SYNTH_PANEL_KIND";

/// Upper bound on buffered UDS control bytes to avoid unbounded allocation on malformed input.
const MAX_CONTROL_BUFFER_BYTES: usize = 1024 * 1024;

/// Upper bound on a single SHM framebuffer file size (matches host `image_attachment_bytes_max`).
const MAX_SHM_TOTAL_BYTES: u64 = 64 * 1024 * 1024;

/// Decoded 24-byte `panel-surface.v1` shared-memory framebuffer header.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SurfaceHeader {
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub seq: u32,
    pub flags: u32,
}

impl SurfaceHeader {
    /// Encode this header into the exact 24-byte little-endian `SPV1` wire layout (`<4sIIIII`).
    #[must_use]
    pub fn encode(&self) -> [u8; PANEL_SURFACE_HEADER_LEN] {
        let mut out = [0u8; PANEL_SURFACE_HEADER_LEN];
        out[0..4].copy_from_slice(&PANEL_SURFACE_MAGIC);
        out[4..8].copy_from_slice(&self.width.to_le_bytes());
        out[8..12].copy_from_slice(&self.height.to_le_bytes());
        out[12..16].copy_from_slice(&self.stride.to_le_bytes());
        out[16..20].copy_from_slice(&self.seq.to_le_bytes());
        out[20..24].copy_from_slice(&self.flags.to_le_bytes());
        out
    }

    /// Decode a 24-byte `SPV1` little-endian header.
    pub fn decode(bytes: &[u8]) -> io::Result<Self> {
        if bytes.len() < PANEL_SURFACE_HEADER_LEN {
            return Err(io::Error::new(
                ErrorKind::UnexpectedEof,
                "panel-surface.v1 header is shorter than 24 bytes",
            ));
        }
        if bytes[0..4] != PANEL_SURFACE_MAGIC {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "invalid panel-surface.v1 header magic",
            ));
        }
        let width = read_u32_le(bytes, 4)?;
        let height = read_u32_le(bytes, 8)?;
        let stride = read_u32_le(bytes, 12)?;
        let seq = read_u32_le(bytes, 16)?;
        let flags = read_u32_le(bytes, 20)?;
        Ok(Self {
            width,
            height,
            stride,
            seq,
            flags,
        })
    }

    /// Return the active double-buffer slot index (`0` or `1`).
    #[must_use]
    pub fn active_slot(&self) -> u64 {
        if (self.flags & PANEL_SURFACE_FLAG_DOUBLE_BUFFERED) != 0
            && (self.flags & PANEL_SURFACE_FLAG_ACTIVE_BACK) != 0
        {
            1
        } else {
            0
        }
    }
}

/// Consistent BGRA frame read back from a `panel-surface.v1` SHM file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SurfaceFrame {
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub seq: u32,
    pub flags: u32,
    pub bgra: Vec<u8>,
}

/// Host-provisioned guest configuration read from `SYNTH_PANEL_*` environment variables.
#[derive(Clone, PartialEq, Eq)]
pub struct GuestConfig {
    pub panel_id: String,
    pub shm_path: PathBuf,
    pub mux_sock: PathBuf,
    pub nonce: String,
    pub panel_kind: Option<String>,
}

impl fmt::Debug for GuestConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("GuestConfig")
            .field("panel_id", &self.panel_id)
            .field("shm_path", &self.shm_path)
            .field("mux_sock", &self.mux_sock)
            .field("nonce", &"[REDACTED]")
            .field("panel_kind", &self.panel_kind)
            .finish()
    }
}

impl GuestConfig {
    /// Load guest configuration from the current process environment.
    pub fn from_env() -> io::Result<Self> {
        Self::from_lookup(|key| env::var(key).ok())
    }

    /// Load guest configuration from a custom key lookup function (useful for unit tests).
    pub fn from_lookup<F>(lookup: F) -> io::Result<Self>
    where
        F: Fn(&str) -> Option<String>,
    {
        let panel_id = require_non_empty(&lookup, ENV_PANEL_ID)?;
        let shm_path = PathBuf::from(require_non_empty(&lookup, ENV_PANEL_SHM_PATH)?);
        let mux_sock = PathBuf::from(require_non_empty(&lookup, ENV_PANEL_MUX_SOCK)?);
        let nonce = require_non_empty(&lookup, ENV_PANEL_NONCE)?;
        let panel_kind = lookup(ENV_PANEL_KIND)
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty());

        Ok(Self {
            panel_id,
            shm_path,
            mux_sock,
            nonce,
            panel_kind,
        })
    }
}

/// Structured interactive input event decoded from [`ControlEvent::Input`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InputEvent {
    PointerDown {
        x: i32,
        y: i32,
        button: Option<String>,
    },
    PointerUp {
        x: i32,
        y: i32,
        button: Option<String>,
    },
    PointerMove {
        x: i32,
        y: i32,
    },
    KeyDown {
        key: String,
        text: Option<String>,
    },
    KeyUp {
        key: String,
    },
    Unknown {
        event_type: Option<String>,
        raw: String,
    },
}

impl InputEvent {
    /// Parse a JSON object string (from [`ControlEvent::Input`]'s `payload`) into a typed [`InputEvent`].
    #[must_use]
    pub fn parse_payload(payload: &str) -> Self {
        let Ok(parsed) = parse_json(payload) else {
            return Self::Unknown {
                event_type: None,
                raw: payload.to_string(),
            };
        };
        let event_type = parsed
            .get("event_type")
            .or_else(|| parsed.get("kind"))
            .and_then(JsonValue::as_str)
            .map(ToString::to_string);

        match event_type.as_deref() {
            Some("pointer_down" | "click") => {
                match (
                    parsed.get("x").and_then(json_as_i32),
                    parsed.get("y").and_then(json_as_i32),
                ) {
                    (Some(x), Some(y)) => Self::PointerDown {
                        x,
                        y,
                        button: parsed.get("button").and_then(json_as_button_string),
                    },
                    _ => Self::Unknown {
                        event_type,
                        raw: payload.to_string(),
                    },
                }
            }
            Some("pointer_up") => {
                match (
                    parsed.get("x").and_then(json_as_i32),
                    parsed.get("y").and_then(json_as_i32),
                ) {
                    (Some(x), Some(y)) => Self::PointerUp {
                        x,
                        y,
                        button: parsed.get("button").and_then(json_as_button_string),
                    },
                    _ => Self::Unknown {
                        event_type,
                        raw: payload.to_string(),
                    },
                }
            }
            Some("pointer_move") => {
                match (
                    parsed.get("x").and_then(json_as_i32),
                    parsed.get("y").and_then(json_as_i32),
                ) {
                    (Some(x), Some(y)) => Self::PointerMove { x, y },
                    _ => Self::Unknown {
                        event_type,
                        raw: payload.to_string(),
                    },
                }
            }
            Some("key_down") => {
                let key = parsed
                    .get("key")
                    .and_then(JsonValue::as_str)
                    .filter(|s| !s.is_empty())
                    .map(ToString::to_string);
                match key {
                    Some(k) => Self::KeyDown {
                        key: k,
                        text: parsed
                            .get("text")
                            .and_then(JsonValue::as_str)
                            .map(ToString::to_string),
                    },
                    None => Self::Unknown {
                        event_type,
                        raw: payload.to_string(),
                    },
                }
            }
            Some("key_up") => {
                let key = parsed
                    .get("key")
                    .and_then(JsonValue::as_str)
                    .filter(|s| !s.is_empty())
                    .map(ToString::to_string);
                match key {
                    Some(k) => Self::KeyUp { key: k },
                    None => Self::Unknown {
                        event_type,
                        raw: payload.to_string(),
                    },
                }
            }
            _ => Self::Unknown {
                event_type,
                raw: payload.to_string(),
            },
        }
    }
}

/// Control events sent from the Synth Code host to the guest over `SYNTH_PANEL_MUX_SOCK`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ControlEvent {
    VisibilityChanged { visibility: String, throttled: bool },
    Resize { width: u32, height: u32 },
    Input { payload: String },
    SnapshotRequest,
    Shutdown,
    Unknown(String),
}

impl ControlEvent {
    /// Parse a single newline-stripped JSON control line into a [`ControlEvent`].
    #[must_use]
    pub fn parse_json_line(line: &str) -> Self {
        let (event, _request_id) = parse_control_line_with_meta(line);
        event
    }

    /// Decode a [`ControlEvent::Input`] payload into a structured [`InputEvent`].
    #[must_use]
    pub fn parse_input_event(&self) -> Option<InputEvent> {
        match self {
            Self::Input { payload } => Some(InputEvent::parse_payload(payload)),
            _ => None,
        }
    }
}

/// Connected `panel-surface.v1` native Rust guest client.
pub struct PanelGuest {
    config: GuestConfig,
    stream: UnixStream,
    read_buf: Vec<u8>,
    visibility: String,
    throttled: bool,
    last_seq: u64,
    last_snapshot_request_id: Option<String>,
    eof: bool,
}

impl PanelGuest {
    /// Load [`GuestConfig::from_env`] and connect to the host `panel-surface.v1` UDS socket.
    pub fn connect_from_env() -> io::Result<Self> {
        let config = GuestConfig::from_env()?;
        Self::connect(config)
    }

    /// Connect to the host `panel-surface.v1` UDS socket and immediately send the `hello` handshake.
    pub fn connect(config: GuestConfig) -> io::Result<Self> {
        let stream = if config.mux_sock.as_os_str() == PANEL_MUX_STDIN {
            UnixStream::from(io::stdin().as_fd().try_clone_to_owned()?)
        } else {
            UnixStream::connect(&config.mux_sock)?
        };
        let mut guest = Self {
            config,
            stream,
            read_buf: Vec::with_capacity(4096),
            visibility: "hidden_warm".to_string(),
            throttled: true,
            last_seq: 0,
            last_snapshot_request_id: None,
            eof: false,
        };
        guest.send_hello()?;
        Ok(guest)
    }

    /// Access the guest's [`GuestConfig`].
    #[must_use]
    pub fn config(&self) -> &GuestConfig {
        &self.config
    }

    /// Return the latest panel visibility reported by the host (defaults to `"hidden_warm"`).
    #[must_use]
    pub fn visibility(&self) -> &str {
        &self.visibility
    }

    /// Return `true` when the panel is hidden/minimized or idle-throttled by the host.
    ///
    /// Native Rust / Rune panels can check this helper on every render tick to automatically
    /// drop to a low-frequency idle tick cadence whenever hidden.
    #[must_use]
    pub fn is_hidden_warm(&self) -> bool {
        self.throttled || self.visibility == "hidden_warm" || self.visibility == "minimized"
    }

    /// Return the explicit idle-throttle flag from the most recent `visibility_changed` event.
    #[must_use]
    pub fn is_throttled(&self) -> bool {
        self.throttled
    }

    /// Return the sequence number of the last frame published by this guest instance.
    #[must_use]
    pub fn last_frame_seq(&self) -> u64 {
        self.last_seq
    }

    /// Atomically publish a BGRA pixel buffer into `SYNTH_PANEL_SHM_PATH` using double-buffering
    /// and notify the host with a `frame_ready` UDS control message.
    ///
    /// Returns the monotonically increasing frame sequence number.
    pub fn publish_bgra_frame(&mut self, width: u32, height: u32, bgra: &[u8]) -> io::Result<u64> {
        let seq = write_shm_bgra_frame(&self.config.shm_path, width, height, bgra)?;
        self.last_seq = seq;
        let line = format!(
            "{{\"protocol\":{},\"type\":\"frame_ready\",\"panel_id\":{},\"seq\":{},\"width\":{},\"height\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            seq,
            width,
            height,
        );
        self.write_control_line(&line)?;
        Ok(seq)
    }

    /// Poll for the next [`ControlEvent`] from the host UDS socket.
    ///
    /// - Pass `Some(Duration::ZERO)` for a non-blocking poll.
    /// - Pass `Some(duration)` to wait up to `duration` for the next message.
    /// - Pass `None` to block until an event arrives or the host closes the connection.
    ///
    /// Returns `Ok(None)` when no complete event is available before the timeout expires.
    pub fn poll_event(&mut self, timeout: Option<Duration>) -> io::Result<Option<ControlEvent>> {
        if let Some(event) = self.take_buffered_event() {
            return Ok(Some(event));
        }
        if self.eof {
            return Ok(None);
        }

        let nonblocking = matches!(timeout, Some(d) if d.is_zero());
        self.stream.set_nonblocking(nonblocking)?;
        if !nonblocking {
            self.stream.set_read_timeout(timeout)?;
        }

        let mut chunk = [0u8; 4096];
        loop {
            match self.stream.read(&mut chunk) {
                Ok(0) => {
                    self.eof = true;
                    if let Some(event) = self.take_trailing_partial_event() {
                        return Ok(Some(event));
                    }
                    return Ok(Some(ControlEvent::Shutdown));
                }
                Ok(n) => {
                    if self.read_buf.len().saturating_add(n) > MAX_CONTROL_BUFFER_BYTES {
                        return Err(io::Error::new(
                            ErrorKind::InvalidData,
                            "control message exceeded maximum buffer size",
                        ));
                    }
                    self.read_buf.extend_from_slice(&chunk[..n]);
                    if let Some(event) = self.take_buffered_event() {
                        return Ok(Some(event));
                    }
                    if nonblocking {
                        return Ok(None);
                    }
                }
                Err(err) if err.kind() == ErrorKind::Interrupted => continue,
                Err(err)
                    if matches!(err.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) =>
                {
                    return Ok(None);
                }
                Err(err) => return Err(err),
            }
        }
    }

    /// Send a `visibility_ack` response back to the host after applying a visibility change.
    pub fn send_visibility_ack(
        &mut self,
        visibility: &str,
        throttled: bool,
        tick_ms: u64,
    ) -> io::Result<()> {
        let line = format!(
            "{{\"protocol\":{},\"type\":\"visibility_ack\",\"panel_id\":{},\"visibility\":{},\"throttled\":{},\"tick_ms\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            json_string(visibility),
            throttled,
            tick_ms,
        );
        self.write_control_line(&line)
    }

    /// Send a `snapshot_ack` response containing a valid JSON object string for `"state"`.
    pub fn send_snapshot_ack_json(&mut self, state_json_object: &str) -> io::Result<()> {
        let trimmed = state_json_object.trim();
        let state_obj = if trimmed.starts_with('{') && trimmed.ends_with('}') {
            trimmed
        } else {
            "{}"
        };
        let req_id_json = match &self.last_snapshot_request_id {
            Some(id) => json_string(id),
            None => "null".to_string(),
        };
        let line = format!(
            "{{\"protocol\":{},\"type\":\"snapshot_ack\",\"panel_id\":{},\"request_id\":{},\"seq\":{},\"state\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            req_id_json,
            self.last_seq,
            state_obj,
        );
        self.write_control_line(&line)
    }

    /// Send a structured `state` update containing a valid JSON object string for `"state"`.
    pub fn send_state_json(&mut self, state_json_object: &str) -> io::Result<()> {
        let trimmed = state_json_object.trim();
        if !trimmed.starts_with('{') || !trimmed.ends_with('}') {
            return Err(io::Error::new(
                ErrorKind::InvalidInput,
                "state_json_object must be a JSON object",
            ));
        }
        let line = format!(
            "{{\"protocol\":{},\"type\":\"state\",\"panel_id\":{},\"state\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            trimmed,
        );
        self.write_control_line(&line)
    }

    /// Send a structured `state_update` acknowledgment containing a valid JSON object string
    /// for `"state"` and the latest published frame sequence number (`"seq"`).
    pub fn send_state_update_json(&mut self, state_json_object: &str) -> io::Result<()> {
        let trimmed = state_json_object.trim();
        if !trimmed.starts_with('{') || !trimmed.ends_with('}') {
            return Err(io::Error::new(
                ErrorKind::InvalidInput,
                "state_json_object must be a JSON object",
            ));
        }
        let line = format!(
            "{{\"protocol\":{},\"type\":\"state_update\",\"panel_id\":{},\"seq\":{},\"state\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            self.last_seq,
            trimmed,
        );
        self.write_control_line(&line)
    }

    /// Send an arbitrary single-line JSON payload to the host.
    pub fn send_raw_json_line(&mut self, json_line: &str) -> io::Result<()> {
        let cleaned = json_line.trim_end_matches(['\r', '\n']);
        let mut owned = String::with_capacity(cleaned.len() + 1);
        owned.push_str(cleaned);
        owned.push('\n');
        self.write_control_line(&owned)
    }

    fn send_hello(&mut self) -> io::Result<()> {
        let line = format!(
            "{{\"protocol\":{},\"type\":\"hello\",\"panel_id\":{},\"nonce\":{},\"pid\":{}}}\n",
            json_string(PANEL_SURFACE_PROTOCOL),
            json_string(&self.config.panel_id),
            json_string(&self.config.nonce),
            std::process::id(),
        );
        self.write_control_line(&line)
    }

    fn write_control_line(&mut self, line: &str) -> io::Result<()> {
        self.stream.write_all(line.as_bytes())?;
        self.stream.flush()
    }

    fn take_buffered_event(&mut self) -> Option<ControlEvent> {
        loop {
            let nl_pos = self.read_buf.iter().position(|&b| b == b'\n')?;
            let line_bytes: Vec<u8> = self.read_buf.drain(..=nl_pos).collect();
            let raw = String::from_utf8_lossy(&line_bytes);
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                continue;
            }
            return Some(self.apply_parsed_line(trimmed));
        }
    }

    fn take_trailing_partial_event(&mut self) -> Option<ControlEvent> {
        if self.read_buf.is_empty() {
            return None;
        }
        let remaining = std::mem::take(&mut self.read_buf);
        let raw = String::from_utf8_lossy(&remaining);
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return None;
        }
        Some(self.apply_parsed_line(trimmed))
    }

    fn apply_parsed_line(&mut self, trimmed: &str) -> ControlEvent {
        let (event, req_id) = parse_control_line_with_meta(trimmed);
        match &event {
            ControlEvent::VisibilityChanged {
                visibility,
                throttled,
            } => {
                self.visibility = visibility.clone();
                self.throttled = *throttled;
            }
            ControlEvent::SnapshotRequest => {
                self.last_snapshot_request_id = req_id;
            }
            _ => {}
        }
        event
    }
}

/// Write a `panel-surface.v1` BGRA frame into `shm_path` using double-buffering and pure safe
/// `std::fs::OpenOptions` + `Seek`/`Write` (zero `unsafe`).
///
/// The inactive buffer slot is completely written and flushed before the 24-byte `SPV1` header
/// at offset `0` is updated in a single write, matching `python/synth_code/panel_mux_runner.py`.
pub fn write_shm_bgra_frame(
    shm_path: &Path,
    width: u32,
    height: u32,
    bgra: &[u8],
) -> io::Result<u64> {
    if width == 0 || height == 0 {
        return Err(io::Error::new(
            ErrorKind::InvalidInput,
            "frame width and height must be positive",
        ));
    }
    let stride_u32 = width.checked_mul(BGRA_BYTES_PER_PIXEL as u32).ok_or_else(|| {
        io::Error::new(ErrorKind::InvalidInput, "frame stride overflowed u32")
    })?;
    let frame_size_u64 = u64::from(stride_u32)
        .checked_mul(u64::from(height))
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "frame size overflowed u64"))?;
    let frame_size_usize = usize::try_from(frame_size_u64).map_err(|_| {
        io::Error::new(ErrorKind::InvalidInput, "frame size exceeds platform usize")
    })?;
    if bgra.len() != frame_size_usize {
        return Err(io::Error::new(
            ErrorKind::InvalidInput,
            format!(
                "BGRA payload length {} must equal stride * height ({})",
                bgra.len(),
                frame_size_usize
            ),
        ));
    }

    let header_len_u64 = PANEL_SURFACE_HEADER_LEN as u64;
    let total_size = frame_size_u64
        .checked_mul(2)
        .and_then(|slots| slots.checked_add(header_len_u64))
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "SHM total size overflowed u64"))?;
    if total_size > MAX_SHM_TOTAL_BYTES {
        return Err(io::Error::new(
            ErrorKind::InvalidInput,
            format!(
                "SHM framebuffer size {} exceeds limit {}",
                total_size, MAX_SHM_TOTAL_BYTES
            ),
        ));
    }

    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(shm_path)?;

    let cur_size = file.metadata()?.len();
    let (prev_seq, prev_flags) = read_existing_header_state(&mut file, cur_size)?;
    if cur_size < total_size {
        file.set_len(total_size)?;
    }

    let next_seq_u64 = u64::from(prev_seq) + 1;
    let next_seq_u32 = u32::try_from(next_seq_u64).map_err(|_| {
        io::Error::new(
            ErrorKind::InvalidData,
            "panel-surface.v1 sequence number overflowed u32",
        )
    })?;

    let prev_active = (prev_flags & PANEL_SURFACE_FLAG_ACTIVE_BACK) != 0;
    let write_slot: u64 = if prev_active { 0 } else { 1 };
    let mut new_flags = PANEL_SURFACE_FLAG_READY | PANEL_SURFACE_FLAG_DOUBLE_BUFFERED;
    if write_slot == 1 {
        new_flags |= PANEL_SURFACE_FLAG_ACTIVE_BACK;
    }

    let pixel_offset = header_len_u64
        .checked_add(
            write_slot
                .checked_mul(frame_size_u64)
                .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "pixel offset overflow"))?,
        )
        .ok_or_else(|| io::Error::new(ErrorKind::InvalidInput, "pixel offset overflow"))?;

    // 1. Write the full BGRA payload into the inactive slot first.
    file.seek(SeekFrom::Start(pixel_offset))?;
    file.write_all(bgra)?;
    file.flush()?;

    // 2. Flip the 24-byte header atomically in a single write after pixels are in place.
    let header = SurfaceHeader {
        width,
        height,
        stride: stride_u32,
        seq: next_seq_u32,
        flags: new_flags,
    };
    let encoded_hdr = header.encode();
    file.seek(SeekFrom::Start(0))?;
    file.write_all(&encoded_hdr)?;
    file.flush()?;

    Ok(next_seq_u64)
}

/// Read a consistent BGRA frame from a `panel-surface.v1` SHM file (safe Rust counterpart to
/// Python's `read_shm_bgra_frame`).
pub fn read_shm_bgra_frame(shm_path: &Path) -> io::Result<SurfaceFrame> {
    let mut file = File::open(shm_path)?;
    let file_len = file.metadata()?.len();
    if file_len < PANEL_SURFACE_HEADER_LEN as u64 {
        return Err(io::Error::new(
            ErrorKind::UnexpectedEof,
            "SHM surface file is smaller than panel-surface.v1 header",
        ));
    }
    if file_len > MAX_SHM_TOTAL_BYTES {
        return Err(io::Error::new(
            ErrorKind::InvalidData,
            "SHM surface file exceeds maximum allowed size",
        ));
    }

    for _attempt in 0..4 {
        let mut raw_before = [0u8; PANEL_SURFACE_HEADER_LEN];
        file.seek(SeekFrom::Start(0))?;
        file.read_exact(&mut raw_before)?;
        let hdr_before = SurfaceHeader::decode(&raw_before)?;

        if (hdr_before.flags & PANEL_SURFACE_FLAG_READY) == 0 {
            return Err(io::Error::new(
                ErrorKind::WouldBlock,
                "panel-surface.v1 framebuffer has no ready frame yet",
            ));
        }
        let min_stride = hdr_before
            .width
            .checked_mul(BGRA_BYTES_PER_PIXEL as u32)
            .ok_or_else(|| io::Error::new(ErrorKind::InvalidData, "header width overflow"))?;
        if hdr_before.width == 0 || hdr_before.height == 0 || hdr_before.stride < min_stride {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "invalid panel-surface.v1 framebuffer dimensions",
            ));
        }

        let frame_size_u64 = u64::from(hdr_before.stride)
            .checked_mul(u64::from(hdr_before.height))
            .ok_or_else(|| io::Error::new(ErrorKind::InvalidData, "frame size overflow"))?;
        let slot = hdr_before.active_slot();
        let offset = (PANEL_SURFACE_HEADER_LEN as u64)
            .checked_add(
                slot.checked_mul(frame_size_u64)
                    .ok_or_else(|| io::Error::new(ErrorKind::InvalidData, "slot offset overflow"))?,
            )
            .ok_or_else(|| io::Error::new(ErrorKind::InvalidData, "slot offset overflow"))?;
        let end = offset
            .checked_add(frame_size_u64)
            .ok_or_else(|| io::Error::new(ErrorKind::InvalidData, "frame end overflow"))?;
        if end > file_len {
            return Err(io::Error::new(
                ErrorKind::UnexpectedEof,
                "SHM file truncated for active frame slot",
            ));
        }

        let frame_size = usize::try_from(frame_size_u64).map_err(|_| {
            io::Error::new(ErrorKind::InvalidData, "frame size exceeds platform usize")
        })?;
        let mut bgra = vec![0u8; frame_size];
        file.seek(SeekFrom::Start(offset))?;
        file.read_exact(&mut bgra)?;

        let mut raw_after = [0u8; PANEL_SURFACE_HEADER_LEN];
        file.seek(SeekFrom::Start(0))?;
        file.read_exact(&mut raw_after)?;
        let hdr_after = SurfaceHeader::decode(&raw_after)?;

        if hdr_after.seq == hdr_before.seq && hdr_after.flags == hdr_before.flags {
            return Ok(SurfaceFrame {
                width: hdr_before.width,
                height: hdr_before.height,
                stride: hdr_before.stride,
                seq: hdr_before.seq,
                flags: hdr_before.flags,
                bgra,
            });
        }
    }

    Err(io::Error::new(
        ErrorKind::WouldBlock,
        "SHM framebuffer changed concurrently during read",
    ))
}

fn read_existing_header_state(file: &mut File, cur_size: u64) -> io::Result<(u32, u32)> {
    if cur_size < PANEL_SURFACE_HEADER_LEN as u64 {
        return Ok((0, 0));
    }
    let mut raw = [0u8; PANEL_SURFACE_HEADER_LEN];
    file.seek(SeekFrom::Start(0))?;
    file.read_exact(&mut raw)?;
    match SurfaceHeader::decode(&raw) {
        Ok(hdr) => Ok((hdr.seq, hdr.flags)),
        Err(_) => Ok((0, 0)),
    }
}

fn read_u32_le(bytes: &[u8], offset: usize) -> io::Result<u32> {
    let slice = bytes.get(offset..offset + 4).ok_or_else(|| {
        io::Error::new(ErrorKind::UnexpectedEof, "truncated u32 field in header")
    })?;
    let arr: [u8; 4] = slice
        .try_into()
        .map_err(|_| io::Error::new(ErrorKind::InvalidData, "invalid u32 slice length"))?;
    Ok(u32::from_le_bytes(arr))
}

fn require_non_empty<F>(lookup: &F, key: &str) -> io::Result<String>
where
    F: Fn(&str) -> Option<String>,
{
    match lookup(key) {
        Some(value) => {
            let trimmed = value.trim();
            if trimmed.is_empty() {
                Err(io::Error::new(
                    ErrorKind::InvalidInput,
                    format!("environment variable {key} must not be empty"),
                ))
            } else {
                Ok(trimmed.to_string())
            }
        }
        None => Err(io::Error::new(
            ErrorKind::NotFound,
            format!("missing required environment variable {key}"),
        )),
    }
}

fn json_as_i32(value: &JsonValue) -> Option<i32> {
    match value {
        JsonValue::Number(n)
            if n.is_finite() && *n >= f64::from(i32::MIN) && *n <= f64::from(i32::MAX) =>
        {
            Some(n.round() as i32)
        }
        _ => None,
    }
}

fn json_as_button_string(value: &JsonValue) -> Option<String> {
    match value {
        JsonValue::String(s) if !s.is_empty() => Some(s.clone()),
        JsonValue::Number(n) if n.is_finite() => Some(format!("{}", n.round() as i64)),
        _ => None,
    }
}

fn parse_control_line_with_meta(line: &str) -> (ControlEvent, Option<String>) {
    let Ok(parsed) = parse_json(line) else {
        return (ControlEvent::Unknown(line.to_string()), None);
    };
    let Some(msg_type) = parsed.get("type").and_then(JsonValue::as_str) else {
        return (ControlEvent::Unknown(line.to_string()), None);
    };

    match msg_type {
        "visibility_changed" => {
            let visibility = parsed
                .get("visibility")
                .and_then(JsonValue::as_str)
                .unwrap_or("hidden_warm")
                .to_string();
            let throttled = parsed
                .get("idle_throttle")
                .and_then(JsonValue::as_bool)
                .or_else(|| parsed.get("throttled").and_then(JsonValue::as_bool))
                .unwrap_or(visibility != "visible");
            (
                ControlEvent::VisibilityChanged {
                    visibility,
                    throttled,
                },
                None,
            )
        }
        "resize" => {
            let width = parsed.get("width").and_then(JsonValue::as_u32);
            let height = parsed.get("height").and_then(JsonValue::as_u32);
            match (width, height) {
                (Some(w), Some(h)) if w > 0 && h > 0 => (
                    ControlEvent::Resize {
                        width: w,
                        height: h,
                    },
                    None,
                ),
                _ => (ControlEvent::Unknown(line.to_string()), None),
            }
        }
        "input" => {
            let payload = parsed
                .get("event")
                .or_else(|| parsed.get("payload"))
                .map_or_else(|| line.to_string(), JsonValue::to_json_string);
            (ControlEvent::Input { payload }, None)
        }
        "snapshot_request" => {
            let request_id = parsed
                .get("request_id")
                .and_then(JsonValue::as_str)
                .map(ToString::to_string);
            (ControlEvent::SnapshotRequest, request_id)
        }
        "shutdown" => (ControlEvent::Shutdown, None),
        _ => (ControlEvent::Unknown(line.to_string()), None),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::os::unix::net::UnixListener;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::thread;

    static TEST_COUNTER: AtomicU64 = AtomicU64::new(0);

    fn temp_dir_for_test(label: &str) -> io::Result<PathBuf> {
        let id = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir = env::temp_dir().join(format!(
            "spg-{}-{}-{}",
            label,
            std::process::id(),
            id
        ));
        std::fs::create_dir_all(&dir)?;
        Ok(dir)
    }

    #[test]
    fn header_encode_decode_matches_spv1_wire_layout() -> io::Result<()> {
        let hdr = SurfaceHeader {
            width: 320,
            height: 200,
            stride: 1280,
            seq: 42,
            flags: PANEL_SURFACE_FLAG_READY
                | PANEL_SURFACE_FLAG_DOUBLE_BUFFERED
                | PANEL_SURFACE_FLAG_ACTIVE_BACK,
        };
        let encoded = hdr.encode();
        assert_eq!(encoded.len(), 24);
        assert_eq!(&encoded[0..4], b"SPV1");
        assert_eq!(&encoded[4..8], &320u32.to_le_bytes());
        assert_eq!(&encoded[8..12], &200u32.to_le_bytes());
        assert_eq!(&encoded[12..16], &1280u32.to_le_bytes());
        assert_eq!(&encoded[16..20], &42u32.to_le_bytes());
        assert_eq!(&encoded[20..24], &7u32.to_le_bytes());

        let decoded = SurfaceHeader::decode(&encoded)?;
        assert_eq!(decoded, hdr);
        assert_eq!(decoded.active_slot(), 1);

        // Bad magic and short slices are rejected cleanly.
        let mut bad = encoded;
        bad[0] = b'X';
        assert!(SurfaceHeader::decode(&bad).is_err());
        assert!(SurfaceHeader::decode(&encoded[..12]).is_err());
        Ok(())
    }

    #[test]
    fn shm_double_buffer_write_and_read_round_trip() -> io::Result<()> {
        let dir = temp_dir_for_test("shm")?;
        let shm_path = dir.join("surface.shm");

        // Pre-seed host initial 24-byte header (seq=0, flags=0), exactly like PanelSurfaceChannel.
        let init_hdr = SurfaceHeader {
            width: 8,
            height: 4,
            stride: 32,
            seq: 0,
            flags: 0,
        };
        std::fs::write(&shm_path, init_hdr.encode())?;

        // Frame 1: solid red in BGRA (B=10, G=20, R=240, A=255) -> writes slot 1.
        let frame1_px: Vec<u8> = [10u8, 20, 240, 255].repeat(8 * 4);
        let seq1 = write_shm_bgra_frame(&shm_path, 8, 4, &frame1_px)?;
        assert_eq!(seq1, 1);

        let read1 = read_shm_bgra_frame(&shm_path)?;
        assert_eq!(read1.width, 8);
        assert_eq!(read1.height, 4);
        assert_eq!(read1.stride, 32);
        assert_eq!(read1.seq, 1);
        assert_eq!(
            read1.flags,
            PANEL_SURFACE_FLAG_READY
                | PANEL_SURFACE_FLAG_DOUBLE_BUFFERED
                | PANEL_SURFACE_FLAG_ACTIVE_BACK
        );
        assert_eq!(read1.bgra, frame1_px);

        // Frame 2: solid emerald in BGRA (B=80, G=220, R=20, A=255) -> alternates to slot 0.
        let frame2_px: Vec<u8> = [80u8, 220, 20, 255].repeat(8 * 4);
        let seq2 = write_shm_bgra_frame(&shm_path, 8, 4, &frame2_px)?;
        assert_eq!(seq2, 2);

        let read2 = read_shm_bgra_frame(&shm_path)?;
        assert_eq!(read2.seq, 2);
        assert_eq!(
            read2.flags,
            PANEL_SURFACE_FLAG_READY | PANEL_SURFACE_FLAG_DOUBLE_BUFFERED
        );
        assert_eq!(read2.bgra, frame2_px);

        // Frame 3: resize larger (16x8) -> grows file and alternates back to slot 1.
        let frame3_px: Vec<u8> = [230u8, 40, 15, 255].repeat(16 * 8);
        let seq3 = write_shm_bgra_frame(&shm_path, 16, 8, &frame3_px)?;
        assert_eq!(seq3, 3);
        let read3 = read_shm_bgra_frame(&shm_path)?;
        assert_eq!((read3.width, read3.height, read3.stride, read3.seq), (16, 8, 64, 3));
        assert_eq!(read3.bgra, frame3_px);

        // Invalid input checks.
        assert!(write_shm_bgra_frame(&shm_path, 0, 4, &[]).is_err());
        assert!(write_shm_bgra_frame(&shm_path, 4, 4, &[0u8; 8]).is_err());

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[test]
    fn guest_config_from_lookup_and_redacted_debug() -> io::Result<()> {
        let nonce_val = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let cfg = GuestConfig::from_lookup(|key| match key {
            ENV_PANEL_ID => Some("demo-panel".to_string()),
            ENV_PANEL_SHM_PATH => Some("/tmp/demo.shm".to_string()),
            ENV_PANEL_MUX_SOCK => Some("/tmp/demo.sock".to_string()),
            ENV_PANEL_NONCE => Some(nonce_val.to_string()),
            ENV_PANEL_KIND => Some("rune_app".to_string()),
            _ => None,
        })?;
        assert_eq!(cfg.panel_id, "demo-panel");
        assert_eq!(cfg.shm_path, PathBuf::from("/tmp/demo.shm"));
        assert_eq!(cfg.mux_sock, PathBuf::from("/tmp/demo.sock"));
        assert_eq!(cfg.panel_kind.as_deref(), Some("rune_app"));

        // Debug representation must never leak the bearer nonce.
        let debug_str = format!("{cfg:?}");
        assert!(!debug_str.contains(nonce_val));
        assert!(debug_str.contains("[REDACTED]"));

        // Missing required variable fails cleanly.
        let missing = GuestConfig::from_lookup(|_| None);
        assert!(missing.is_err());
        Ok(())
    }

    #[test]
    fn control_event_parsing_covers_all_protocol_variants() {
        assert_eq!(
            ControlEvent::parse_json_line(
                r#"{"protocol":"panel-surface.v1","type":"visibility_changed","visibility":"hidden_warm","idle_throttle":true}"#
            ),
            ControlEvent::VisibilityChanged {
                visibility: "hidden_warm".to_string(),
                throttled: true,
            }
        );
        assert_eq!(
            ControlEvent::parse_json_line(
                r#"{"type":"visibility_changed","visibility":"visible","idle_throttle":false}"#
            ),
            ControlEvent::VisibilityChanged {
                visibility: "visible".to_string(),
                throttled: false,
            }
        );
        assert_eq!(
            ControlEvent::parse_json_line(r#"{"type":"resize","width":640,"height":360}"#),
            ControlEvent::Resize {
                width: 640,
                height: 360,
            }
        );
        assert_eq!(
            ControlEvent::parse_json_line(
                r#"{"type":"input","event":{"kind":"click","x":12,"y":34}}"#
            ),
            ControlEvent::Input {
                payload: r#"{"kind":"click","x":12,"y":34}"#.to_string(),
            }
        );
        let typed_input = ControlEvent::parse_json_line(
            r#"{"type":"input","payload":{"event_type":"pointer_down","x":120,"y":80,"button":"left"}}"#,
        );
        assert_eq!(
            typed_input.parse_input_event(),
            Some(InputEvent::PointerDown {
                x: 120,
                y: 80,
                button: Some("left".to_string()),
            })
        );
        let key_input = ControlEvent::parse_json_line(
            r#"{"type":"input","payload":{"event_type":"key_down","key":"m","text":"m"}}"#,
        );
        assert_eq!(
            key_input.parse_input_event(),
            Some(InputEvent::KeyDown {
                key: "m".to_string(),
                text: Some("m".to_string()),
            })
        );
        assert_eq!(
            ControlEvent::parse_json_line(
                r#"{"type":"snapshot_request","request_id":"snap-1234"}"#
            ),
            ControlEvent::SnapshotRequest
        );
        assert_eq!(
            ControlEvent::parse_json_line(r#"{"type":"shutdown"}"#),
            ControlEvent::Shutdown
        );
        assert_eq!(
            ControlEvent::parse_json_line(r#"{"type":"custom_ping","v":1}"#),
            ControlEvent::Unknown(r#"{"type":"custom_ping","v":1}"#.to_string())
        );
        assert_eq!(
            ControlEvent::parse_json_line("not valid json"),
            ControlEvent::Unknown("not valid json".to_string())
        );
    }

    #[test]
    fn uds_panel_guest_round_trip_and_visibility_throttle() -> io::Result<()> {
        let dir = temp_dir_for_test("uds")?;
        let sock_path = dir.join("mux.sock");
        let shm_path = dir.join("frame.shm");
        let nonce = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789";

        let listener = UnixListener::bind(&sock_path)?;

        let server = thread::spawn(move || -> io::Result<Vec<String>> {
            let (stream, _) = listener.accept()?;
            let mut writer = stream.try_clone()?;
            let mut reader = BufReader::new(stream);
            let mut lines = Vec::new();

            // 1. Read hello
            let mut line = String::new();
            reader.read_line(&mut line)?;
            lines.push(line.trim().to_string());

            // 2. Send visible -> hidden_warm -> snapshot_request -> shutdown
            writer.write_all(
                b"{\"type\":\"visibility_changed\",\"visibility\":\"visible\",\"idle_throttle\":false}\n",
            )?;
            writer.flush()?;

            // Read frame_ready + visibility_ack
            for _ in 0..2 {
                line.clear();
                reader.read_line(&mut line)?;
                lines.push(line.trim().to_string());
            }

            writer.write_all(
                b"{\"type\":\"visibility_changed\",\"visibility\":\"hidden_warm\",\"idle_throttle\":true}\n",
            )?;
            writer.write_all(
                b"{\"type\":\"snapshot_request\",\"request_id\":\"snap-abc\"}\n",
            )?;
            writer.write_all(b"{\"type\":\"shutdown\"}\n")?;
            writer.flush()?;

            // Read visibility_ack + snapshot_ack + state_update
            for _ in 0..3 {
                line.clear();
                reader.read_line(&mut line)?;
                lines.push(line.trim().to_string());
            }
            Ok(lines)
        });

        let cfg = GuestConfig {
            panel_id: "rust-unit-panel".to_string(),
            shm_path: shm_path.clone(),
            mux_sock: sock_path.clone(),
            nonce: nonce.to_string(),
            panel_kind: Some("rune_app".to_string()),
        };

        let mut guest = PanelGuest::connect(cfg)?;
        assert!(guest.is_hidden_warm());

        let px = [25u8, 210, 45, 255].repeat(8 * 6);
        let seq = guest.publish_bgra_frame(8, 6, &px)?;
        assert_eq!(seq, 1);

        // Visible event toggles is_hidden_warm() off.
        let ev1 = guest.poll_event(Some(Duration::from_secs(2)))?;
        assert_eq!(
            ev1,
            Some(ControlEvent::VisibilityChanged {
                visibility: "visible".to_string(),
                throttled: false,
            })
        );
        assert!(!guest.is_hidden_warm());
        guest.send_visibility_ack("visible", false, 50)?;

        // Hidden-warm event toggles is_hidden_warm() back on.
        let ev2 = guest.poll_event(Some(Duration::from_secs(2)))?;
        assert_eq!(
            ev2,
            Some(ControlEvent::VisibilityChanged {
                visibility: "hidden_warm".to_string(),
                throttled: true,
            })
        );
        assert!(guest.is_hidden_warm());
        guest.send_visibility_ack("hidden_warm", true, 500)?;

        // Snapshot request + ack.
        let ev3 = guest.poll_event(Some(Duration::from_secs(2)))?;
        assert_eq!(ev3, Some(ControlEvent::SnapshotRequest));
        guest.send_snapshot_ack_json(r#"{"mode":"rust_sdk","throttled":true}"#)?;
        guest.send_state_update_json(r#"{"clicks":1,"mode":"violet"}"#)?;

        // Shutdown.
        let ev4 = guest.poll_event(Some(Duration::from_secs(2)))?;
        assert_eq!(ev4, Some(ControlEvent::Shutdown));

        let received = match server.join() {
            Ok(res) => res?,
            Err(_) => {
                return Err(io::Error::other("mock UDS server thread panicked"));
            }
        };
        assert_eq!(received.len(), 6);
        assert!(received[0].contains(r#""type":"hello""#));
        assert!(received[0].contains(nonce));
        assert!(received[1].contains(r#""type":"frame_ready""#));
        assert!(received[2].contains(r#""type":"visibility_ack""#));
        assert!(received[2].contains(r#""visibility":"visible""#));
        assert!(received[3].contains(r#""visibility":"hidden_warm""#));
        assert!(received[4].contains(r#""type":"snapshot_ack""#));
        assert!(received[4].contains(r#""request_id":"snap-abc""#));
        assert!(received[5].contains(r#""type":"state_update""#));
        assert!(received[5].contains(r#""clicks":1"#));

        let frame = read_shm_bgra_frame(&shm_path)?;
        assert_eq!((frame.width, frame.height, frame.seq), (8, 6, 1));
        assert_eq!(frame.bgra, px);

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
