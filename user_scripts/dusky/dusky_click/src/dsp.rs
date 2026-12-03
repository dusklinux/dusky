use std::f32::consts::{PI, TAU};

pub const MAX_VOICES: usize = 32;
const VOICE_STOP_THRESHOLD: f32 = 1e-4; // -80 dB denormal-free gate
const REF_SAMPLE_RATE: f32 = 48_000.0;

#[repr(u32)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PresetId {
    ThockyLinear = 0,
    CreamyTactile = 1,
    CrispClicky = 2,
    Typewriter = 3,
    MinimalTick = 4,
    SilentTactile = 5,
}

impl PresetId {
    pub const ALL: [PresetId; 6] = [
        PresetId::ThockyLinear,
        PresetId::CreamyTactile,
        PresetId::CrispClicky,
        PresetId::Typewriter,
        PresetId::MinimalTick,
        PresetId::SilentTactile,
    ];

    pub fn from_name(name: &str) -> Option<Self> {
        match name.trim().to_ascii_lowercase().as_str() {
            "thocky_linear" | "thocky" | "linear" => Some(Self::ThockyLinear),
            "creamy_tactile" | "creamy" | "tactile" => Some(Self::CreamyTactile),
            "crisp_clicky" | "clicky" => Some(Self::CrispClicky),
            "typewriter" => Some(Self::Typewriter),
            "minimal_tick" | "minimal" | "tick" => Some(Self::MinimalTick),
            "silent_tactile" | "silent" => Some(Self::SilentTactile),
            _ => None,
        }
    }

