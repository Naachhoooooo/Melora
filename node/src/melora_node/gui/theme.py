"""Swiss-utilitarian light theme and ttk style configuration for Melora Node."""

from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk

# High-contrast accessible light palette (WCAG AA+ ink ratios)
COLORS = {
    "bg": "#F8FAFC",
    "surface": "#FFFFFF",
    "surface_alt": "#F1F5F9",
    "border": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "ink": "#0F172A",
    "ink_secondary": "#475569",
    "ink_muted": "#64748B",
    "accent": "#1D4ED8",
    "accent_hover": "#1E40AF",
    "accent_soft": "#EFF6FF",
    "ok": "#15803D",
    "ok_soft": "#F0FDF4",
    "warn": "#B45309",
    "warn_soft": "#FFFBEB",
    "error": "#B91C1C",
    "error_soft": "#FEF2F2",
    "log_bg": "#FFFFFF",
    "log_info": "#334155",
    "log_match": "#1D4ED8",
    "log_backend": "#0F766E",
    "log_publish": "#15803D",
    "log_warn": "#B45309",
    "log_error": "#B91C1C",
}


def resolve_fonts() -> dict[str, tuple[str, int] | tuple[str, int, str]]:
    """Return crisp OS-native sans-serif and monospace font tuples."""
    if sys.platform == "darwin":
        sans = "SF Pro Text"
        mono = "Menlo"
    elif sys.platform.startswith("win"):
        sans = "Segoe UI"
        mono = "Consolas"
    else:
        sans = "DejaVu Sans"
        mono = "DejaVu Sans Mono"

    return {
        "title": (sans, 14, "bold"),
        "heading": (sans, 11, "bold"),
        "section": (sans, 10, "bold"),
        "body": (sans, 10),
        "body_bold": (sans, 10, "bold"),
        "small": (sans, 9),
        "small_bold": (sans, 9, "bold"),
        "metric": (sans, 16, "bold"),
        "mono": (mono, 9),
        "mono_bold": (mono, 9, "bold"),
    }


