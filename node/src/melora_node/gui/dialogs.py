"""Modal dialogs for pairing setup, node configuration, public key export, and release updates."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from ..auth import Ed25519KeyStore
from ..config import (
    DEFAULT_PREFETCH_DEPTH,
    DEFAULT_PROVIDER_TIMEOUT_SEC,
    MAX_PREFETCH_DEPTH,
    MAX_PROVIDER_TIMEOUT_SEC,
    MIN_PREFETCH_DEPTH,
    MIN_PROVIDER_TIMEOUT_SEC,
    VALID_LIBRARY_LAYOUTS,
    NodeConfig,
    _normalize_github_repo,
    _validate_worker_url,
    default_cache_dir,
)
from ..engine.media import detect_js_runtimes, validate_cookies_file
from ..engine.providers import (
    PLUGINS_DIR,
    list_plugin_files,
    validate_cli_command,
    write_sample_plugin,
)
from ..updater import ApplyResult, UpdateInfo, is_frozen_binary
from .bridge import NodeController
from .theme import COLORS

COOKIE_BROWSERS = ("None", "chrome", "firefox", "edge", "brave", "safari")


def _open_folder_in_os(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def _center_dialog(dialog: tk.Toplevel, parent: tk.Misc, min_width: int, min_height: int) -> None:
    """Auto-size dialog to its actual requested content size (DPI-safe) and center on parent."""
    dialog.update_idletasks()
    screen_w = max(640, dialog.winfo_screenwidth())
    screen_h = max(480, dialog.winfo_screenheight())
    max_w = max(480, screen_w - 80)
    max_h = max(360, screen_h - 100)

    req_w = dialog.winfo_reqwidth() + 24
    req_h = dialog.winfo_reqheight() + 24
    width = min(max_w, max(min_width, req_w))
    height = min(max_h, max(min_height, req_h))

    px = parent.winfo_rootx()
    py = parent.winfo_rooty()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    x = max(24, min(screen_w - width - 24, px + (pw - width) // 2))
    y = max(24, min(screen_h - height - 48, py + (ph - height) // 2))

    dialog.minsize(min(min_width, width), min(min_height, height))
    dialog.geometry(f"{width}x{height}+{x}+{y}")


class SetupDialog(tk.Toplevel):
    """First-run pairing wizard: validate Worker URL, generate OS-Keyring Ed25519 key, copy pubkey."""

    def __init__(
        self,
        parent: tk.Tk,
        controller: NodeController,
        fonts: dict[str, tuple],
        *,
        on_saved: Callable[[NodeConfig], None],
    ) -> None:
        super().__init__(parent)
        self.title("Pair Melora Worker")
        self.configure(background=COLORS["bg"])
        self.transient(parent)
        self.grab_set()
        self.resizable(True, True)

        self._controller = controller
        self._fonts = fonts
        self._on_saved = on_saved
        self._saved_cfg: NodeConfig | None = None

        self.var_url = tk.StringVar(value="https://")
        self.var_label = tk.StringVar(value=socket.gethostname())
        self.var_health = tk.StringVar(value="Enter your Cloudflare Worker URL and test connectivity.")
        self.var_reg = tk.StringVar(value="")

        outer = ttk.Frame(self, style="App.TFrame", padding=18)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Pair Local Node with Melora Worker",
            font=fonts["heading"],
            background=COLORS["bg"],
            foreground=COLORS["ink"],
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text=(
                "Generates an Ed25519 keypair stored strictly in your OS Keyring. "
                "No bot tokens or secrets are ever written to disk."
            ),
            style="Muted.TLabel",
            wraplength=520,
            justify="left",
        ).pack(anchor="w", pady=(4, 14))

        form = ttk.Frame(outer, style="Card.TFrame", padding=14)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="Worker URL", style="FieldKey.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 8), padx=(0, 12)
        )
        url_row = ttk.Frame(form, style="Surface.TFrame")
        url_row.grid(row=0, column=1, sticky="ew", pady=(0, 8))
        url_row.columnconfigure(0, weight=1)
        ttk.Entry(url_row, textvariable=self.var_url).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.btn_test = ttk.Button(
            url_row,
            text="Test /health",
            style="Secondary.TButton",
            command=self._test_connection,
        )
        self.btn_test.grid(row=0, column=1)

        ttk.Label(form, text="Node Label", style="FieldKey.TLabel").grid(
            row=1, column=0, sticky="w", pady=(0, 8), padx=(0, 12)
        )
        ttk.Entry(form, textvariable=self.var_label).grid(row=1, column=1, sticky="ew", pady=(0, 8))

        self.lbl_health = ttk.Label(
            form,
            textvariable=self.var_health,
            style="SurfaceMuted.TLabel",
            wraplength=480,
        )
        self.lbl_health.grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))

        # Registration output card (populated once key is generated)
        reg_card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        reg_card.pack(fill="x", pady=(12, 0))
        reg_card.columnconfigure(0, weight=1)

        ttk.Label(
            reg_card,
            text="Step 2 · Register Public Key in Telegram",
            style="CardHeading.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(
            reg_card,
            text="In Telegram DM, open /server -> Manage Public Keys -> Register Public Key, then paste:",
            style="SurfaceMuted.TLabel",
            wraplength=500,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 8))

        self.reg_entry = ttk.Entry(
            reg_card,
            textvariable=self.var_reg,
            state="readonly",
            font=fonts["mono"],
        )
        self.reg_entry.grid(row=2, column=0, sticky="ew", padx=(0, 8))
        self.btn_copy = ttk.Button(
            reg_card,
            text="Copy Key",
            style="Secondary.TButton",
            command=self._copy_key,
            state="disabled",
        )
        self.btn_copy.grid(row=2, column=1)

        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill="x", pady=(16, 0))
        self.btn_generate = ttk.Button(
            actions,
            text="Generate Ed25519 Key & Save",
            style="Primary.TButton",
            command=self._generate_and_save,
        )
        self.btn_generate.pack(side="left")
        ttk.Button(
            actions,
            text="Close",
            style="Secondary.TButton",
            command=self.destroy,
        ).pack(side="right")

        _center_dialog(self, parent, 600, 420)

    def _test_connection(self) -> None:
        raw_url = self.var_url.get().strip()
        self.btn_test.configure(state="disabled")
        self.var_health.set("Checking Worker /health...")

        def _done(ok: bool, detail: str) -> None:
            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self.btn_test.configure(state="normal")
                prefix = "Connected: " if ok else "Check failed: "
                self.var_health.set(f"{prefix}{detail}")
                self.lbl_health.configure(
                    foreground=COLORS["ok"] if ok else COLORS["error"]
                )

            self.after(0, _apply)

        self._controller.test_health_async(raw_url, _done)

    def _generate_and_save(self) -> None:
        try:
            clean_url = _validate_worker_url(self.var_url.get())
        except ValueError as exc:
            messagebox.showerror("Invalid Worker URL", str(exc), parent=self)
            return

        label = self.var_label.get().strip() or socket.gethostname()
        try:
            key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
            cfg = NodeConfig(
                worker_url=clean_url,
                key_id=key_id,
                hostname=label,
                local_library_dir=str(default_cache_dir()),
            )
            cfg.save()
        except Exception as exc:
            messagebox.showerror("Key Generation Failed", str(exc), parent=self)
            return

        self._saved_cfg = cfg
        self.var_reg.set(f"{key_id} {pub_b64} {label}")
        self.btn_copy.configure(state="normal")
        self.btn_generate.configure(text="Key Generated & Saved", state="disabled")
        self.var_health.set("Private key stored in OS Keyring and config saved to ~/.melora/config.json.")
        self.lbl_health.configure(foreground=COLORS["ok"])
        self._on_saved(cfg)

    def _copy_key(self) -> None:
        val = self.var_reg.get().strip()
        if not val:
            return
        self.clipboard_clear()
        self.clipboard_append(val)
        self.btn_copy.configure(text="Copied")
        self.after(1500, lambda: self.winfo_exists() and self.btn_copy.configure(text="Copy Key"))


class SettingsDialog(tk.Toplevel):
    """Non-secret configuration dialog for ~/.melora/config.json."""

    def __init__(
        self,
        parent: tk.Tk,
        cfg: NodeConfig,
        controller: NodeController,
        fonts: dict[str, tuple],
        *,
        on_saved: Callable[[NodeConfig], None],
    ) -> None:
        super().__init__(parent)
        self.title("Node Settings")
        self.configure(background=COLORS["bg"])
        self.transient(parent)
        self.grab_set()
        self.resizable(True, True)

        self._cfg = cfg
        self._controller = controller
        self._on_saved = on_saved

        self.var_url = tk.StringVar(value=cfg.worker_url)
        self.var_label = tk.StringVar(value=cfg.hostname)
        self.var_health = tk.StringVar(value="")
        self.var_cookies_file = tk.StringVar(value=cfg.cookies_file or "")
        self.var_cookies_browser = tk.StringVar(value=cfg.cookies_browser or "None")
        self.var_lib_dir = tk.StringVar(value=cfg.local_library_dir or "")
        self.var_watch_dir = tk.StringVar(value=cfg.lossless_watch_dir or "")
        self.var_mirror = tk.BooleanVar(value=cfg.mirror_local_library)
        self.var_layout = tk.StringVar(value=cfg.local_library_layout)
        self.var_auto_upgrade = tk.BooleanVar(value=cfg.auto_upgrade_local_lossless)
        self.var_sync_pl = tk.BooleanVar(value=cfg.sync_local_playlists)
        self.var_m3u8 = tk.BooleanVar(value=cfg.write_m3u8)
        self.var_ext_cmd = tk.StringVar(value=cfg.external_cli_command)
        self.var_ext_timeout = tk.IntVar(value=cfg.external_cli_timeout_sec)
        self.var_ext_status = tk.StringVar(value="")
        self.var_plugins_info = tk.StringVar(value=self._plugins_summary())
        self.var_mb = tk.BooleanVar(value=cfg.enable_musicbrainz_enrichment)
        self.var_prefetch = tk.IntVar(value=cfg.prefetch_depth)
        self.var_github_repo = tk.StringVar(value=cfg.github_repo)
        self.var_auto_update = tk.BooleanVar(value=cfg.auto_check_updates)

        outer = ttk.Frame(self, style="App.TFrame", padding=18)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Local Node Settings",
            font=fonts["heading"],
            background=COLORS["bg"],
            foreground=COLORS["ink"],
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text="Stored in ~/.melora/config.json (non-secret preferences only).",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(2, 12))

        card = ttk.Frame(outer, style="Card.TFrame", padding=14)
        card.pack(fill="x")
        card.columnconfigure(1, weight=1)

        # Row 0: Worker URL
        ttk.Label(card, text="Worker URL", style="FieldKey.TLabel").grid(
            row=0, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        url_row = ttk.Frame(card, style="Surface.TFrame")
        url_row.grid(row=0, column=1, sticky="ew", pady=4)
        url_row.columnconfigure(0, weight=1)
        ttk.Entry(url_row, textvariable=self.var_url).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.btn_test = ttk.Button(
            url_row, text="Test", style="Secondary.TButton", command=self._test_url
        )
        self.btn_test.grid(row=0, column=1)

        # Row 1: Node Label
        ttk.Label(card, text="Node Label", style="FieldKey.TLabel").grid(
            row=1, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        ttk.Entry(card, textvariable=self.var_label).grid(row=1, column=1, sticky="ew", pady=4)

        # Row 2: Health feedback
        self.lbl_health = ttk.Label(card, textvariable=self.var_health, style="SurfaceMuted.TLabel")
        self.lbl_health.grid(row=2, column=1, sticky="w", pady=(0, 4))

        # Row 3: Cookies file
        ttk.Label(card, text="YouTube Cookies File", style="FieldKey.TLabel").grid(
            row=3, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        cf_row = ttk.Frame(card, style="Surface.TFrame")
        cf_row.grid(row=3, column=1, sticky="ew", pady=4)
        cf_row.columnconfigure(0, weight=1)
        ttk.Entry(cf_row, textvariable=self.var_cookies_file).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ttk.Button(
            cf_row, text="Browse", style="Secondary.TButton", command=self._browse_cookies
        ).grid(row=0, column=1, padx=(0, 4))
        ttk.Button(
            cf_row,
            text="Clear",
            style="Secondary.TButton",
            command=lambda: self.var_cookies_file.set(""),
        ).grid(row=0, column=2)

        # Row 4: Cookies browser
        ttk.Label(card, text="Cookies Browser", style="FieldKey.TLabel").grid(
            row=4, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        ttk.Combobox(
            card,
            textvariable=self.var_cookies_browser,
            values=COOKIE_BROWSERS,
            state="readonly",
            width=18,
        ).grid(row=4, column=1, sticky="w", pady=4)

        # Row 5: Local Cache / Library Dir
        ttk.Label(card, text="Local Cache Folder", style="FieldKey.TLabel").grid(
            row=5, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        ld_row = ttk.Frame(card, style="Surface.TFrame")
        ld_row.grid(row=5, column=1, sticky="ew", pady=4)
        ld_row.columnconfigure(0, weight=1)
        ttk.Entry(ld_row, textvariable=self.var_lib_dir).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ttk.Button(
            ld_row, text="Browse", style="Secondary.TButton", command=self._browse_library
        ).grid(row=0, column=1, padx=(0, 4))
        ttk.Button(
            ld_row,
            text="Default",
            style="Secondary.TButton",
            command=lambda: self.var_lib_dir.set(str(default_cache_dir())),
        ).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(
            ld_row,
            text="Clear",
            style="Secondary.TButton",
            command=lambda: self.var_lib_dir.set(""),
        ).grid(row=0, column=3)

        # Row 6: Optional Read-Only Lossless Watch Folder (Priority 0)
        ttk.Label(card, text="Lossless Watch Dir", style="FieldKey.TLabel").grid(
            row=6, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        wd_row = ttk.Frame(card, style="Surface.TFrame")
        wd_row.grid(row=6, column=1, sticky="ew", pady=4)
        wd_row.columnconfigure(0, weight=1)
        ttk.Entry(wd_row, textvariable=self.var_watch_dir).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ttk.Button(
            wd_row, text="Browse", style="Secondary.TButton", command=self._browse_watch_dir
        ).grid(row=0, column=1, padx=(0, 4))
        ttk.Button(
            wd_row,
            text="Clear",
            style="Secondary.TButton",
            command=lambda: self.var_watch_dir.set(""),
        ).grid(row=0, column=2)

        # Row 7: Library Layout + Mirror
        ttk.Label(card, text="Cache Layout", style="FieldKey.TLabel").grid(
            row=7, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        lay_row = ttk.Frame(card, style="Surface.TFrame")
        lay_row.grid(row=7, column=1, sticky="ew", pady=4)
        ttk.Combobox(
            lay_row,
            textvariable=self.var_layout,
            values=VALID_LIBRARY_LAYOUTS,
            state="readonly",
            width=16,
        ).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            lay_row,
            text="Persist downloaded tracks in local cache",
            variable=self.var_mirror,
            style="Surface.TCheckbutton",
        ).pack(side="left")

        # Row 8: Local Cache Sync & Auto-Upgrade options
        ttk.Label(card, text="Cache Options", style="FieldKey.TLabel").grid(
            row=8, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        lib_opts = ttk.Frame(card, style="Surface.TFrame")
        lib_opts.grid(row=8, column=1, sticky="w", pady=4)
        ttk.Checkbutton(
            lib_opts,
            text="Auto-replace on higher quality",
            variable=self.var_auto_upgrade,
            style="Surface.TCheckbutton",
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(
            lib_opts,
            text="Playlist folders + melora.json",
            variable=self.var_sync_pl,
            style="Surface.TCheckbutton",
        ).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(
            lib_opts,
            text=".m3u8",
            variable=self.var_m3u8,
            style="Surface.TCheckbutton",
        ).pack(side="left")

        # Row 9: Custom External CLI Audio Provider
        ttk.Label(card, text="External CLI Cmd", style="FieldKey.TLabel").grid(
            row=9, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        cli_row = ttk.Frame(card, style="Surface.TFrame")
        cli_row.grid(row=9, column=1, sticky="ew", pady=4)
        cli_row.columnconfigure(0, weight=1)
        ttk.Entry(cli_row, textvariable=self.var_ext_cmd, font=fonts["mono"]).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ttk.Button(
            cli_row, text="Test", style="Secondary.TButton", command=self._test_cli_provider
        ).grid(row=0, column=1, padx=(0, 4))
        ttk.Button(
            cli_row,
            text="Clear",
            style="Secondary.TButton",
            command=self._clear_cli_provider,
        ).grid(row=0, column=2)

        # Row 10: CLI Timeout + Placeholder hint & test output
        ttk.Label(card, text="CLI Timeout / Vars", style="FieldKey.TLabel").grid(
            row=10, column=0, sticky="w", pady=2, padx=(0, 12)
        )
        cli_meta = ttk.Frame(card, style="Surface.TFrame")
        cli_meta.grid(row=10, column=1, sticky="ew", pady=2)
        ttk.Spinbox(
            cli_meta,
            from_=MIN_PROVIDER_TIMEOUT_SEC,
            to=MAX_PROVIDER_TIMEOUT_SEC,
            increment=10,
            textvariable=self.var_ext_timeout,
            width=6,
        ).pack(side="left", padx=(0, 8))
        ttk.Label(
            cli_meta,
            text="sec  ·  Placeholders: {spotify_url} {isrc} {title} {artist} {out_dir}",
            style="SurfaceMuted.TLabel",
        ).pack(side="left")

        self.lbl_ext_status = ttk.Label(
            card, textvariable=self.var_ext_status, style="SurfaceMuted.TLabel", wraplength=520
        )
        self.lbl_ext_status.grid(row=11, column=1, sticky="w", pady=(0, 4))

        # Row 12: Python Plugins Manager
        ttk.Label(card, text="Audio Plugins", style="FieldKey.TLabel").grid(
            row=12, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        plug_row = ttk.Frame(card, style="Surface.TFrame")
        plug_row.grid(row=12, column=1, sticky="ew", pady=4)
        ttk.Label(plug_row, textvariable=self.var_plugins_info, style="MonoVal.TLabel").pack(
            side="left", padx=(0, 10)
        )
        ttk.Button(
            plug_row,
            text="Open Plugins Folder",
            style="Secondary.TButton",
            command=self._open_plugins_dir,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            plug_row,
            text="Write Sample Plugin",
            style="Secondary.TButton",
            command=self._create_sample_plugin,
        ).pack(side="left")

        # Row 13: Prefetch Depth
        ttk.Label(card, text="Lookahead Prefetch", style="FieldKey.TLabel").grid(
            row=13, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        pf_row = ttk.Frame(card, style="Surface.TFrame")
        pf_row.grid(row=13, column=1, sticky="w", pady=4)
        ttk.Spinbox(
            pf_row,
            from_=MIN_PREFETCH_DEPTH,
            to=MAX_PREFETCH_DEPTH,
            textvariable=self.var_prefetch,
            width=6,
        ).pack(side="left", padx=(0, 10))
        ttk.Label(
            pf_row,
            text="Concurrent tracks prepared ahead (1-4, default 2)",
            style="SurfaceMuted.TLabel",
        ).pack(side="left")

        # Row 14: MusicBrainz
        ttk.Label(card, text="Metadata Enrichment", style="FieldKey.TLabel").grid(
            row=14, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        ttk.Checkbutton(
            card,
            text="Enable Tier 2.5 MusicBrainz ISRC alias fallback",
            variable=self.var_mb,
            style="Surface.TCheckbutton",
        ).grid(row=14, column=1, sticky="w", pady=4)

        # Row 15: GitHub Auto-Updater Repository
        ttk.Label(card, text="Updates Repo", style="FieldKey.TLabel").grid(
            row=15, column=0, sticky="w", pady=4, padx=(0, 12)
        )
        upd_row = ttk.Frame(card, style="Surface.TFrame")
        upd_row.grid(row=15, column=1, sticky="ew", pady=4)
        upd_row.columnconfigure(0, weight=1)
        ttk.Entry(upd_row, textvariable=self.var_github_repo).grid(
            row=0, column=0, sticky="ew", padx=(0, 10)
        )
        ttk.Checkbutton(
            upd_row,
            text="Check on startup",
            variable=self.var_auto_update,
            style="Surface.TCheckbutton",
        ).grid(row=0, column=1)

        # Row 16: Diagnostics
        runtimes = ", ".join(detect_js_runtimes().keys()) or "none (install deno or node)"
        ttk.Label(card, text="JS Runtime", style="FieldKey.TLabel").grid(
            row=16, column=0, sticky="w", pady=(8, 2), padx=(0, 12)
        )
        ttk.Label(card, text=runtimes, style="MonoVal.TLabel").grid(
            row=16, column=1, sticky="w", pady=(8, 2)
        )

        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill="x", pady=(14, 0))
        ttk.Button(
            actions, text="Save Settings", style="Primary.TButton", command=self._save
        ).pack(side="left")
        ttk.Button(
            actions, text="Cancel", style="Secondary.TButton", command=self.destroy
        ).pack(side="right")

        _center_dialog(self, parent, 720, 620)

    def _test_url(self) -> None:
        self.btn_test.configure(state="disabled")
        self.var_health.set("Testing /health...")

        def _done(ok: bool, detail: str) -> None:
            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self.btn_test.configure(state="normal")
                self.var_health.set(f"{'OK: ' if ok else 'Failed: '}{detail}")
                self.lbl_health.configure(foreground=COLORS["ok"] if ok else COLORS["error"])

            self.after(0, _apply)

        self._controller.test_health_async(self.var_url.get().strip(), _done)

    def _browse_cookies(self) -> None:
        picked = filedialog.askopenfilename(
            parent=self,
            title="Select Netscape cookies.txt",
            filetypes=[("Cookies files", "*.txt"), ("All files", "*.*")],
        )
        if picked:
            self.var_cookies_file.set(picked)
            self.var_cookies_browser.set("None")
            ok, msg = validate_cookies_file(picked)
            self.var_health.set(f"Cookies: {msg}")
            self.lbl_health.configure(foreground=COLORS["ok"] if ok else COLORS["warn"])

    def _plugins_summary(self) -> str:
        found = list_plugin_files()
        if not found:
            return "0 active (~/.melora/plugins)"
        names = ", ".join(p.name for p in found[:2])
        suffix = f" +{len(found) - 2}" if len(found) > 2 else ""
        return f"{len(found)} active ({names}{suffix})"

    def _browse_library(self) -> None:
        picked = filedialog.askdirectory(
            parent=self,
            title="Select Local Cache / Music Library Folder",
        )
        if picked:
            self.var_lib_dir.set(picked)

    def _browse_watch_dir(self) -> None:
        picked = filedialog.askdirectory(
            parent=self,
            title="Select Read-Only Lossless Watch Folder",
        )
        if picked:
            self.var_watch_dir.set(picked)

    def _test_cli_provider(self) -> None:
        ok, msg = validate_cli_command(self.var_ext_cmd.get())
        self.var_ext_status.set(msg)
        self.lbl_ext_status.configure(foreground=COLORS["ok"] if ok else COLORS["error"])

    def _clear_cli_provider(self) -> None:
        self.var_ext_cmd.set("")
        self.var_ext_status.set("External CLI provider cleared.")
        self.lbl_ext_status.configure(foreground=COLORS["muted"])

    def _open_plugins_dir(self) -> None:
        try:
            _open_folder_in_os(PLUGINS_DIR)
            self.var_plugins_info.set(self._plugins_summary())
        except Exception as exc:
            messagebox.showerror("Open Folder Failed", str(exc), parent=self)

    def _create_sample_plugin(self) -> None:
        try:
            sample_path = write_sample_plugin()
            self.var_plugins_info.set(self._plugins_summary())
            self.var_ext_status.set(f"Sample template written to {sample_path}")
            self.lbl_ext_status.configure(foreground=COLORS["ok"])
        except Exception as exc:
            messagebox.showerror("Sample Plugin Failed", str(exc), parent=self)

    def _save(self) -> None:
        try:
            clean_url = _validate_worker_url(self.var_url.get())
        except ValueError as exc:
            messagebox.showerror("Invalid Worker URL", str(exc), parent=self)
            return

        cookies_file = self.var_cookies_file.get().strip() or None
        if cookies_file:
            resolved = Path(cookies_file).expanduser().resolve()
            if not resolved.is_file():
                messagebox.showerror(
                    "Cookies File Missing",
                    f"File not found:\n{resolved}",
                    parent=self,
                )
                return
            cookies_file = str(resolved)

        browser_raw = self.var_cookies_browser.get().strip()
        cookies_browser = None if (not browser_raw or browser_raw == "None") else browser_raw
        if cookies_file:
            cookies_browser = None

        lib_dir_raw = self.var_lib_dir.get().strip()
        lib_dir = str(Path(lib_dir_raw).expanduser()) if lib_dir_raw else None

        watch_dir_raw = self.var_watch_dir.get().strip()
        watch_dir = str(Path(watch_dir_raw).expanduser()) if watch_dir_raw else None

        ext_cmd = self.var_ext_cmd.get().strip()
        if ext_cmd:
            ok_cmd, msg_cmd = validate_cli_command(ext_cmd)
            if not ok_cmd and "Invalid command syntax" in msg_cmd:
                messagebox.showerror("Invalid External CLI Command", msg_cmd, parent=self)
                return

        try:
            ext_timeout = int(self.var_ext_timeout.get())
        except (ValueError, tk.TclError):
            ext_timeout = DEFAULT_PROVIDER_TIMEOUT_SEC

        raw_repo = self.var_github_repo.get().strip()
        github_repo = ""
        if raw_repo:
            github_repo = _normalize_github_repo(raw_repo)
            if not github_repo:
                messagebox.showerror(
                    "Invalid GitHub Repository",
                    "Enter a valid GitHub repository in 'owner/repo' format (or leave blank).",
                    parent=self,
                )
                return

        try:
            depth = int(self.var_prefetch.get())
        except (ValueError, tk.TclError):
            depth = DEFAULT_PREFETCH_DEPTH

        updated = NodeConfig(
            worker_url=clean_url,
            key_id=self._cfg.key_id,
            hostname=self.var_label.get().strip() or self._cfg.hostname,
            cookies_browser=cookies_browser,
            cookies_file=cookies_file,
            local_library_dir=lib_dir,
            lossless_watch_dir=watch_dir,
            mirror_local_library=bool(self.var_mirror.get()),
            local_library_layout=self.var_layout.get().strip().lower(),
            enable_musicbrainz_enrichment=bool(self.var_mb.get()),
            prefetch_depth=depth,
            auto_upgrade_local_lossless=bool(self.var_auto_upgrade.get()),
            sync_local_playlists=bool(self.var_sync_pl.get()),
            write_m3u8=bool(self.var_m3u8.get()),
            external_cli_command=ext_cmd,
            external_cli_timeout_sec=ext_timeout,
            github_repo=github_repo,
            auto_check_updates=bool(self.var_auto_update.get()),
        )
        updated.save()
        self._on_saved(updated)
        self.destroy()


class PublicKeyDialog(tk.Toplevel):
    """Display the node's Ed25519 public key registration string and support one-click key rotation."""

    def __init__(
        self,
        parent: tk.Tk,
        cfg: NodeConfig,
        fonts: dict[str, tuple],
        *,
        on_rotated: Callable[[NodeConfig], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Node Public Key")
        self.configure(background=COLORS["bg"])
        self.transient(parent)
        self.grab_set()
        self.resizable(True, True)

        self._cfg = cfg
        self._on_rotated = on_rotated

        outer = ttk.Frame(self, style="App.TFrame", padding=18)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="Ed25519 Public Key Registration",
            font=fonts["heading"],
            background=COLORS["bg"],
            foreground=COLORS["ink"],
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text=(
                "Open Telegram DM -> /server -> Manage Public Keys -> Register Public Key, "
                "and paste the line below:"
            ),
            style="Muted.TLabel",
            wraplength=540,
        ).pack(anchor="w", pady=(4, 12))

        self.var_key_id = tk.StringVar(value=f"Active Key ID: {cfg.key_id}")
        ttk.Label(outer, textvariable=self.var_key_id, style="MonoVal.TLabel").pack(
            anchor="w", pady=(0, 6)
        )

        self._reg_str = self._read_registration_string(cfg)
        card = ttk.Frame(outer, style="Card.TFrame", padding=12)
        card.pack(fill="x")
        card.columnconfigure(0, weight=1)

        self.var_reg = tk.StringVar(value=self._reg_str)
        ttk.Entry(card, textvariable=self.var_reg, state="readonly", font=fonts["mono"]).grid(
            row=0, column=0, sticky="ew", padx=(0, 8)
        )
        self.btn_copy = ttk.Button(
            card, text="Copy Key", style="Primary.TButton", command=self._copy
        )
        self.btn_copy.grid(row=0, column=1)

        self.var_status = tk.StringVar(value="")
        self.lbl_status = ttk.Label(
            outer, textvariable=self.var_status, style="Muted.TLabel", wraplength=540
        )
        self.lbl_status.pack(anchor="w", pady=(8, 0))

        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill="x", pady=(14, 0))
        self.btn_rotate = ttk.Button(
            actions,
            text="Generate New Key",
            style="Secondary.TButton",
            command=self._rotate_key,
        )
        self.btn_rotate.pack(side="left")
        ttk.Button(
            actions, text="Close", style="Secondary.TButton", command=self.destroy
        ).pack(side="right")

        _center_dialog(self, parent, 600, 260)

    def _read_registration_string(self, cfg: NodeConfig) -> str:
        try:
            pub_b64 = Ed25519KeyStore(cfg.key_id).public_key_b64()
            return f"{cfg.key_id} {pub_b64} {cfg.hostname}"
        except Exception as exc:
            return f"Error reading key from OS Keyring: {exc}"

    def _copy(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self._reg_str)
        self.btn_copy.configure(text="Copied")
        self.after(
            1500, lambda: self.winfo_exists() and self.btn_copy.configure(text="Copy Key")
        )

    def _rotate_key(self) -> None:
        confirmed = messagebox.askyesno(
            "Generate New Ed25519 Key",
            (
                "Generate a brand-new Ed25519 keypair in your OS Keyring and update ~/.melora/config.json?\n\n"
                "You will need to paste the new public key into Telegram -> /server -> Manage Public Keys."
            ),
            parent=self,
        )
        if not confirmed:
            return
        try:
            key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
            updated = replace(self._cfg, key_id=key_id)
            updated.save()
        except Exception as exc:
            messagebox.showerror("Key Generation Failed", str(exc), parent=self)
            return

        self._cfg = updated
        self._reg_str = f"{key_id} {pub_b64} {updated.hostname}"
        self.var_key_id.set(f"Active Key ID: {key_id}")
        self.var_reg.set(self._reg_str)
        self.var_status.set(
            "New key generated and saved. Copy and register it in Telegram /server before connecting."
        )
        self.lbl_status.configure(foreground=COLORS["ok"])
        if self._on_rotated is not None:
            self._on_rotated(updated)


