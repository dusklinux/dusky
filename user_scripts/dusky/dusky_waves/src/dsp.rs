//! Frame-rate-independent smoothing, peak-hold gravity caps, mirroring,
//! idle wave synthesis, and idle-decay settlement.

use crate::config::{Config, MAX_BARS};
use std::f32::consts::PI;

/// Threshold below which incoming Cava bands are treated as silent.
pub const AUDIO_ACTIVE_THRESHOLD: f32 = 0.001;

/// Threshold below which smoothed values and peaks settle to complete idle clear.
pub const IDLE_SETTLE_THRESHOLD: f32 = 0.0001;

/// Reference frame rate for `dt`-normalized smoothing calibration.
const REFERENCE_FPS: f32 = 60.0;

/// Gravity acceleration (normalized height / s^2) for falling peak-hold caps.
const PEAK_GRAVITY: f32 = 1.8;

/// Maximum `dt` step clamped per frame so stalls/hibernation never cause physics jumps.
const MAX_DT_SECS: f32 = 0.1;

/// Borrowed per-frame spectrum slice ready for GPU uniform upload or software rendering.
#[derive(Debug, Clone, Copy)]
pub struct DspFrame<'a> {
    pub data: &'a [f32],
    pub peaks: &'a [f32],
    pub idle_time: f32,
    pub beat_energy: f32,
}

/// Stateful per-daemon signal processor shared across all output surfaces.
#[derive(Debug, Clone)]
pub struct DspState {
    smoothed: Vec<f32>,
    peaks: Vec<f32>,
    peak_velocities: Vec<f32>,
    idle_scratch: Vec<f32>,
    render_data: Vec<f32>,
    render_peaks: Vec<f32>,
    idle_time: f32,
    last_beat_energy: f32,
    has_active_frame: bool,
    has_rendered_idle_clear: bool,
}

impl DspState {
    /// Initializes zeroed DSP buffers sized for `bars`.
    pub fn new(bars: usize) -> Self {
        let n = bars.clamp(1, MAX_BARS);
        Self {
            smoothed: vec![0.0; n],
            peaks: vec![0.0; n],
            peak_velocities: vec![0.0; n],
            idle_scratch: vec![0.0; n],
            render_data: vec![0.0; n],
            render_peaks: vec![0.0; n],
            idle_time: 0.0,
            last_beat_energy: 0.0,
            has_active_frame: false,
            has_rendered_idle_clear: false,
        }
    }

    /// Resizes internal buffers when `config.bars` changes, preserving zeroed defaults.
    pub fn ensure_bars(&mut self, bars: usize) {
        let n = bars.clamp(1, MAX_BARS);
        if self.smoothed.len() != n {
            self.smoothed.clear();
            self.smoothed.resize(n, 0.0);
            self.peaks.clear();
            self.peaks.resize(n, 0.0);
            self.peak_velocities.clear();
            self.peak_velocities.resize(n, 0.0);
            self.idle_scratch.clear();
            self.idle_scratch.resize(n, 0.0);
            self.render_data.clear();
            self.render_data.resize(n, 0.0);
            self.render_peaks.clear();
            self.render_peaks.resize(n, 0.0);
            self.last_beat_energy = 0.0;
            self.has_active_frame = false;
            self.has_rendered_idle_clear = false;
        }
    }

    /// Marks the idle clear dirty so at least one frame renders after config, color, or monitor changes.
    pub fn mark_dirty(&mut self) {
        self.has_rendered_idle_clear = false;
    }

