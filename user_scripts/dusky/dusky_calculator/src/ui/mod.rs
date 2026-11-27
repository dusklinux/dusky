//! UI root types and sub-modules for Dusky Calculator.

pub mod app;
pub mod style;
pub mod view;

pub type Element<'a, Message> =
    iced_core::Element<'a, Message, iced_core::Theme, crate::renderer::Renderer>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToastKind {
    Info,
    Success,
    Error,
}