    pub fn from_index(idx: usize) -> Self {
        Self::ALL.get(idx).copied().unwrap_or(Self::ThockyLinear)
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::ThockyLinear => "thocky_linear",
            Self::CreamyTactile => "creamy_tactile",
            Self::CrispClicky => "crisp_clicky",
            Self::Typewriter => "typewriter",
            Self::MinimalTick => "minimal_tick",
            Self::SilentTactile => "silent_tactile",
        }
    }

    pub fn description(self) -> &'static str {
        match self {
            Self::ThockyLinear => "Deep PBT gasket-mount linear thock",
            Self::CreamyTactile => "Marbly resonant lubed tactile",
            Self::CrispClicky => "Sharp click-bar mechanical snap",
            Self::Typewriter => "Vintage mechanical hammer and platen",
            Self::MinimalTick => "Ultra-short precision tactile tick",
            Self::SilentTactile => "Dampened quiet studio O-ring thud",
        }
    }

    pub fn cycle(self, dir: i32) -> Self {
        let len = Self::ALL.len() as i32;
        let idx = ((self as i32 + dir) % len + len) % len;
        Self::ALL[idx as usize]
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyAction {
    Release = 0,
    Press = 1,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyClass {
    Alpha,
    Space,
    EnterBackspace,
    Modifier,
    Mouse,
}

#[derive(Debug, Clone, Copy)]
pub struct KeyEventMsg {
    pub code: u16,
    pub action: KeyAction,
    pub class: KeyClass,
    pub timestamp_ns: u64,
}

impl Default for KeyEventMsg {
    fn default() -> Self {
        Self {
            code: 0,
            action: KeyAction::Press,
            class: KeyClass::Alpha,
            timestamp_ns: 0,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct DspParams {
    pub preset: PresetId,
    pub volume: f32,
    pub max_voices: u8,
    pub stereo_width: f32,
    pub enable_key_release: bool,
    pub release_volume: f32,
    pub randomization: f32,
    pub stabilizer_depth: f32,
}

impl Default for DspParams {
    fn default() -> Self {
        Self {
            preset: PresetId::ThockyLinear,
            volume: 0.85,
            max_voices: MAX_VOICES as u8,
            stereo_width: 0.35,
            enable_key_release: true,
            release_volume: 0.35,
            randomization: 0.50,
            stabilizer_depth: 1.00,
        }
    }
}

pub fn classify_keycode(code: u16) -> KeyClass {
    match code {
        // BTN_MOUSE (0x110) ..= 0x11f (full standard + extended mouse button range)
        0x110..=0x11f => KeyClass::Mouse,
        // KEY_SPACE
        57 => KeyClass::Space,
        // KEY_BACKSPACE (14), KEY_ENTER (28), KEY_KPENTER (96)
        14 | 28 | 96 => KeyClass::EnterBackspace,
        // Tab, Ctrl, Shift, Alt, CapsLock, Super/Meta, Compose
        15 | 29 | 42 | 54 | 56 | 58 | 97 | 100 | 125 | 126 | 127 => KeyClass::Modifier,
        _ => KeyClass::Alpha,
    }
}

/// Returns a stereo pan position in [-1.0, 1.0] approximating physical keyboard columns.
pub fn keycode_pan_position(code: u16) -> f32 {
    match code {
        // Far left column (incl. ISO KEY_102ND = 86)
        1 | 41 | 15 | 58 | 42 | 86 | 29 | 125 | 56 => -0.85,
        // Left hand
        2 | 3 | 16 | 17 | 30 | 31 | 44 | 45 | 59 | 60 => -0.60,
        4 | 5 | 18 | 19 | 32 | 33 | 46 | 47 | 61 | 62 => -0.35,
        6 | 20 | 34 | 48 | 63 => -0.15,
        // Center (spacebar, middle keys)
        57 | 7 | 21 | 35 | 49 | 64 => 0.0,
        // Right hand
        8 | 22 | 36 | 50 | 65 => 0.20,
        9 | 10 | 23 | 24 | 37 | 38 | 51 | 52 | 66 | 67 => 0.45,
        11 | 12 | 13 | 25 | 26 | 27 | 39 | 40 | 53 | 68 | 87 => 0.70,
        // Far right + navigation + numpad (incl. KPASTERISK=55, SYSRQ=99, KPEQUAL=117, PAUSE=119, KPCOMMA=121, COMPOSE=127)
        14 | 28 | 43 | 54 | 55 | 97 | 99 | 100 | 117 | 119 | 121 | 126 | 127 | 88
        | 102..=111 | 69..=83 | 96 | 98 => 0.85,
        _ => 0.0,
    }
}

#[derive(Clone, Copy)]
struct PresetSpec {
    // Layer 1: Switch actuation transient (filtered noise burst)
    trans_gain: f32,
    trans_freq_hz: f32,
    trans_q: f32,
    trans_attack_ms: f32,
    trans_decay_ms: f32,
    trans_highpass: bool,
    // Optional second micro-burst (e.g. click-bar snap or stabilizer wire tick)
    dual_trans_gain: f32,
    dual_trans_delay_ms: f32,
    dual_trans_freq_hz: f32,

    // Layer 2: Bottom-out modal body (pitch-swept damped oscillator)
    body_gain: f32,
    body_start_hz: f32,
    body_end_hz: f32,
    body_pitch_ms: f32,
    body_attack_ms: f32,
    body_decay_ms: f32,

    // Layer 3: Housing cavity resonance (bandpass filtered noise)
    cavity_gain: f32,
    cavity_freq_hz: f32,
    cavity_q: f32,
    cavity_attack_ms: f32,
    cavity_decay_ms: f32,

    // Layer 4: Optional metallic/mechanical ring partials
    ring_gain: f32,
    ring_freq1_hz: f32,
    ring_freq2_hz: f32,
    ring_decay_ms: f32,

    // Overall preset loudness normalization
    output_gain: f32,
    // Key-up pitch boost multiplier
    release_pitch_mult: f32,
    // Key-up decay compression multiplier
    release_decay_mult: f32,
}

const PRESET_SPECS: [PresetSpec; 6] = [
    // 0: thocky_linear — deep, woody PBT gasket-mount thock
    PresetSpec {
        trans_gain: 0.24,
        trans_freq_hz: 2450.0,
        trans_q: 1.4,
        trans_attack_ms: 0.25,
        trans_decay_ms: 2.2,
        trans_highpass: false,
        dual_trans_gain: 0.0,
        dual_trans_delay_ms: 0.0,
        dual_trans_freq_hz: 2800.0,
        body_gain: 0.78,
        body_start_hz: 195.0,
        body_end_hz: 92.0,
        body_pitch_ms: 9.0,
        body_attack_ms: 0.60,
        body_decay_ms: 24.0,
        cavity_gain: 0.62,
        cavity_freq_hz: 430.0,
        cavity_q: 2.4,
        cavity_attack_ms: 0.45,
        cavity_decay_ms: 20.0,
        ring_gain: 0.0,
        ring_freq1_hz: 0.0,
        ring_freq2_hz: 0.0,
        ring_decay_ms: 1.0,
        output_gain: 1.05,
        release_pitch_mult: 1.32,
        release_decay_mult: 0.55,
    },
    // 1: creamy_tactile — marbly, poppy lubed tactile
    PresetSpec {
        trans_gain: 0.44,
        trans_freq_hz: 3250.0,
        trans_q: 2.3,
        trans_attack_ms: 0.20,
        trans_decay_ms: 2.6,
        trans_highpass: false,
        dual_trans_gain: 0.14,
        dual_trans_delay_ms: 1.4,
        dual_trans_freq_hz: 2100.0,
        body_gain: 0.58,
        body_start_hz: 270.0,
        body_end_hz: 145.0,
        body_pitch_ms: 7.5,
        body_attack_ms: 0.45,
        body_decay_ms: 17.5,
        cavity_gain: 0.72,
        cavity_freq_hz: 890.0,
        cavity_q: 3.1,
        cavity_attack_ms: 0.35,
        cavity_decay_ms: 16.0,
        ring_gain: 0.0,
        ring_freq1_hz: 0.0,
        ring_freq2_hz: 0.0,
        ring_decay_ms: 1.0,
        output_gain: 1.00,
        release_pitch_mult: 1.36,
        release_decay_mult: 0.52,
    },
    // 2: crisp_clicky — box-jade / click-bar crisp mechanical snap
    PresetSpec {
        trans_gain: 0.76,
        trans_freq_hz: 5400.0,
        trans_q: 3.6,
        trans_attack_ms: 0.12,
        trans_decay_ms: 1.7,
        trans_highpass: false,
        dual_trans_gain: 0.46,
        dual_trans_delay_ms: 1.8,
        dual_trans_freq_hz: 4100.0,
        body_gain: 0.42,
        body_start_hz: 330.0,
        body_end_hz: 185.0,
        body_pitch_ms: 6.0,
        body_attack_ms: 0.30,
        body_decay_ms: 13.0,
        cavity_gain: 0.56,
        cavity_freq_hz: 1350.0,
        cavity_q: 2.6,
        cavity_attack_ms: 0.25,
        cavity_decay_ms: 12.5,
        ring_gain: 0.05,
        ring_freq1_hz: 4650.0,
        ring_freq2_hz: 6320.0,
        ring_decay_ms: 10.0,
        output_gain: 0.96,
        release_pitch_mult: 1.42,
        release_decay_mult: 0.48,
    },
    // 3: typewriter — mechanical hammer strike + platen thud + steel ring
    PresetSpec {
        trans_gain: 0.80,
        trans_freq_hz: 4350.0,
        trans_q: 2.8,
        trans_attack_ms: 0.10,
        trans_decay_ms: 2.4,
        trans_highpass: false,
        dual_trans_gain: 0.36,
        dual_trans_delay_ms: 2.3,
        dual_trans_freq_hz: 2950.0,
        body_gain: 0.64,
        body_start_hz: 300.0,
        body_end_hz: 128.0,
        body_pitch_ms: 8.5,
        body_attack_ms: 0.25,
        body_decay_ms: 22.0,
        cavity_gain: 0.54,
        cavity_freq_hz: 740.0,
        cavity_q: 2.2,
        cavity_attack_ms: 0.30,
        cavity_decay_ms: 24.0,
        ring_gain: 0.16,
        ring_freq1_hz: 2840.0,
        ring_freq2_hz: 4190.0,
        ring_decay_ms: 32.0,
        output_gain: 0.98,
        release_pitch_mult: 1.28,
        release_decay_mult: 0.42,
    },
    // 4: minimal_tick — tight, ultra-clean precision feedback
    PresetSpec {
        trans_gain: 0.46,
        trans_freq_hz: 3600.0,
        trans_q: 2.2,
        trans_attack_ms: 0.12,
        trans_decay_ms: 1.1,
        trans_highpass: true,
        dual_trans_gain: 0.0,
        dual_trans_delay_ms: 0.0,
        dual_trans_freq_hz: 3600.0,
        body_gain: 0.34,
        body_start_hz: 430.0,
        body_end_hz: 255.0,
        body_pitch_ms: 3.5,
        body_attack_ms: 0.18,
        body_decay_ms: 6.5,
        cavity_gain: 0.28,
        cavity_freq_hz: 1120.0,
        cavity_q: 1.8,
        cavity_attack_ms: 0.15,
        cavity_decay_ms: 5.5,
        ring_gain: 0.0,
        ring_freq1_hz: 0.0,
        ring_freq2_hz: 0.0,
        ring_decay_ms: 1.0,
        output_gain: 0.92,
        release_pitch_mult: 1.40,
        release_decay_mult: 0.50,
    },
    // 5: silent_tactile — dampened O-ring / quiet studio tactile thud
    PresetSpec {
        trans_gain: 0.14,
        trans_freq_hz: 1850.0,
        trans_q: 1.2,
        trans_attack_ms: 0.45,
        trans_decay_ms: 2.8,
        trans_highpass: false,
        dual_trans_gain: 0.0,
        dual_trans_delay_ms: 0.0,
        dual_trans_freq_hz: 1850.0,
        body_gain: 0.56,
        body_start_hz: 155.0,
        body_end_hz: 84.0,
        body_pitch_ms: 10.0,
        body_attack_ms: 0.85,
        body_decay_ms: 18.0,
        cavity_gain: 0.44,
        cavity_freq_hz: 340.0,
        cavity_q: 1.7,
        cavity_attack_ms: 0.65,
        cavity_decay_ms: 15.0,
        ring_gain: 0.0,
        ring_freq1_hz: 0.0,
        ring_freq2_hz: 0.0,
        ring_decay_ms: 1.0,
        output_gain: 0.85,
        release_pitch_mult: 1.24,
        release_decay_mult: 0.58,
    },
];

/// Andrew Simper's Cytomic trapezoidal zero-delay-feedback State Variable Filter.
/// Unconditionally stable up to Nyquist across all sample rates.
#[derive(Clone, Copy, Default)]
struct CytomicSvf {
    a1: f32,
    a2: f32,
    a3: f32,
    k: f32,
    ic1eq: f32,
    ic2eq: f32,
}

impl CytomicSvf {
    fn reset(&mut self) {
        self.ic1eq = 0.0;
        self.ic2eq = 0.0;
    }

    fn configure(&mut self, cutoff_hz: f32, q: f32, sample_rate: f32) {
        let clamped_hz = cutoff_hz.clamp(25.0, sample_rate * 0.44);
        let g = (PI * clamped_hz / sample_rate).tan();
        let k = 1.0 / q.max(0.35);
        let a1 = 1.0 / (1.0 + g * (g + k));
        let a2 = g * a1;
        let a3 = g * a2;
        self.a1 = a1;
        self.a2 = a2;
        self.a3 = a3;
        self.k = k;
        self.reset();
    }

    #[inline]
    fn step(&mut self, v0: f32) -> (f32, f32) {
        let v3 = v0 - self.ic2eq;
        let v1 = self.a1 * self.ic1eq + self.a2 * v3;
        let v2 = self.ic2eq + self.a2 * self.ic1eq + self.a3 * v3;
        self.ic1eq = 2.0 * v1 - self.ic1eq;
        self.ic2eq = 2.0 * v2 - self.ic2eq;
        (v1, v2)
    }

    /// Peak-normalized bandpass output (0 dB peak at center frequency).
    #[inline]
    fn process_bp(&mut self, v0: f32) -> f32 {
        let (v1, _v2) = self.step(v0);
        v1 * self.k
    }

    #[inline]
    fn process_hp(&mut self, v0: f32) -> f32 {
        let (v1, v2) = self.step(v0);
        v0 - self.k * v1 - v2
    }
}

#[derive(Clone, Copy)]
struct XorShift64 {
    state: u64,
}

impl XorShift64 {
    fn new(seed: u64) -> Self {
        Self {
            state: if seed == 0 {
                0x9E37_79B9_7F4A_7C15
            } else {
                seed
            },
        }
    }

    #[inline]
    fn next_u64(&mut self) -> u64 {
        let mut x = self.state;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.state = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    /// Uniform float in [-1.0, 1.0].
    #[inline]
    fn next_bipolar(&mut self) -> f32 {
        let bits = (self.next_u64() >> 40) as u32; // 24-bit integer
        (bits as f32) * (2.0 / 16_777_215.0) - 1.0
    }
}

#[inline]
fn decay_coeff(decay_ms: f32, sample_rate: f32) -> f32 {
    let samples = (decay_ms.max(0.2) * 0.001 * sample_rate).max(1.0);
    (-1.0 / samples).exp()
}

#[inline]
fn attack_step(attack_ms: f32, sample_rate: f32) -> f32 {
    let samples = (attack_ms.max(0.05) * 0.001 * sample_rate).max(1.0);
    1.0 / samples
}

/// Deterministic micro-fingerprint per Linux keycode in [-1.0, 1.0].
#[inline]
fn key_fingerprint(code: u16, salt: u32) -> f32 {
    let mut x = (code as u32).wrapping_mul(0x9E37_79B1) ^ salt.wrapping_mul(0x85EB_CA6B);
    x ^= x >> 16;
    x = x.wrapping_mul(0x7FEB_352D);
    x ^= x >> 15;
    ((x & 0xFFFF) as f32) * (2.0 / 65_535.0) - 1.0
}

/// Fast smooth Padé tanh soft-clipper, strictly bounded in [-1.0, 1.0].
#[inline]
fn soft_clip(x: f32) -> f32 {
    if x <= -3.0 {
        -1.0
    } else if x >= 3.0 {
        1.0
    } else {
        let x2 = x * x;
        (x * (27.0 + x2) / (27.0 + 9.0 * x2)).clamp(-1.0, 1.0)
    }
}

#[derive(Clone, Copy, Default)]
struct DcBlocker {
    r: f32,
    x1: f32,
    y1: f32,
}

impl DcBlocker {
    fn configure(&mut self, sample_rate: f32) {
        // ~15 Hz highpass cutoff to strip sub-audible DC offset without thinning bass.
        let cutoff = 15.0_f32;
        self.r = (-TAU * cutoff / sample_rate.max(8_000.0)).exp();
    }

    #[inline]
    fn process(&mut self, x: f32) -> f32 {
        let y = x - self.x1 + self.r * self.y1;
        self.x1 = x;
        self.y1 = if y.abs() < 1e-12 { 0.0 } else { y };
        self.y1
    }
}

#[derive(Clone, Copy)]
struct Voice {
    active: bool,
    age: u64,
    last_peak_env: f32,
    gain_l: f32,
    gain_r: f32,
    output_gain: f32,

    // Layer 1: Primary transient
    trans_env: f32,
    trans_attack: f32,
    trans_attack_step: f32,
    trans_decay: f32,
    trans_gain: f32,
    trans_highpass: bool,
    trans_svf: CytomicSvf,

    // Layer 1b: Optional delayed micro-transient (click-bar / stabilizer wire)
    dual_delay_samples: u32,
    dual_env: f32,
    dual_decay: f32,
    dual_gain: f32,
    dual_svf: CytomicSvf,

    // Layer 2: Modal pitch-swept body
    body_env: f32,
    body_attack: f32,
    body_attack_step: f32,
    body_decay: f32,
    body_gain: f32,
    body_phase: f32,
    body_freq_cur: f32,
    body_freq_end: f32,
    body_pitch_decay: f32,

    // Layer 3: Cavity resonance
    cavity_env: f32,
    cavity_attack: f32,
    cavity_attack_step: f32,
    cavity_decay: f32,
    cavity_gain: f32,
    cavity_svf: CytomicSvf,

    // Layer 4: Metallic ring partials
    ring_env: f32,
    ring_decay: f32,
    ring_gain: f32,
    ring_phase1: f32,
    ring_inc1: f32,
    ring_phase2: f32,
    ring_inc2: f32,
}

impl Default for Voice {
    fn default() -> Self {
        Self {
            active: false,
            age: 0,
            last_peak_env: 0.0,
            gain_l: 1.0,
            gain_r: 1.0,
            output_gain: 1.0,
            trans_env: 0.0,
            trans_attack: 0.0,
            trans_attack_step: 1.0,
            trans_decay: 0.0,
            trans_gain: 0.0,
            trans_highpass: false,
            trans_svf: CytomicSvf::default(),
            dual_delay_samples: 0,
            dual_env: 0.0,
            dual_decay: 0.0,
            dual_gain: 0.0,
            dual_svf: CytomicSvf::default(),
            body_env: 0.0,
            body_attack: 0.0,
            body_attack_step: 1.0,
            body_decay: 0.0,
            body_gain: 0.0,
            body_phase: 0.0,
            body_freq_cur: 0.0,
            body_freq_end: 0.0,
            body_pitch_decay: 0.0,
            cavity_env: 0.0,
            cavity_attack: 0.0,
            cavity_attack_step: 1.0,
            cavity_decay: 0.0,
            cavity_gain: 0.0,
            cavity_svf: CytomicSvf::default(),
            ring_env: 0.0,
            ring_decay: 0.0,
            ring_gain: 0.0,
            ring_phase1: 0.0,
            ring_inc1: 0.0,
            ring_phase2: 0.0,
            ring_inc2: 0.0,
        }
    }
}

impl Voice {
    #[inline]
    fn initial_peak_env(&self) -> f32 {
        let peak = self
            .trans_gain
            .max(self.dual_gain)
            .max(self.body_gain)
            .max(self.cavity_gain)
            .max(self.ring_gain);
        peak * self.output_gain
    }

    #[inline]
    fn render_sample(
        &mut self,
        rng: &mut XorShift64,
        inv_sr: f32,
        bp_noise_scale: f32,
    ) -> (f32, f32) {
        let mut sum = 0.0_f32;
        let mut peak_env = 0.0_f32;

        let noise = rng.next_bipolar();

        if self.trans_env > VOICE_STOP_THRESHOLD {
            self.trans_attack = (self.trans_attack + self.trans_attack_step).min(1.0);
            let env = self.trans_env * self.trans_attack;
            let filtered = if self.trans_highpass {
                self.trans_svf.process_hp(noise)
            } else {
                self.trans_svf.process_bp(noise) * bp_noise_scale
            };
            sum += filtered * env * self.trans_gain;
            self.trans_env *= self.trans_decay;
            peak_env = peak_env.max(self.trans_env * self.trans_gain);
        }

        if self.dual_gain > 0.0 {
            if self.dual_delay_samples > 0 {
                self.dual_delay_samples -= 1;
                peak_env = peak_env.max(self.dual_gain);
            } else if self.dual_env > VOICE_STOP_THRESHOLD {
                let noise2 = rng.next_bipolar();
                let filtered = self.dual_svf.process_bp(noise2) * bp_noise_scale;
                sum += filtered * self.dual_env * self.dual_gain;
                self.dual_env *= self.dual_decay;
                peak_env = peak_env.max(self.dual_env * self.dual_gain);
            }
        }

        if self.body_env > VOICE_STOP_THRESHOLD {
            self.body_attack = (self.body_attack + self.body_attack_step).min(1.0);
            let env = self.body_env * self.body_attack;
            let s = self.body_phase.sin();
            sum += s * env * self.body_gain;

            self.body_phase += TAU * self.body_freq_cur * inv_sr;
            if self.body_phase >= TAU {
                self.body_phase -= TAU;
            }
            self.body_freq_cur =
                self.body_freq_end + (self.body_freq_cur - self.body_freq_end) * self.body_pitch_decay;
            self.body_env *= self.body_decay;
            peak_env = peak_env.max(self.body_env * self.body_gain);
        }

        if self.cavity_env > VOICE_STOP_THRESHOLD {
            self.cavity_attack = (self.cavity_attack + self.cavity_attack_step).min(1.0);
            let env = self.cavity_env * self.cavity_attack;
            let filtered = self.cavity_svf.process_bp(noise) * bp_noise_scale;
            sum += filtered * env * self.cavity_gain;
            self.cavity_env *= self.cavity_decay;
            peak_env = peak_env.max(self.cavity_env * self.cavity_gain);
        }

        if self.ring_gain > 0.0 && self.ring_env > VOICE_STOP_THRESHOLD {
            let s = 0.65 * self.ring_phase1.sin() + 0.35 * self.ring_phase2.sin();
            sum += s * self.ring_env * self.ring_gain;
            self.ring_phase1 += self.ring_inc1;
            if self.ring_phase1 >= TAU {
                self.ring_phase1 -= TAU;
            }
            self.ring_phase2 += self.ring_inc2;
            if self.ring_phase2 >= TAU {
                self.ring_phase2 -= TAU;
            }
            self.ring_env *= self.ring_decay;
            peak_env = peak_env.max(self.ring_env * self.ring_gain);
        }

        self.last_peak_env = peak_env * self.output_gain;
        if peak_env <= VOICE_STOP_THRESHOLD {
            self.active = false;
            self.last_peak_env = 0.0;
        }

        let out = sum * self.output_gain;
        (out * self.gain_l, out * self.gain_r)
    }
}

pub struct SynthEngine {
    sample_rate: f32,
    inv_sr: f32,
    bp_noise_scale: f32,
    params: DspParams,
    voices: [Voice; MAX_VOICES],
    voice_counter: u64,
    active_count: usize,
    rng: XorShift64,
    dc_l: DcBlocker,
    dc_r: DcBlocker,
}

impl SynthEngine {
    pub fn new(sample_rate: f32, params: DspParams) -> Self {
        let sr = sample_rate.clamp(8_000.0, 192_000.0);
        let mut dc_l = DcBlocker::default();
        let mut dc_r = DcBlocker::default();
        dc_l.configure(sr);
        dc_r.configure(sr);

        Self {
            sample_rate: sr,
            inv_sr: 1.0 / sr,
            bp_noise_scale: (sr / REF_SAMPLE_RATE).sqrt(),
            params,
            voices: [Voice::default(); MAX_VOICES],
            voice_counter: 0,
            active_count: 0,
            rng: XorShift64::new(0xD5C1_1C00_4800_0001),
            dc_l,
            dc_r,
        }
    }

    pub fn sample_rate(&self) -> f32 {
        self.sample_rate
    }

    pub fn set_sample_rate(&mut self, sample_rate: f32) {
        let sr = sample_rate.clamp(8_000.0, 192_000.0);
        self.sample_rate = sr;
        self.inv_sr = 1.0 / sr;
        self.bp_noise_scale = (sr / REF_SAMPLE_RATE).sqrt();
        self.dc_l.configure(sr);
        self.dc_r.configure(sr);
    }

    pub fn set_params(&mut self, params: DspParams) {
        self.params = params;
    }

    pub fn active_voice_count(&self) -> usize {
        self.active_count
    }

    fn allocate_voice_slot(&mut self) -> usize {
        let limit = (self.params.max_voices as usize).clamp(1, MAX_VOICES);
        let pool = &self.voices[..limit];
        if let Some(idx) = pool.iter().position(|v| !v.active) {
            return idx;
        }
        // Steal the quietest active voice (tie-breaking by oldest age) to avoid audible pops.
        pool.iter()
            .enumerate()
            .min_by(|(_, a), (_, b)| {
                a.last_peak_env
                    .total_cmp(&b.last_peak_env)
                    .then_with(|| a.age.cmp(&b.age))
            })
            .map_or(0, |(idx, _)| idx)
    }

    pub fn trigger(&mut self, msg: KeyEventMsg) {
        let is_release = matches!(msg.action, KeyAction::Release);
        if is_release && !self.params.enable_key_release {
            return;
        }

        let slot = self.allocate_voice_slot();
        self.voice_counter = self.voice_counter.wrapping_add(1);
        let age = self.voice_counter;

        let sr = self.sample_rate;
        let rand_amt = self.params.randomization.clamp(0.0, 1.0);

        // Per-keystroke micro-randomization + deterministic keycap tonal fingerprint.
        let key_pitch_fp = 1.0 + 0.025 * key_fingerprint(msg.code, 1);
        let key_cavity_fp = 1.0 + 0.030 * key_fingerprint(msg.code, 2);
        let stroke_pitch = 1.0 + self.rng.next_bipolar() * 0.055 * rand_amt;
        let stroke_timbre = 1.0 + self.rng.next_bipolar() * 0.065 * rand_amt;
        let stroke_gain = 1.0 + self.rng.next_bipolar() * 0.14 * rand_amt;
        let stroke_decay = 1.0 + self.rng.next_bipolar() * 0.05 * rand_amt;

        // Stereo spatialization.
        let pan_raw = if matches!(msg.class, KeyClass::Mouse) {
            0.22
        } else {
            keycode_pan_position(msg.code)
        };
        let pan = (pan_raw * 0.32 * self.params.stereo_width.clamp(0.0, 1.0)).clamp(-0.6, 0.6);
        let angle = (pan + 1.0) * (PI * 0.25);
        // Normalized so center (pan == 0) yields 1.0 on both channels.
        let gain_l = angle.cos() * std::f32::consts::SQRT_2;
        let gain_r = angle.sin() * std::f32::consts::SQRT_2;

        let mut v = Voice {
            active: true,
            age,
            gain_l,
            gain_r,
            ..Voice::default()
        };

        if matches!(msg.class, KeyClass::Mouse) {
            // Dedicated crisp micro-switch mouse click voice.
            let pitch = stroke_pitch * if is_release { 1.28 } else { 1.0 };
            let gain_scale = stroke_gain * if is_release { 0.42 } else { 0.82 };
            v.output_gain = gain_scale;

            v.trans_gain = 0.85;
            v.trans_env = 1.0;
            v.trans_attack = 0.0;
            v.trans_attack_step = attack_step(0.10, sr);
            v.trans_decay = decay_coeff(if is_release { 0.9 } else { 1.4 } * stroke_decay, sr);
            v.trans_highpass = false;
            v.trans_svf.configure(4900.0 * pitch, 3.8, sr);

            v.body_gain = 0.22;
            v.body_env = 1.0;
            v.body_attack = 0.0;
            v.body_attack_step = attack_step(0.15, sr);
            v.body_decay = decay_coeff(if is_release { 3.5 } else { 5.5 } * stroke_decay, sr);
            v.body_freq_cur = 520.0 * pitch;
            v.body_freq_end = 260.0 * pitch;
            v.body_pitch_decay = decay_coeff(2.5, sr);

            v.cavity_gain = 0.26;
            v.cavity_env = 1.0;
            v.cavity_attack = 0.0;
            v.cavity_attack_step = attack_step(0.15, sr);
            v.cavity_decay = decay_coeff(4.5 * stroke_decay, sr);
            v.cavity_svf.configure(1950.0 * stroke_timbre, 2.2, sr);

            v.last_peak_env = v.initial_peak_env();
            self.voices[slot] = v;
            self.recount_active();
            return;
        }

        let spec = PRESET_SPECS[self.params.preset as usize];
        let stab = self.params.stabilizer_depth.clamp(0.50, 1.50);

        let (class_pitch, class_decay, class_gain, add_stab_tick) = match msg.class {
            KeyClass::Space => (
                (1.0 - 0.30 * stab).clamp(0.55, 0.92),
                1.0 + 0.36 * stab,
                1.0 + 0.22 * stab,
                !is_release,
            ),
            KeyClass::EnterBackspace => (
                (1.0 - 0.18 * stab).clamp(0.68, 0.95),
                1.0 + 0.20 * stab,
                1.0 + 0.14 * stab,
                false,
            ),
            KeyClass::Modifier => (0.90, 1.06, 0.88, false),
            KeyClass::Alpha | KeyClass::Mouse => (1.0, 1.0, 1.0, false),
        };

        let rel_pitch = if is_release {
            spec.release_pitch_mult
        } else {
            1.0
        };
        let rel_decay = if is_release {
            spec.release_decay_mult
        } else {
            1.0
        };
        let rel_gain = if is_release {
            self.params.release_volume.clamp(0.10, 0.80)
        } else {
            1.0
        };

        let pitch_mult = class_pitch * key_pitch_fp * stroke_pitch * rel_pitch;
        let decay_mult = class_decay * stroke_decay * rel_decay;
        let timbre_mult = class_pitch.sqrt() * key_cavity_fp * stroke_timbre * rel_pitch.sqrt();

        v.output_gain = spec.output_gain * class_gain * stroke_gain * rel_gain;

        // Layer 1: Actuation transient
        if spec.trans_gain > 0.0 {
            v.trans_gain = spec.trans_gain;
            v.trans_env = 1.0;
            v.trans_attack = 0.0;
            v.trans_attack_step = attack_step(spec.trans_attack_ms, sr);
            v.trans_decay = decay_coeff(spec.trans_decay_ms * decay_mult, sr);
            v.trans_highpass = spec.trans_highpass;
            v.trans_svf
                .configure(spec.trans_freq_hz * timbre_mult, spec.trans_q, sr);
        }

        // Layer 1b: Dual burst (preset click-bar or Spacebar stabilizer wire tick)
        if !is_release && spec.dual_trans_gain > 0.0 {
            v.dual_gain = spec.dual_trans_gain;
            v.dual_delay_samples =
                ((spec.dual_trans_delay_ms * 0.001 * sr).round() as u32).max(1);
            v.dual_env = 1.0;
            v.dual_decay = decay_coeff(1.6 * stroke_decay, sr);
            v.dual_svf
                .configure(spec.dual_trans_freq_hz * timbre_mult, 2.8, sr);
        } else if add_stab_tick {
            v.dual_gain = 0.16 * stab;
            v.dual_delay_samples = ((0.0024 * sr).round() as u32).max(1);
            v.dual_env = 1.0;
            v.dual_decay = decay_coeff(1.9 * stroke_decay, sr);
            v.dual_svf.configure(2950.0 * stroke_timbre, 2.4, sr);
        }

        // Layer 2: Bottom-out modal body (softer on key-up release)
        if spec.body_gain > 0.0 {
            v.body_gain = spec.body_gain * if is_release { 0.55 } else { 1.0 };
            v.body_env = 1.0;
            v.body_attack = 0.0;
            v.body_attack_step = attack_step(spec.body_attack_ms, sr);
            v.body_decay = decay_coeff(spec.body_decay_ms * decay_mult, sr);
            v.body_freq_cur = spec.body_start_hz * pitch_mult;
            v.body_freq_end = spec.body_end_hz * pitch_mult;
            v.body_pitch_decay = decay_coeff(spec.body_pitch_ms * rel_decay, sr);
        }

        // Layer 3: Housing cavity resonance
        if spec.cavity_gain > 0.0 {
            v.cavity_gain = spec.cavity_gain;
            v.cavity_env = 1.0;
            v.cavity_attack = 0.0;
            v.cavity_attack_step = attack_step(spec.cavity_attack_ms, sr);
            v.cavity_decay = decay_coeff(spec.cavity_decay_ms * decay_mult, sr);
            v.cavity_svf
                .configure(spec.cavity_freq_hz * timbre_mult, spec.cavity_q, sr);
        }

        // Layer 4: Metallic ring (enabled on typewriter & crisp clicky; accented on typewriter Enter)
        let enter_carriage_accent = !is_release
            && matches!(self.params.preset, PresetId::Typewriter)
            && matches!(msg.code, 28 | 96);
        if spec.ring_gain > 0.0 && !is_release {
            v.ring_gain = spec.ring_gain * if enter_carriage_accent { 1.75 } else { 1.0 };
            v.ring_env = 1.0;
            let ring_decay_ms =
                spec.ring_decay_ms * stroke_decay * if enter_carriage_accent { 1.6 } else { 1.0 };
            v.ring_decay = decay_coeff(ring_decay_ms, sr);
            let f1 = spec.ring_freq1_hz
                * stroke_pitch
                * if enter_carriage_accent { 0.82 } else { 1.0 };
            let f2 = spec.ring_freq2_hz
                * stroke_pitch
                * if enter_carriage_accent { 0.85 } else { 1.0 };
            v.ring_inc1 = TAU * f1.clamp(200.0, sr * 0.44) * self.inv_sr;
            v.ring_inc2 = TAU * f2.clamp(200.0, sr * 0.44) * self.inv_sr;
        }

        v.last_peak_env = v.initial_peak_env();
        self.voices[slot] = v;
        self.recount_active();
    }

    fn recount_active(&mut self) {
        let mut count = 0;
        for v in &self.voices {
            if v.active {
                count += 1;
            }
        }
        self.active_count = count;
    }

    pub fn render(&mut self, out_interleaved: &mut [f32]) {
        if self.active_count == 0
            && self.dc_l.y1.abs() < 1e-7
            && self.dc_r.y1.abs() < 1e-7
            && self.dc_l.x1.abs() < 1e-7
            && self.dc_r.x1.abs() < 1e-7
        {
            out_interleaved.fill(0.0);
            return;
        }

        let master_vol = self.params.volume.clamp(0.05, 1.50);
        let inv_sr = self.inv_sr;
        let bp_noise_scale = self.bp_noise_scale;

        for frame in out_interleaved.as_chunks_mut::<2>().0 {
            let mut l = 0.0_f32;
            let mut r = 0.0_f32;

            for voice in &mut self.voices {
                if voice.active {
                    let (vl, vr) = voice.render_sample(&mut self.rng, inv_sr, bp_noise_scale);
                    l += vl;
                    r += vr;
                }
            }

            let out_l = soft_clip(self.dc_l.process(l * master_vol));
            let out_r = soft_clip(self.dc_r.process(r * master_vol));
            frame[0] = out_l;
            frame[1] = out_r;
        }

        self.recount_active();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_presets_render_finite_bounded_and_decay_cleanly() {
        for &rate in &[44_100.0_f32, 48_000.0_f32, 96_000.0_f32] {
            for &preset in &PresetId::ALL {
                let params = DspParams {
                    preset,
                    volume: 1.0,
                    ..DspParams::default()
                };
                let mut synth = SynthEngine::new(rate, params);

                for &(code, action) in &[
                    (30, KeyAction::Press),
                    (30, KeyAction::Release),
                    (57, KeyAction::Press),
                    (28, KeyAction::Press),
                    (0x110, KeyAction::Press),
                    (0x118, KeyAction::Press),
                ] {
                    synth.trigger(KeyEventMsg {
                        code,
                        action,
                        class: classify_keycode(code),
                        timestamp_ns: 0,
                    });
                }

                let total_frames = (rate * 0.5) as usize;
                let mut buf = vec![0.0_f32; total_frames * 2];
                synth.render(&mut buf);

                let mut peak = 0.0_f32;
                for &s in &buf {
                    assert!(s.is_finite(), "non-finite sample in preset {:?}", preset);
                    assert!(s.abs() <= 1.0, "sample exceeded [-1, 1] in preset {:?}", preset);
                    peak = peak.max(s.abs());
                }
                assert!(peak > 0.02, "preset {:?} produced near-silence", preset);
                assert_eq!(
                    synth.active_voice_count(),
                    0,
                    "voices did not decay within 500ms for preset {:?}",
                    preset
                );
            }
        }
    }

    #[test]
    fn max_polyphony_saturation_never_clips_beyond_unity() {
        let params = DspParams {
            preset: PresetId::CrispClicky,
            volume: 1.50,
            max_voices: MAX_VOICES as u8,
            ..DspParams::default()
        };
        let mut synth = SynthEngine::new(48_000.0, params);

        for i in 0..48u16 {
            synth.trigger(KeyEventMsg {
                code: 16 + (i % 30),
                action: KeyAction::Press,
                class: KeyClass::Alpha,
                timestamp_ns: 0,
            });
        }
        assert_eq!(synth.active_voice_count(), MAX_VOICES);

        let mut buf = vec![0.0_f32; 2048 * 2];
        synth.render(&mut buf);
        for &s in &buf {
            assert!(s.is_finite());
            assert!(s.abs() <= 1.0);
        }
    }

    #[test]
    fn spacebar_has_stronger_low_frequency_energy_than_alpha() {
        let params = DspParams {
            preset: PresetId::ThockyLinear,
            randomization: 0.0,
            stereo_width: 0.0,
            ..DspParams::default()
        };

        let render_one = |code: u16| -> Vec<f32> {
            let mut synth = SynthEngine::new(48_000.0, params);
            synth.trigger(KeyEventMsg {
                code,
                action: KeyAction::Press,
                class: classify_keycode(code),
                timestamp_ns: 0,
            });
            let mut buf = vec![0.0_f32; 4096 * 2];
            synth.render(&mut buf);
            buf.as_chunks::<2>().0.iter().map(|f| f[0]).collect()
        };

        let alpha = render_one(30); // KEY_A
        let space = render_one(57); // KEY_SPACE

        let energy = |samples: &[f32]| -> f32 { samples.iter().map(|s| s * s).sum() };
        assert!(energy(&space) > energy(&alpha));
    }

    #[test]
    fn bandpass_presets_preserve_rms_across_48khz_and_96khz() {
        for &preset in &[PresetId::ThockyLinear, PresetId::CreamyTactile, PresetId::CrispClicky] {
            let params = DspParams {
                preset,
                volume: 0.5,
                randomization: 0.0,
                stereo_width: 0.0,
                ..DspParams::default()
            };

            let render_rms = |rate: f32| -> f32 {
                let mut synth = SynthEngine::new(rate, params);
                let frames_per_hit = (rate * 0.05) as usize;
                let mut buf = vec![0.0_f32; frames_per_hit * 2];
                let mut energy = 0.0_f64;
                let mut total_samples = 0usize;

                for code in 16u16..32u16 {
                    synth.trigger(KeyEventMsg {
                        code,
                        action: KeyAction::Press,
                        class: KeyClass::Alpha,
                        timestamp_ns: 0,
                    });
                    synth.render(&mut buf);
                    for frame in buf.as_chunks::<2>().0 {
                        let s = frame[0] as f64;
                        energy += s * s;
                        total_samples += 1;
                    }
                }
                (energy / total_samples as f64).sqrt() as f32
            };

            let rms_48k = render_rms(48_000.0);
            let rms_96k = render_rms(96_000.0);
            let ratio = rms_96k / rms_48k;
            assert!(
                (0.85..=1.15).contains(&ratio),
                "preset {:?} RMS drifted across sample rates: 48k={rms_48k}, 96k={rms_96k}, ratio={ratio}",
                preset
            );
        }
    }

    #[test]
    fn voice_stealing_replaces_quietest_active_voice() {
        let params = DspParams {
            preset: PresetId::ThockyLinear,
            max_voices: 2,
            randomization: 0.0,
            enable_key_release: true,
            release_volume: 0.15,
            ..DspParams::default()
        };
        let mut synth = SynthEngine::new(48_000.0, params);

        // Slot 0: loud spacebar press
        synth.trigger(KeyEventMsg {
            code: 57,
            action: KeyAction::Press,
            class: KeyClass::Space,
            timestamp_ns: 0,
        });
        // Slot 1: quiet alpha key-up release (younger, but much quieter)
        synth.trigger(KeyEventMsg {
            code: 30,
            action: KeyAction::Release,
            class: KeyClass::Alpha,
            timestamp_ns: 0,
        });

        let mut buf = vec![0.0_f32; 64 * 2];
        synth.render(&mut buf);
        let slot0_age = synth.voices[0].age;

        // Third trigger must steal slot 1 (quietest), keeping slot 0 (spacebar) intact.
        synth.trigger(KeyEventMsg {
            code: 31,
            action: KeyAction::Press,
            class: KeyClass::Alpha,
            timestamp_ns: 0,
        });
        assert_eq!(synth.voices[0].age, slot0_age);
        assert_eq!(synth.voices[1].age, 3);
    }
}