    /// Returns the most recently computed frame (or `None` when settled to transparent idle clear).
    pub fn current_frame(&self) -> Option<DspFrame<'_>> {
        if !self.has_active_frame {
            return None;
        }
        Some(DspFrame {
            data: &self.render_data,
            peaks: &self.render_peaks,
            idle_time: self.idle_time,
            beat_energy: self.last_beat_energy,
        })
    }

    /// Returns `true` if the frame timer should remain armed.
    pub fn should_tick(&self, target: &[f32], config: &Config) -> bool {
        if !config.enabled {
            return false;
        }
        if config.idle_wave || !self.has_rendered_idle_clear {
            return true;
        }
        let target_active = target.iter().any(|&v| v > AUDIO_ACTIVE_THRESHOLD);
        let smooth_active = self.smoothed.iter().any(|&v| v > IDLE_SETTLE_THRESHOLD);
        let peaks_active =
            config.peak_caps && self.peaks.iter().any(|&v| v > IDLE_SETTLE_THRESHOLD);
        target_active || smooth_active || peaks_active
    }

    /// Advances smoothing, peak caps, and idle animation by `dt_secs`, returning `None`
    /// once a silent `idle_wave = false` visualizer has settled and should clear to transparent.
    ///
    /// Both live audio and synthesized `idle_wave` pass through the same exponential smoothing
    /// filter so transitions between audio and silence never snap abruptly.
    pub fn step(&mut self, target: &[f32], config: &Config, dt_secs: f32) -> Option<DspFrame<'_>> {
        let n = (config.bars as usize).clamp(1, MAX_BARS);
        self.ensure_bars(n);

        let dt = if dt_secs.is_finite() {
            dt_secs.clamp(0.0, MAX_DT_SECS)
        } else {
            0.0
        };

        self.idle_time += dt;
        if self.idle_time > 86_400.0 {
            self.idle_time -= 86_400.0;
        }

        // Frame-rate-independent exponential smoothing calibrated to match 60 FPS feel.
        let alpha = config.smoothing.clamp(0.0, 0.99);
        let factor = if alpha <= 0.0 || dt <= 0.0 {
            if alpha <= 0.0 { 1.0 } else { 0.0 }
        } else {
            1.0 - alpha.powf(dt * REFERENCE_FPS)
        };

        let target_active = (0..n)
            .any(|i| target.get(i).copied().unwrap_or(0.0).clamp(0.0, 1.0) > AUDIO_ACTIVE_THRESHOLD);

        if target_active {
            self.has_rendered_idle_clear = false;
            for (i, smooth) in self.smoothed.iter_mut().enumerate().take(n) {
                let t_val = target.get(i).copied().unwrap_or(0.0).clamp(0.0, 1.0);
                *smooth = (*smooth + (t_val - *smooth) * factor).max(0.0);
            }
            self.render_data.copy_from_slice(&self.smoothed);
        } else if config.idle_wave {
            self.has_rendered_idle_clear = false;
            synthesize_idle_wave(
                &mut self.idle_scratch,
                self.idle_time,
                config.style.is_circular(),
            );
            for (i, smooth) in self.smoothed.iter_mut().enumerate().take(n) {
                let idle_val = self.idle_scratch[i];
                *smooth = (*smooth + (idle_val - *smooth) * factor).max(0.0);
            }
            self.render_data.copy_from_slice(&self.smoothed);
        } else {
            for smooth in self.smoothed.iter_mut().take(n) {
                *smooth = (*smooth + (0.0 - *smooth) * factor).max(0.0);
            }
            let smooth_alive = self.smoothed.iter().any(|&v| v > IDLE_SETTLE_THRESHOLD);
            let peaks_alive =
                config.peak_caps && self.peaks.iter().any(|&v| v > IDLE_SETTLE_THRESHOLD);
            if !smooth_alive && !peaks_alive {
                self.smoothed.fill(0.0);
                self.peaks.fill(0.0);
                self.peak_velocities.fill(0.0);
                self.render_data.fill(0.0);
                self.render_peaks.fill(0.0);
                self.last_beat_energy = 0.0;
                self.has_active_frame = false;
                self.has_rendered_idle_clear = true;
                return None;
            }
            self.render_data.copy_from_slice(&self.smoothed);
        }

        // Update peak-hold indicators against the active render curve.
        if config.peak_caps {
            for i in 0..n {
                let v = self.render_data[i];
                if v >= self.peaks[i] {
                    self.peaks[i] = v;
                    self.peak_velocities[i] = 0.0;
                } else {
                    self.peak_velocities[i] += PEAK_GRAVITY * dt;
                    self.peaks[i] = (self.peaks[i] - self.peak_velocities[i] * dt)
                        .max(v)
                        .max(0.0);
                }
            }
            self.render_peaks.copy_from_slice(&self.peaks);
        } else {
            self.peaks.fill(0.0);
            self.peak_velocities.fill(0.0);
            self.render_peaks.fill(0.0);
        }

        if config.mirror {
            apply_mirror(&mut self.render_data);
            if config.peak_caps {
                apply_mirror(&mut self.render_peaks);
            }
        }

        self.last_beat_energy = compute_stereo_bass_energy(&self.render_data, config.mirror);
        self.has_active_frame = true;

        self.current_frame()
    }
}

