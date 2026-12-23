//! Reference native Rust `panel-surface.v1` guest binary (`demo_panel`).
//!
//! Connects to the Synth Code host via [`PanelGuest::connect_from_env`], renders a crisp
//! live BGRA gradient + geometric pattern into `SYNTH_PANEL_SHM_PATH`, reacts to host
//! `visibility_changed` (switching between active 50ms ticks when `visible` and throttled
//! 500ms idle ticks when `hidden_warm`), handles `resize`, bidirectional `input` events
//! (`pointer_down`, `key_down`) with visible click markers, color-mode toggles, and
//! `state_update` JSON acks, handles `snapshot_request`, and exits cleanly on `shutdown`.

#![forbid(unsafe_code)]

use std::io;
use std::process::ExitCode;
use std::time::{Duration, Instant};

use synth_panel_guest::{BGRA_BYTES_PER_PIXEL, ControlEvent, InputEvent, PanelGuest};

const DEFAULT_WIDTH: u32 = 480;
const DEFAULT_HEIGHT: u32 = 240;
const MIN_DIM: u32 = 16;
const MAX_WIDTH: u32 = 1280;
const MAX_HEIGHT: u32 = 960;
const ACTIVE_TICK_MS: u64 = 50;
const IDLE_THROTTLED_TICK_MS: u64 = 500;
const POLL_SLICE_MS: u64 = 20;
const COLOR_MODE_COUNT: u8 = 3;

#[derive(Debug, Clone, Default, PartialEq, Eq)]
struct InteractiveState {
    clicks: u64,
    key_presses: u64,
    last_click: Option<(u32, u32)>,
    last_key: Option<String>,
    color_mode: u8,
}

impl InteractiveState {
    fn mode_name(&self) -> &'static str {
        match self.color_mode % COLOR_MODE_COUNT {
            0 => "emerald",
            1 => "violet",
            _ => "amber_cyan",
        }
    }

    fn apply_input(&mut self, event: &InputEvent, width: u32, height: u32) {
        let max_x = width.saturating_sub(1);
        let max_y = height.saturating_sub(1);
        match event {
            InputEvent::PointerDown { x, y, .. } => {
                self.clicks = self.clicks.saturating_add(1);
                let cx = (*x).clamp(0, i32::try_from(max_x).unwrap_or(i32::MAX)) as u32;
                let cy = (*y).clamp(0, i32::try_from(max_y).unwrap_or(i32::MAX)) as u32;
                self.last_click = Some((cx, cy));
            }
            InputEvent::KeyDown { key, .. } => {
                self.key_presses = self.key_presses.saturating_add(1);
                self.last_key = Some(key.clone());
                if key.eq_ignore_ascii_case("r") {
                    self.color_mode = 0;
                } else {
                    self.color_mode = (self.color_mode + 1) % COLOR_MODE_COUNT;
                }
            }
            InputEvent::PointerUp { .. }
            | InputEvent::PointerMove { .. }
            | InputEvent::KeyUp { .. }
            | InputEvent::Unknown { .. } => {}
        }
    }
}

