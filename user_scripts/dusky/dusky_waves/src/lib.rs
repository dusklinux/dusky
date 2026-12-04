//! Dusky Waves: Native Rust Wayland `zwlr_layer_shell_v1` audio visualizer for
//! Arch Linux / Hyprland (`wgpu` 27 Vulkan/EGL + `tiny-skia` software fallback +
//! Cava 1.0.0 16-bit PipeWire).

pub mod audio;
pub mod config;
pub mod daemon;
pub mod dsp;
pub mod gpu;
pub mod hyprland;
pub mod ipc;
pub mod render;
pub mod theme;
pub mod watcher;
pub mod wayland;