/// Computes bass energy across both left and right stereo Cava channels (or the mirrored
/// spectrum's active bass bands when `mirror` is enabled).
fn compute_stereo_bass_energy(data: &[f32], mirrored: bool) -> f32 {
    let n = data.len();
    if n == 0 {
        return 0.0;
    }
    let half = n / 2;
    if mirrored || half == 0 {
        let count = n.min(4);
        return data[..count].iter().sum::<f32>() / count as f32;
    }
    let bass_per_ch = half.min(4);
    let left_sum: f32 = data[..bass_per_ch].iter().sum();
    let right_sum: f32 = data[half..half + bass_per_ch].iter().sum();
    (left_sum + right_sum) / (bass_per_ch * 2) as f32
}

fn synthesize_idle_wave(out: &mut [f32], t: f32, circular: bool) {
    let n = out.len().max(1);
    for (i, slot) in out.iter_mut().enumerate() {
        let (w1, w2, w3, edge_fade) = if circular {
            let x = i as f32 / n as f32;
            (
                (t * 0.5 + x * PI * 4.0).sin(),
                (t * 0.8 - x * PI * 6.0).sin() * 0.35,
                (t * 0.3 + x * PI * 2.0).sin() * 0.25,
                1.0,
            )
        } else {
            // Centered bin coordinate guarantees exact left/right edge-fade symmetry.
            let x = (i as f32 + 0.5) / n as f32;
            (
                (t * 0.5 + x * PI * 3.0).sin(),
                (t * 0.8 - x * PI * 5.0).sin() * 0.35,
                (t * 0.3 + x * PI * 1.5).sin() * 0.25,
                (x * PI).sin(),
            )
        };
        let combined = (w1 + w2 + w3) / 1.6;
        let amp = ((t * 0.4).sin() * 0.025 + 0.045) * edge_fade;
        *slot = ((combined * 0.5 + 0.5) * amp).max(0.005);
    }
}