class UpdateDialog(tk.Toplevel):
    """Prompt before downloading, verifying SHA-256, and installing a newer GitHub Release."""

    def __init__(
        self,
        parent: tk.Tk,
        info: UpdateInfo,
        controller: NodeController,
        fonts: dict[str, tuple],
        *,
        on_relaunch: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self.title(f"Update Available · v{info.latest_version}")
        self.configure(background=COLORS["bg"])
        self.transient(parent)
        self.grab_set()
        self.resizable(True, True)

        self._info = info
        self._controller = controller
        self._on_relaunch = on_relaunch
        self._installing = False

        outer = ttk.Frame(self, style="App.TFrame", padding=18)
        outer.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text=f"Melora Node v{info.latest_version} Available",
            font=fonts["heading"],
            background=COLORS["bg"],
            foreground=COLORS["ink"],
        ).pack(anchor="w")

        asset_desc = (
            f"{info.asset_name} ({info.asset_size / (1024 * 1024):.1f} MB)"
            if info.asset_name and info.asset_size > 0
            else (info.asset_name or "Source release only")
        )
        ttk.Label(
            outer,
            text=f"Current: v{info.current_version}  ·  Latest: v{info.latest_version}  ·  Asset: {asset_desc}",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 10))

        notes_card = ttk.Frame(outer, style="Card.TFrame", padding=10)
        notes_card.pack(fill="both", expand=True)
        notes_card.columnconfigure(0, weight=1)
        notes_card.rowconfigure(0, weight=1)

        notes_text = tk.Text(
            notes_card,
            height=9,
            wrap="word",
            font=fonts["mono"],
            background=COLORS["surface"],
            foreground=COLORS["ink"],
            borderwidth=0,
            highlightthickness=0,
        )
        notes_text.insert(
            "1.0",
            info.release_notes or f"Release {info.tag_name} published at {info.html_url}",
        )
        notes_text.configure(state="disabled")
        notes_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(notes_card, orient="vertical", command=notes_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        notes_text.configure(yscrollcommand=scroll.set)

        self.var_status = tk.StringVar(
            value=(
                "Downloads are strictly verified against SHA256SUMS.txt before installation."
                if is_frozen_binary()
                else "Running from Python source install. Run `git pull && pip install -e ./node` to upgrade."
            )
        )
        self.lbl_status = ttk.Label(
            outer,
            textvariable=self.var_status,
            style="Muted.TLabel",
            wraplength=540,
        )
        self.lbl_status.pack(anchor="w", pady=(10, 4))

        self.pb = ttk.Progressbar(
            outer,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            style="Melora.Horizontal.TProgressbar",
        )
        self.pb.pack(fill="x", pady=(0, 12))

        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill="x")

        if is_frozen_binary() and info.asset_url and info.checksums_url:
            self.btn_install = ttk.Button(
                actions,
                text=f"Install v{info.latest_version}",
                style="Primary.TButton",
                command=self._start_install,
            )
            self.btn_install.pack(side="left")
        else:
            self.btn_install = ttk.Button(
                actions,
                text="Copy Release URL",
                style="Primary.TButton",
                command=self._copy_url,
            )
            self.btn_install.pack(side="left")

        self.btn_later = ttk.Button(
            actions,
            text="Later",
            style="Secondary.TButton",
            command=self.destroy,
        )
        self.btn_later.pack(side="right")

        _center_dialog(self, parent, 590, 390)

    def _copy_url(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self._info.html_url)
        self.btn_install.configure(text="URL Copied")
        self.after(
            1500,
            lambda: self.winfo_exists() and self.btn_install.configure(text="Copy Release URL"),
        )

    def _start_install(self) -> None:
        if self._installing:
            return
        self._installing = True
        self.btn_install.configure(state="disabled", text="Installing...")
        self.btn_later.configure(state="disabled")
        self.var_status.set("Downloading verified release archive...")

        def _on_prog(done: int, total: int) -> None:
            def _apply() -> None:
                if not self.winfo_exists():
                    return
                if total > 0:
                    pct = min(100.0, (done / total) * 100.0)
                    self.pb["value"] = pct
                    self.var_status.set(
                        f"Downloading {done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB ({pct:.0f}%)..."
                    )

            self.after(0, _apply)

        def _on_done(result: ApplyResult | None, err: str | None) -> None:
            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self._installing = False
                if err or result is None:
                    self.btn_install.configure(state="normal", text=f"Retry v{self._info.latest_version}")
                    self.btn_later.configure(state="normal")
                    self.var_status.set(f"Update failed: {err or 'Unknown error'}")
                    self.lbl_status.configure(foreground=COLORS["error"])
                    return
                self.pb["value"] = 100.0
                self.var_status.set(result.message)
                self.lbl_status.configure(foreground=COLORS["ok"])
                if result.relaunch_scheduled:
                    self.after(800, self._on_relaunch)
                else:
                    self.btn_later.configure(state="normal", text="Close")

            self.after(0, _apply)

        self._controller.install_update_async(self._info, _on_prog, _on_done)