def apply_theme(root: tk.Tk) -> dict[str, tuple[str, int] | tuple[str, int, str]]:
    """Configure root window palette and custom ttk styles."""
    fonts = resolve_fonts()
    root.configure(background=COLORS["bg"])

    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    # Base containers
    style.configure("App.TFrame", background=COLORS["bg"])
    style.configure("Header.TFrame", background=COLORS["surface"])
    style.configure(
        "Card.TFrame",
        background=COLORS["surface"],
        borderwidth=1,
        relief="solid",
    )
    style.configure("Surface.TFrame", background=COLORS["surface"])
    style.configure("Subtle.TFrame", background=COLORS["surface_alt"])

    # Typography labels
    style.configure(
        "AppTitle.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["title"],
    )
    style.configure(
        "Version.TLabel",
        background=COLORS["surface_alt"],
        foreground=COLORS["ink_secondary"],
        font=fonts["mono_bold"],
        padding=(6, 2),
    )
    style.configure(
        "CardHeading.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["section"],
    )
    style.configure(
        "FieldKey.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink_muted"],
        font=fonts["small"],
    )
    style.configure(
        "FieldVal.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["body"],
    )
    style.configure(
        "FieldValBold.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["body_bold"],
    )
    style.configure(
        "MonoVal.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["mono"],
    )
    style.configure(
        "Muted.TLabel",
        background=COLORS["bg"],
        foreground=COLORS["ink_muted"],
        font=fonts["small"],
    )
    style.configure(
        "SurfaceMuted.TLabel",
        background=COLORS["surface"],
        foreground=COLORS["ink_muted"],
        font=fonts["small"],
    )
    style.configure(
        "MetricNum.TLabel",
        background=COLORS["surface_alt"],
        foreground=COLORS["ink"],
        font=fonts["metric"],
    )
    style.configure(
        "MetricLabel.TLabel",
        background=COLORS["surface_alt"],
        foreground=COLORS["ink_muted"],
        font=fonts["small"],
    )

    # Explicit status labels (text + color)
    style.configure(
        "StatusOffline.TLabel",
        background=COLORS["surface_alt"],
        foreground=COLORS["ink_secondary"],
        font=fonts["small_bold"],
        padding=(8, 3),
    )
    style.configure(
        "StatusOk.TLabel",
        background=COLORS["ok_soft"],
        foreground=COLORS["ok"],
        font=fonts["small_bold"],
        padding=(8, 3),
    )
    style.configure(
        "StatusWarn.TLabel",
        background=COLORS["warn_soft"],
        foreground=COLORS["warn"],
        font=fonts["small_bold"],
        padding=(8, 3),
    )
    style.configure(
        "StatusError.TLabel",
        background=COLORS["error_soft"],
        foreground=COLORS["error"],
        font=fonts["small_bold"],
        padding=(8, 3),
    )

    # Buttons
    style.configure(
        "Primary.TButton",
        background=COLORS["accent"],
        foreground="#FFFFFF",
        font=fonts["small_bold"],
        padding=(12, 6),
        borderwidth=0,
        focusthickness=1,
        focuscolor=COLORS["accent"],
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", COLORS["border_strong"]),
            ("active", COLORS["accent_hover"]),
            ("pressed", COLORS["accent_hover"]),
        ],
        foreground=[("disabled", "#F8FAFC")],
    )

    style.configure(
        "Danger.TButton",
        background=COLORS["error"],
        foreground="#FFFFFF",
        font=fonts["small_bold"],
        padding=(12, 6),
        borderwidth=0,
    )
    style.map(
        "Danger.TButton",
        background=[
            ("disabled", COLORS["border_strong"]),
            ("active", "#991B1B"),
            ("pressed", "#991B1B"),
        ],
        foreground=[("disabled", "#F8FAFC")],
    )

    style.configure(
        "Secondary.TButton",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["small_bold"],
        padding=(10, 5),
        borderwidth=1,
        relief="solid",
        bordercolor=COLORS["border_strong"],
    )
    style.map(
        "Secondary.TButton",
        background=[
            ("disabled", COLORS["surface_alt"]),
            ("active", COLORS["surface_alt"]),
            ("pressed", COLORS["border"]),
        ],
        foreground=[("disabled", COLORS["ink_muted"])],
    )

    # Checkbutton & inputs
    style.configure(
        "Header.TCheckbutton",
        background=COLORS["surface"],
        foreground=COLORS["ink_secondary"],
        font=fonts["small_bold"],
    )
    style.configure(
        "Surface.TCheckbutton",
        background=COLORS["surface"],
        foreground=COLORS["ink"],
        font=fonts["body"],
    )
    style.configure(
        "App.TCheckbutton",
        background=COLORS["bg"],
        foreground=COLORS["ink_secondary"],
        font=fonts["small_bold"],
    )
    style.configure(
        "TEntry",
        fieldbackground="#FFFFFF",
        foreground=COLORS["ink"],
        bordercolor=COLORS["border_strong"],
        padding=(6, 4),
    )
    style.configure(
        "TCombobox",
        fieldbackground="#FFFFFF",
        foreground=COLORS["ink"],
        bordercolor=COLORS["border_strong"],
        padding=(6, 4),
    )
    style.configure(
        "TSpinbox",
        fieldbackground="#FFFFFF",
        foreground=COLORS["ink"],
        bordercolor=COLORS["border_strong"],
        padding=(6, 4),
    )

    # Progress bars
    style.configure(
        "Melora.Horizontal.TProgressbar",
        troughcolor=COLORS["surface_alt"],
        background=COLORS["accent"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["accent"],
        darkcolor=COLORS["accent"],
        thickness=10,
    )
    style.configure(
        "Transfer.Horizontal.TProgressbar",
        troughcolor=COLORS["surface_alt"],
        background=COLORS["ok"],
        bordercolor=COLORS["border"],
        lightcolor=COLORS["ok"],
        darkcolor=COLORS["ok"],
        thickness=8,
    )

    return fonts