fn apply_mirror(slice: &mut [f32]) {
    let n = slice.len();
    let half = n / 2;
    if half == 0 {
        return;
    }
    let dst_start = if n.is_multiple_of(2) { half } else { half + 1 };
    for i in 0..half {
        slice[dst_start + i] = slice[half - 1 - i];
    }
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;

    #[test]
    fn dt_normalized_smoothing_matches_across_60_120_and_240_fps() {
        let mut cfg = Config::default();
        cfg.bars = 16;
        cfg.smoothing = 0.5;
        cfg.idle_wave = false;
        let target = vec![1.0_f32; 16];

        let run_for_half_sec = |fps: usize| -> f32 {
            let mut dsp = DspState::new(16);
            let dt = 1.0 / fps as f32;
            let mut last = 0.0;
            for _ in 0..(fps / 2) {
                let frame = dsp.step(&target, &cfg, dt).unwrap();
                last = frame.data[0];
            }
            last
        };

        let v60 = run_for_half_sec(60);
        let v120 = run_for_half_sec(120);
        let v240 = run_for_half_sec(240);
        assert!((v60 - v120).abs() < 1e-4, "v60={v60} v120={v120}");
        assert!((v60 - v240).abs() < 1e-4, "v60={v60} v240={v240}");
    }

    #[test]
    fn idle_decay_finishes_and_stops_ticking() {
        let mut cfg = Config::default();
        cfg.bars = 16;
        cfg.idle_wave = false;
        cfg.smoothing = 0.5;
        let mut dsp = DspState::new(16);

        let loud = vec![0.9_f32; 16];
        assert!(dsp.step(&loud, &cfg, 1.0 / 60.0).is_some());

        let silent = vec![0.0_f32; 16];
        let mut settled = false;
        for _ in 0..80 {
            if dsp.step(&silent, &cfg, 1.0 / 60.0).is_none() {
                settled = true;
                break;
            }
        }
        assert!(settled);
        assert!(!dsp.should_tick(&silent, &cfg));
    }

    #[test]
    fn peak_caps_rise_instantly_and_fall_under_gravity() {
        let mut cfg = Config::default();
        cfg.bars = 16;
        cfg.smoothing = 0.0;
        cfg.idle_wave = false;
        cfg.peak_caps = true;
        let mut dsp = DspState::new(16);

        let spike = vec![0.8_f32; 16];
        let f1 = dsp.step(&spike, &cfg, 1.0 / 60.0).unwrap();
        assert_eq!(f1.peaks[0], 0.8);

        let silent = vec![0.0_f32; 16];
        let f2 = dsp.step(&silent, &cfg, 1.0 / 60.0).unwrap();
        assert!(f2.peaks[0] < 0.8 && f2.peaks[0] > 0.7);
    }

    #[test]
    fn mirror_output_reflects_first_half() {
        let mut cfg = Config::default();
        cfg.bars = 16;
        cfg.mirror = true;
        cfg.smoothing = 0.0;
        let mut dsp = DspState::new(16);
        let target: Vec<f32> = (0..16).map(|i| (i + 1) as f32 / 16.0).collect();

        let frame = dsp.step(&target, &cfg, 1.0 / 60.0).unwrap();
        for i in 0..8 {
            assert_eq!(frame.data[8 + i], frame.data[7 - i]);
        }
    }

    #[test]
    fn idle_wave_transitions_smoothly_and_converges_to_bounded_samples() {
        let mut cfg = Config::default();
        cfg.bars = 32;
        cfg.smoothing = 0.5;
        cfg.idle_wave = true;
        let mut dsp = DspState::new(32);

        // Loud audio followed by silence decays smoothly toward idle_wave without snapping.
        let loud = vec![0.9_f32; 32];
        let f_loud = dsp.step(&loud, &cfg, 1.0 / 60.0).unwrap();
        let after_loud = f_loud.data[16];
        assert!(after_loud > 0.4);

        let silent = vec![0.0_f32; 32];
        let f_next = dsp.step(&silent, &cfg, 1.0 / 60.0).unwrap();
        assert!(
            f_next.data[16] > 0.15 && f_next.data[16] < after_loud,
            "idle transition snapped abruptly: prev={after_loud}, next={}",
            f_next.data[16]
        );

        // After settling into idle_wave, every sample sits in [0.005, 1.0].
        let mut settled_data = Vec::new();
        for _ in 0..30 {
            let f = dsp.step(&silent, &cfg, 1.0 / 60.0).unwrap();
            settled_data = f.data.to_vec();
        }
        assert!(settled_data.iter().all(|&v| (0.005..=1.0).contains(&v)));
    }

    #[test]
    fn stereo_bass_energy_averages_both_channels() {
        let mut cfg = Config::default();
        cfg.bars = 16;
        cfg.smoothing = 0.0;
        cfg.mirror = false;
        let mut dsp = DspState::new(16);

        // Right-channel-only bass signal (bands 8..12) must drive beat_energy.
        let mut right_only = vec![0.0_f32; 16];
        for slot in &mut right_only[8..12] {
            *slot = 1.0;
        }
        let frame = dsp.step(&right_only, &cfg, 1.0 / 60.0).unwrap();
        assert!((frame.beat_energy - 0.5).abs() < 1e-5);
    }
}