fn format_guest_state_json(
    guest: &PanelGuest,
    tick_ms: u64,
    width: u32,
    height: u32,
    frames_published: u64,
    input_events: u64,
    interactive: &InteractiveState,
) -> String {
    let last_click_x = match interactive.last_click {
        Some((x, _)) => x.to_string(),
        None => "null".to_string(),
    };
    let last_click_y = match interactive.last_click {
        Some((_, y)) => y.to_string(),
        None => "null".to_string(),
    };
    let last_key = match &interactive.last_key {
        Some(key) => format!("\"{}\"", escape_simple(key)),
        None => "null".to_string(),
    };
    format!(
        "{{\"runtime\":\"rust_synth_panel_guest\",\"visibility\":\"{}\",\"throttled\":{},\"hidden_warm\":{},\"tick_ms\":{},\"width\":{},\"height\":{},\"frames_published\":{},\"input_events\":{},\"clicks\":{},\"key_presses\":{},\"last_click_x\":{},\"last_click_y\":{},\"last_key\":{},\"color_mode\":{},\"mode\":\"{}\",\"mode_toggled\":{},\"pid\":{}}}",
        escape_simple(guest.visibility()),
        guest.is_throttled(),
        guest.is_hidden_warm(),
        tick_ms,
        width,
        height,
        frames_published,
        input_events,
        interactive.clicks,
        interactive.key_presses,
        last_click_x,
        last_click_y,
        last_key,
        interactive.color_mode,
        interactive.mode_name(),
        interactive.color_mode != 0,
        std::process::id(),
    )
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("demo_panel error: {err}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> io::Result<()> {
    let mut guest = PanelGuest::connect_from_env()?;

    let mut width = DEFAULT_WIDTH;
    let mut height = DEFAULT_HEIGHT;
    let mut phase: u32 = 0;
    let mut frames_published: u64 = 0;
    let mut input_events: u64 = 0;
    let mut interactive = InteractiveState::default();
    let mut tick_ms: u64 = if guest.is_hidden_warm() {
        IDLE_THROTTLED_TICK_MS
    } else {
        ACTIVE_TICK_MS
    };

    // Publish an initial frame immediately so host snapshots/screenshots succeed right away.
    let mut frame_buf = render_bgra_frame(width, height, phase, guest.is_hidden_warm(), &interactive);
    let _seq = guest.publish_bgra_frame(width, height, &frame_buf)?;
    frames_published += 1;
    let mut last_render = Instant::now();

    loop {
        match guest.poll_event(Some(Duration::from_millis(POLL_SLICE_MS)))? {
            Some(ControlEvent::VisibilityChanged {
                visibility,
                throttled,
            }) => {
                tick_ms = if guest.is_hidden_warm() {
                    IDLE_THROTTLED_TICK_MS
                } else {
                    ACTIVE_TICK_MS
                };
                guest.send_visibility_ack(&visibility, throttled, tick_ms)?;
                phase = phase.wrapping_add(1);
                frame_buf =
                    render_bgra_frame(width, height, phase, guest.is_hidden_warm(), &interactive);
                let _seq = guest.publish_bgra_frame(width, height, &frame_buf)?;
                frames_published += 1;
                last_render = Instant::now();
            }
            Some(ControlEvent::Resize {
                width: next_w,
                height: next_h,
            }) => {
                width = next_w.clamp(MIN_DIM, MAX_WIDTH);
                height = next_h.clamp(MIN_DIM, MAX_HEIGHT);
                if let Some((cx, cy)) = interactive.last_click {
                    interactive.last_click = Some((
                        cx.min(width.saturating_sub(1)),
                        cy.min(height.saturating_sub(1)),
                    ));
                }
                phase = phase.wrapping_add(1);
                frame_buf =
                    render_bgra_frame(width, height, phase, guest.is_hidden_warm(), &interactive);
                let _seq = guest.publish_bgra_frame(width, height, &frame_buf)?;
                frames_published += 1;
                last_render = Instant::now();
            }
            Some(ControlEvent::Input { payload }) => {
                input_events += 1;
                let parsed_input = InputEvent::parse_payload(&payload);
                interactive.apply_input(&parsed_input, width, height);
                phase = phase.wrapping_add(3);
                frame_buf =
                    render_bgra_frame(width, height, phase, guest.is_hidden_warm(), &interactive);
                let _seq = guest.publish_bgra_frame(width, height, &frame_buf)?;
                frames_published += 1;
                last_render = Instant::now();
                let state_json = format_guest_state_json(
                    &guest,
                    tick_ms,
                    width,
                    height,
                    frames_published,
                    input_events,
                    &interactive,
                );
                guest.send_state_update_json(&state_json)?;
            }
            Some(ControlEvent::SnapshotRequest) => {
                let state_json = format_guest_state_json(
                    &guest,
                    tick_ms,
                    width,
                    height,
                    frames_published,
                    input_events,
                    &interactive,
                );
                guest.send_snapshot_ack_json(&state_json)?;
            }
            Some(ControlEvent::Shutdown) => break,
            Some(ControlEvent::Unknown(_)) | None => {}
        }

        if last_render.elapsed() >= Duration::from_millis(tick_ms) {
            phase = phase.wrapping_add(1);
            frame_buf =
                render_bgra_frame(width, height, phase, guest.is_hidden_warm(), &interactive);
            let _seq = guest.publish_bgra_frame(width, height, &frame_buf)?;
            frames_published += 1;
            last_render = Instant::now();
        }
    }

    Ok(())
}

/// Render a rich BGRA gradient + crisp grid + progress sweep bar + interactive click marker.
///
/// Uses a vibrant emerald/cyan-to-cobalt palette by default when `visible` (toggling to violet
/// or amber-cyan on key press) and a calm warm-amber/slate palette when `hidden_warm`,
/// guaranteeing clear visual contrast and high pixel variance.
fn render_bgra_frame(
    width: u32,
    height: u32,
    phase: u32,
    hidden_warm: bool,
    interactive: &InteractiveState,
) -> Vec<u8> {
    let w = width as usize;
    let h = height as usize;
    let mut buf = vec![0u8; w * h * BGRA_BYTES_PER_PIXEL];
    let w_denom = w.saturating_sub(1).max(1);
    let h_denom = h.saturating_sub(1).max(1);
    let sweep_x = ((phase as usize) * 11) % w.max(1);
    let active_mode = interactive.color_mode % COLOR_MODE_COUNT;
    let marker = interactive.last_click.map(|(x, y)| (x as usize, y as usize));
    let click_pips = usize::try_from(interactive.clicks.min(16)).unwrap_or(16);

    for y in 0..h {
        let yf = (y * 255) / h_denom;
        let is_grid_y = y % 24 == 0;
        let is_border_y = y < 3 || y + 3 >= h;
        let is_bar_row = y >= h.saturating_sub(20) && y < h.saturating_sub(8);

        for x in 0..w {
            let xf = (x * 255) / w_denom;
            let is_grid_x = x % 24 == 0;
            let is_border_x = x < 3 || x + 3 >= w;

            let (mut r, mut g, mut b) = if hidden_warm {
                // Warm amber-slate palette when idle-throttled (`hidden_warm`).
                let r = 64 + ((xf * 150) / 255);
                let g = 38 + ((yf * 95) / 255);
                let b = 46 + (((255 - xf) * 80) / 255);
                (r as u8, g as u8, b as u8)
            } else {
                match active_mode {
                    0 => {
                        // Vibrant emerald-to-cobalt palette when `visible` (default mode).
                        let r = 18 + (((xf + yf) * 55) / 510);
                        let g = 90 + ((xf * 145) / 255);
                        let b = 80 + ((yf * 165) / 255);
                        (r as u8, g as u8, b as u8)
                    }
                    1 => {
                        // High-contrast violet-magenta palette after mode toggle (`key_down`).
                        let r = 135 + ((xf * 105) / 255);
                        let g = 28 + (((xf + yf) * 42) / 510);
                        let b = 130 + ((yf * 115) / 255);
                        (r as u8, g as u8, b as u8)
                    }
                    _ => {
                        // Warm gold-to-teal palette (mode 2).
                        let r = 160 + ((xf * 85) / 255);
                        let g = 128 + ((yf * 92) / 255);
                        let b = 36 + (((255 - xf) * 110) / 255);
                        (r as u8, g as u8, b as u8)
                    }
                }
            };

            // Crisp architectural grid overlay.
            if is_grid_x || is_grid_y {
                r = r.saturating_add(26);
                g = g.saturating_add(30);
                b = b.saturating_add(34);
            }

            // Animated horizontal phase bar near the bottom.
            if is_bar_row && x >= 16 && x + 16 < w {
                let dist = x.abs_diff(sweep_x);
                if dist < 28 {
                    if hidden_warm {
                        r = 245;
                        g = 176;
                        b = 52;
                    } else if active_mode == 1 {
                        r = 250;
                        g = 110;
                        b = 235;
                    } else if active_mode == 2 {
                        r = 252;
                        g = 210;
                        b = 64;
                    } else {
                        r = 56;
                        g = 242;
                        b = 178;
                    }
                } else {
                    r = 28;
                    g = 34;
                    b = 44;
                }
            }

            // Interactive click counter pips near the top-right corner.
            if click_pips > 0 && (8..18).contains(&y) {
                let right_margin = w.saturating_sub(12);
                if x < right_margin {
                    let from_right = right_margin - 1 - x;
                    let pip_idx = from_right / 12;
                    let pip_local = from_right % 12;
                    if pip_idx < click_pips && pip_local < 8 {
                        r = 255;
                        g = 232;
                        b = 96;
                    }
                }
            }

            // High-contrast interactive pointer click marker (concentric ring + crosshair).
            if let Some((mx, my)) = marker {
                let dx = x.abs_diff(mx);
                let dy = y.abs_diff(my);
                let dist_sq = dx.saturating_mul(dx).saturating_add(dy.saturating_mul(dy));
                let on_crosshair = (dx <= 20 && dy <= 1) || (dy <= 20 && dx <= 1);
                if dist_sq <= 25 {
                    // Bright gold/white core dot.
                    r = 255;
                    g = 248;
                    b = 132;
                } else if (121..=225).contains(&dist_sq) {
                    // Vivid coral outer target ring (radius ~11..15px).
                    r = 255;
                    g = 64;
                    b = 128;
                } else if on_crosshair {
                    r = 255;
                    g = 255;
                    b = 255;
                }
            }

            // Crisp frame accent border.
            if is_border_x || is_border_y {
                if hidden_warm {
                    r = 245;
                    g = 166;
                    b = 35;
                } else if active_mode == 1 {
                    r = 242;
                    g = 94;
                    b = 224;
                } else if active_mode == 2 {
                    r = 248;
                    g = 202;
                    b = 58;
                } else {
                    r = 46;
                    g = 214;
                    b = 148;
                }
            }

            let idx = (y * w + x) * BGRA_BYTES_PER_PIXEL;
            // BGRA byte order required by `panel-surface.v1`.
            buf[idx] = b;
            buf[idx + 1] = g;
            buf[idx + 2] = r;
            buf[idx + 3] = 255;
        }
    }

    buf
}

fn escape_simple(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' | '\r' | '\t' => out.push(' '),
            c => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn demo_panel_renders_distinct_visible_and_hidden_warm_frames() {
        let state = InteractiveState::default();
        let vis = render_bgra_frame(64, 48, 0, false, &state);
        let hid = render_bgra_frame(64, 48, 0, true, &state);
        assert_eq!(vis.len(), 64 * 48 * BGRA_BYTES_PER_PIXEL);
        assert_eq!(hid.len(), 64 * 48 * BGRA_BYTES_PER_PIXEL);
        assert_ne!(vis, hid);
        assert!(vis.chunks_exact(4).all(|px| px[3] == 255));
        assert!(hid.chunks_exact(4).all(|px| px[3] == 255));
    }

    #[test]
    fn demo_panel_interactive_input_updates_state_and_rendered_pixels() {
        let before_state = InteractiveState::default();
        let before = render_bgra_frame(160, 120, 0, false, &before_state);

        let mut after_state = before_state.clone();
        after_state.apply_input(
            &InputEvent::PointerDown {
                x: 80,
                y: 60,
                button: Some("left".to_string()),
            },
            160,
            120,
        );
        assert_eq!(after_state.clicks, 1);
        assert_eq!(after_state.last_click, Some((80, 60)));

        let after_click = render_bgra_frame(160, 120, 0, false, &after_state);
        assert_ne!(before, after_click);

        // Verify the clicked center pixel carries the bright core marker color.
        let center_idx = (60 * 160 + 80) * BGRA_BYTES_PER_PIXEL;
        assert_eq!(after_click[center_idx], 132); // B
        assert_eq!(after_click[center_idx + 1], 248); // G
        assert_eq!(after_click[center_idx + 2], 255); // R

        after_state.apply_input(
            &InputEvent::KeyDown {
                key: "m".to_string(),
                text: Some("m".to_string()),
            },
            160,
            120,
        );
        assert_eq!(after_state.key_presses, 1);
        assert_eq!(after_state.color_mode, 1);
        assert_eq!(after_state.mode_name(), "violet");
        assert_eq!(after_state.last_key.as_deref(), Some("m"));

        let after_key = render_bgra_frame(160, 120, 0, false, &after_state);
        assert_ne!(after_click, after_key);
    }
}
