"""Main Tkinter + ttk desktop application window for Melora Node."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .. import __version__
from ..config import NodeConfig
from ..engine.models import LiveSnapshot, RunEvent, _fmt_bytes_short
from ..updater import UpdateInfo
from .bridge import NodeController, UiMessage
from .dialogs import PublicKeyDialog, SettingsDialog, SetupDialog, UpdateDialog
from .theme import COLORS, apply_theme

MAX_LOG_ENTRIES = 1200


class MeloraDesktopApp(tk.Tk):
    """Minimal, accessible desktop control surface for the Melora Local Media Node."""

    def __init__(self, *, watch_mode: bool = False) -> None:
        super().__init__()
        self.title(f"Melora Node v{__version__}")
        self.geometry("980x680")
        self.minsize(840, 560)

        self.fonts = apply_theme(self)
        self.controller = NodeController()
        self.cfg: NodeConfig | None = None
        self._closing = False
        self._log_buffer: list[RunEvent] = []
        self._current_status = "offline"
        self._checking_updates = False

        self.var_watch = tk.BooleanVar(value=watch_mode)
        self.var_warn_only = tk.BooleanVar(value=False)

        # Header & workspace reactive variables
        self.var_status = tk.StringVar(value="Offline")
        self.var_worker = tk.StringVar(value="Not paired")
        self.var_fe_group = tk.StringVar(value="Unlinked (0 / 20 · 64s)")
        self.var_be_group = tk.StringVar(value="Unlinked (0 / 19 rpm)")
        self.var_hb = tk.StringVar(value="-")
        self.var_vault = tk.StringVar(value="Locked")

        # Handshake panel vars
        self.var_hs_session = tk.StringVar(value="-")
        self.var_hs_worker = tk.StringVar(value="-")
        self.var_hs_timer = tk.StringVar(value="0s / 300s")

        # Active job vars
        self.var_job = tk.StringVar(value="Idle")
        self.var_playlist = tk.StringVar(value="-")
        self.var_stage = tk.StringVar(value="Ready to connect")
        self.var_track = tk.StringVar(value="-")
        self.var_track_detail = tk.StringVar(value="ISRC: -  ·  Size: -")
        self.var_transfer_text = tk.StringVar(value="Transfer: Idle")
        self.var_progress_text = tk.StringVar(value="0 / 0 tracks  ·  ETA -")

        # Counters
        self.var_cached = tk.StringVar(value="0")
        self.var_uploaded = tk.StringVar(value="0")
        self.var_removed = tk.StringVar(value="0")
        self.var_failed = tk.StringVar(value="0")

        self._build_ui()
        self._bind_shortcuts()
        self._load_initial_config()

        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.after(60, self._poll_controller)
        self.after(900, self._startup_update_check)

    # ── Layout Construction ────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # 1. Top Header Bar
        header = ttk.Frame(self, style="Header.TFrame", padding=(16, 12))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(2, weight=1)

        brand_box = ttk.Frame(header, style="Surface.TFrame")
        brand_box.grid(row=0, column=0, sticky="w")
        ttk.Label(brand_box, text="Melora Node", style="AppTitle.TLabel").pack(side="left")
        ttk.Label(brand_box, text=f"v{__version__}", style="Version.TLabel").pack(
            side="left", padx=(8, 12)
        )
        self.lbl_status = ttk.Label(
            brand_box, textvariable=self.var_status, style="StatusOffline.TLabel"
        )
        self.lbl_status.pack(side="left")

        ttk.Label(
            header,
            textvariable=self.var_worker,
            style="SurfaceMuted.TLabel",
        ).grid(row=0, column=1, sticky="w", padx=(14, 10))

        controls = ttk.Frame(header, style="Surface.TFrame")
        controls.grid(row=0, column=3, sticky="e")

        self.chk_watch = ttk.Checkbutton(
            controls,
            text="Watch Mode",
            variable=self.var_watch,
            style="Header.TCheckbutton",
            command=self._on_watch_toggled,
        )
        self.chk_watch.pack(side="left", padx=(0, 12))

        self.btn_connect = ttk.Button(
            controls,
            text="Connect",
            style="Primary.TButton",
            command=self._on_connect_clicked,
        )
        self.btn_connect.pack(side="left", padx=(0, 8))

        self.btn_settings = ttk.Button(
            controls,
            text="Settings",
            style="Secondary.TButton",
            command=self._open_settings,
        )
        self.btn_settings.pack(side="left", padx=(0, 6))

        self.btn_pubkey = ttk.Button(
            controls,
            text="Public Key",
            style="Secondary.TButton",
            command=self._open_pubkey,
        )
        self.btn_pubkey.pack(side="left", padx=(0, 6))

        self.btn_updates = ttk.Button(
            controls,
            text="Updates",
            style="Secondary.TButton",
            command=lambda: self._check_updates(silent=False),
        )
        self.btn_updates.pack(side="left")

        # Subtle bottom hairline under header
        tk.Frame(self, height=1, background=COLORS["border"]).grid(row=0, column=0, sticky="sew")

        # 2. Main Body Container
        self.body = ttk.Frame(self, style="App.TFrame", padding=16)
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(3, weight=1)

        # Contextual Banner Area (Setup Prompt or Handshake Card)
        self.banner_slot = ttk.Frame(self.body, style="App.TFrame")
        self.banner_slot.grid(row=0, column=0, sticky="ew")
        self.banner_slot.columnconfigure(0, weight=1)

        self.setup_card = self._build_setup_card(self.banner_slot)
        self.handshake_card = self._build_handshake_card(self.banner_slot)

        # Telemetry Strip
        strip = ttk.Frame(self.body, style="Card.TFrame", padding=(14, 9))
        strip.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for col in range(4):
            strip.columnconfigure(col, weight=1)

        self._make_strip_cell(strip, 0, "FRONTEND GROUP", self.var_fe_group)
        self._make_strip_cell(strip, 1, "BACKEND VAULT", self.var_be_group)
        self._make_strip_cell(strip, 2, "HEARTBEAT", self.var_hb)
        self._make_strip_cell(strip, 3, "RAM VAULT", self.var_vault)

        # Middle Split: Active Job Card (left) + Counters & Completed Jobs (right)
        mid = ttk.Frame(self.body, style="App.TFrame")
        mid.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        mid.columnconfigure(0, weight=3)
        mid.columnconfigure(1, weight=2)

        self._build_active_job_card(mid).grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        self._build_summary_card(mid).grid(row=0, column=1, sticky="nsew")

        # Bottom Event Log Card (expands vertically)
        self._build_log_card(self.body).grid(row=3, column=0, sticky="nsew")

    def _build_setup_card(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=16)
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="Welcome to Melora Node", style="CardHeading.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(
            card,
            text=(
                "This desktop node is not paired with a Cloudflare Worker yet. "
                "Run quick pairing to generate an OS-Keyring Ed25519 keypair and connect securely."
            ),
            style="SurfaceMuted.TLabel",
            wraplength=680,
        ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Button(
            card,
            text="Pair Worker & Generate Key",
            style="Primary.TButton",
            command=self._open_setup,
        ).grid(row=0, column=1, rowspan=2, sticky="e", padx=(16, 0))
        return card

    def _build_handshake_card(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=16)
        card.columnconfigure(0, weight=1)
        ttk.Label(
            card,
            text="Awaiting Telegram 1-Tap Session Approval",
            style="CardHeading.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            card,
            text="Open your Telegram DM with Melora and tap [ Approve ] to unlock the ephemeral RAM vault.",
            style="SurfaceMuted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(3, 8))

        meta = ttk.Frame(card, style="Surface.TFrame")
        meta.grid(row=2, column=0, sticky="w")
        ttk.Label(meta, text="Session:", style="FieldKey.TLabel").pack(side="left")
        ttk.Label(meta, textvariable=self.var_hs_session, style="MonoVal.TLabel").pack(
            side="left", padx=(4, 14)
        )
        ttk.Label(meta, text="Worker:", style="FieldKey.TLabel").pack(side="left")
        ttk.Label(meta, textvariable=self.var_hs_worker, style="MonoVal.TLabel").pack(
            side="left", padx=(4, 14)
        )
        ttk.Label(meta, text="Elapsed:", style="FieldKey.TLabel").pack(side="left")
        ttk.Label(meta, textvariable=self.var_hs_timer, style="MonoVal.TLabel").pack(
            side="left", padx=(4, 0)
        )

        ttk.Button(
            card,
            text="Cancel Handshake",
            style="Secondary.TButton",
            command=self.controller.stop,
        ).grid(row=0, column=1, rowspan=3, sticky="e", padx=(16, 0))
        return card

    def _make_strip_cell(
        self, parent: ttk.Frame, col: int, title: str, var: tk.StringVar
    ) -> None:
        box = ttk.Frame(parent, style="Surface.TFrame")
        box.grid(row=0, column=col, sticky="w", padx=(0, 12))
        ttk.Label(box, text=title, style="FieldKey.TLabel").pack(anchor="w")
        ttk.Label(box, textvariable=var, style="FieldValBold.TLabel").pack(anchor="w", pady=(1, 0))

    def _build_active_job_card(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=14)
        card.columnconfigure(1, weight=1)

        head = ttk.Frame(card, style="Surface.TFrame")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(head, text="Active Job", style="CardHeading.TLabel").pack(side="left")
        ttk.Label(head, textvariable=self.var_job, style="MonoVal.TLabel").pack(side="right")

        fields = [
            ("Playlist", self.var_playlist),
            ("Stage", self.var_stage),
            ("Track", self.var_track),
            ("Metadata", self.var_track_detail),
        ]
        for idx, (label, var) in enumerate(fields, start=1):
            ttk.Label(card, text=label, style="FieldKey.TLabel").grid(
                row=idx, column=0, sticky="w", pady=2, padx=(0, 12)
            )
            ttk.Label(card, textvariable=var, style="FieldVal.TLabel").grid(
                row=idx, column=1, sticky="ew", pady=2
            )

        # File transfer progress bar
        ttk.Label(card, textvariable=self.var_transfer_text, style="FieldKey.TLabel").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(10, 2)
        )
        self.pb_transfer = ttk.Progressbar(
            card,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            style="Transfer.Horizontal.TProgressbar",
        )
        self.pb_transfer.grid(row=6, column=0, columnspan=2, sticky="ew")

        # Playlist progress bar
        ttk.Label(card, textvariable=self.var_progress_text, style="FieldKey.TLabel").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(10, 2)
        )
        self.pb_playlist = ttk.Progressbar(
            card,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            style="Melora.Horizontal.TProgressbar",
        )
        self.pb_playlist.grid(row=8, column=0, columnspan=2, sticky="ew")

        # Job controls
        btns = ttk.Frame(card, style="Surface.TFrame")
        btns.grid(row=9, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.btn_pause = ttk.Button(
            btns,
            text="Pause Queue",
            style="Secondary.TButton",
            command=self.controller.toggle_pause,
            state="disabled",
        )
        self.btn_pause.pack(side="left", padx=(0, 8))
        self.btn_abort = ttk.Button(
            btns,
            text="Abort Active Job",
            style="Secondary.TButton",
            command=self._on_abort_job,
            state="disabled",
        )
        self.btn_abort.pack(side="left")

        return card

    def _build_summary_card(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=14)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(2, weight=1)

        ttk.Label(card, text="Session Counters", style="CardHeading.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 8)
        )

        grid = ttk.Frame(card, style="Surface.TFrame")
        grid.grid(row=1, column=0, sticky="ew")
        for c in range(2):
            grid.columnconfigure(c, weight=1)

        metrics = [
            (0, 0, "Cached", self.var_cached, COLORS["ink"]),
            (0, 1, "Uploaded", self.var_uploaded, COLORS["ok"]),
            (1, 0, "Removed", self.var_removed, COLORS["warn"]),
            (1, 1, "Failed", self.var_failed, COLORS["error"]),
        ]
        for r, c, label, var, color in metrics:
            tile = ttk.Frame(grid, style="Subtle.TFrame", padding=(10, 8))
            tile.grid(
                row=r,
                column=c,
                sticky="ew",
                padx=(0, 6 if c == 0 else 0),
                pady=(0, 6 if r == 0 else 0),
            )
            num_lbl = ttk.Label(tile, textvariable=var, style="MetricNum.TLabel")
            num_lbl.configure(foreground=color)
            num_lbl.pack(anchor="w")
            ttk.Label(tile, text=label, style="MetricLabel.TLabel").pack(anchor="w")

        # Completed jobs list
        hist_box = ttk.Frame(card, style="Surface.TFrame")
        hist_box.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        hist_box.columnconfigure(0, weight=1)
        hist_box.rowconfigure(1, weight=1)
        ttk.Label(hist_box, text="Completed Jobs", style="FieldKey.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 4)
        )
        self.completed_list = tk.Listbox(
            hist_box,
            height=4,
            font=self.fonts["mono"],
            background=COLORS["surface_alt"],
            foreground=COLORS["ink"],
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            selectbackground=COLORS["accent_soft"],
            selectforeground=COLORS["ink"],
        )
        self.completed_list.grid(row=1, column=0, sticky="nsew")
        return card

    def _build_log_card(self, parent: ttk.Frame) -> ttk.Frame:
        card = ttk.Frame(parent, style="Card.TFrame", padding=12)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(1, weight=1)

        toolbar = ttk.Frame(card, style="Surface.TFrame")
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="Live Event Log", style="CardHeading.TLabel").pack(side="left")

        right = ttk.Frame(toolbar, style="Surface.TFrame")
        right.pack(side="right")
        ttk.Checkbutton(
            right,
            text="Warnings & Errors Only",
            variable=self.var_warn_only,
            style="Header.TCheckbutton",
            command=self._rerender_log,
        ).pack(side="left", padx=(0, 10))
        ttk.Button(
            right, text="Export Log", style="Secondary.TButton", command=self._export_log
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            right, text="Clear", style="Secondary.TButton", command=self._clear_log
        ).pack(side="left")

        self.log_text = tk.Text(
            card,
            wrap="word",
            state="disabled",
            font=self.fonts["mono"],
            background=COLORS["log_bg"],
            foreground=COLORS["log_info"],
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            padx=8,
            pady=6,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(card, orient="vertical", command=self.log_text.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

        # Configure semantic text tags
        self.log_text.tag_configure("TIME", foreground=COLORS["ink_muted"])
        self.log_text.tag_configure("INFO", foreground=COLORS["log_info"])
        self.log_text.tag_configure("MATCH", foreground=COLORS["log_match"])
        self.log_text.tag_configure("MEDIA", foreground=COLORS["log_match"])
        self.log_text.tag_configure("BACKEND", foreground=COLORS["log_backend"])
        self.log_text.tag_configure("BUNDLE", foreground=COLORS["log_backend"])
        self.log_text.tag_configure("PUBLISH", foreground=COLORS["log_publish"])
        self.log_text.tag_configure("WARN", foreground=COLORS["log_warn"])
        self.log_text.tag_configure("ERROR", foreground=COLORS["log_error"])

        return card

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-p>", lambda _e: self.controller.toggle_pause())
        self.bind("<Control-w>", lambda _e: self._toggle_watch_shortcut())
        self.bind("<Control-l>", lambda _e: self._toggle_warn_filter_shortcut())
        self.bind("<Control-comma>", lambda _e: self._open_settings())

    # ── Configuration & Banner State ───────────────────────────────────────

    def _load_initial_config(self) -> None:
        try:
            self.cfg = NodeConfig.load()
            self._apply_cfg_ui(self.cfg)
            self._show_banner(None)
        except FileNotFoundError:
            self.cfg = None
            self.var_worker.set("Not paired")
            self.btn_connect.configure(state="disabled")
            self.btn_settings.configure(state="disabled")
            self.btn_pubkey.configure(state="disabled")
            self._show_banner("setup")
        except Exception as exc:
            self.cfg = None
            self._append_event(RunEvent("ERROR", f"Failed to load ~/.melora/config.json: {exc}"))
            self._show_banner("setup")

    def _apply_cfg_ui(self, cfg: NodeConfig) -> None:
        self.cfg = cfg
        self.var_worker.set(f"{cfg.hostname} · {cfg.worker_url}")
        self.btn_connect.configure(state="normal")
        self.btn_settings.configure(state="normal")
        self.btn_pubkey.configure(state="normal")

    def _show_banner(self, which: str | None) -> None:
        self.setup_card.grid_forget()
        self.handshake_card.grid_forget()
        if which == "setup":
            self.setup_card.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        elif which == "handshake":
            self.handshake_card.grid(row=0, column=0, sticky="ew", pady=(0, 12))

    # ── User Actions ───────────────────────────────────────────────────────

    def _on_connect_clicked(self) -> None:
        if self.controller.is_running:
            self.controller.stop()
            return
        if self.cfg is None:
            self._open_setup()
            return
        self.completed_list.delete(0, tk.END)
        self.var_stage.set("Requesting session...")
        self.controller.start(self.cfg, watch_mode=bool(self.var_watch.get()))

    def _on_watch_toggled(self) -> None:
        if self.controller.is_running:
            self.controller.toggle_watch()

    def _toggle_watch_shortcut(self) -> None:
        self.var_watch.set(not self.var_watch.get())
        self._on_watch_toggled()

    def _toggle_warn_filter_shortcut(self) -> None:
        self.var_warn_only.set(not self.var_warn_only.get())
        self._rerender_log()

    def _on_abort_job(self) -> None:
        if messagebox.askyesno(
            "Abort Active Job",
            "Abort the currently leased job cleanly? Uploaded tracks are preserved in #backend.",
            parent=self,
        ):
            self.controller.request_abort_job()

    def _open_setup(self) -> None:
        SetupDialog(
            self,
            self.controller,
            self.fonts,
            on_saved=self._on_config_saved,
        )

    def _open_settings(self) -> None:
        if self.cfg is None:
            self._open_setup()
            return
        SettingsDialog(
            self,
            self.cfg,
            self.controller,
            self.fonts,
            on_saved=self._on_config_saved,
        )

    def _open_pubkey(self) -> None:
        if self.cfg is None:
            self._open_setup()
            return
        PublicKeyDialog(self, self.cfg, self.fonts, on_rotated=self._on_config_saved)

    def _on_config_saved(self, cfg: NodeConfig) -> None:
        self._apply_cfg_ui(cfg)
        self._show_banner(None)
        self._append_event(RunEvent("INFO", f"Saved node configuration for {cfg.worker_url}"))

    def _startup_update_check(self) -> None:
        if self._closing or self.cfg is None:
            return
        if self.cfg.auto_check_updates and self.cfg.github_repo:
            self._check_updates(silent=True)

    def _check_updates(self, *, silent: bool) -> None:
        if self._checking_updates:
            return
        repo = self.cfg.github_repo if self.cfg else ""
        if not repo:
            if not silent:
                messagebox.showinfo(
                    "Updates Not Configured",
                    "Set your GitHub repository ('owner/repo') in Settings -> Updates Repo to enable release checks.",
                    parent=self,
                )
            return

        self._checking_updates = True
        self.btn_updates.configure(state="disabled")
        if not silent:
            self._append_event(RunEvent("INFO", f"Checking GitHub Releases ({repo})..."))

        def _done(info: UpdateInfo | None, err: str | None) -> None:
            def _apply() -> None:
                self._checking_updates = False
                if not self.winfo_exists():
                    return
                self.btn_updates.configure(state="normal")
                if err or info is None:
                    if not silent:
                        self._append_event(RunEvent("WARN", f"Update check failed: {err}"))
                        messagebox.showwarning(
                            "Update Check Failed",
                            str(err or "Could not query GitHub Releases."),
                            parent=self,
                        )
                    return

                if info.is_update_available:
                    self._append_event(
                        RunEvent(
                            "INFO",
                            f"Update available: v{info.latest_version} (current v{info.current_version})",
                        )
                    )
                    UpdateDialog(
                        self,
                        info,
                        self.controller,
                        self.fonts,
                        on_relaunch=self._relaunch_after_update,
                    )
                elif not silent:
                    self._append_event(
                        RunEvent("INFO", f"Melora Node v{info.current_version} is up to date.")
                    )
                    messagebox.showinfo(
                        "Up to Date",
                        f"Melora Node v{info.current_version} is already the latest release ({info.tag_name}).",
                        parent=self,
                    )

            self.after(0, _apply)

        self.controller.check_updates_async(repo, _done)

    def _relaunch_after_update(self) -> None:
        self._closing = True
        if self.controller.is_running:
            self.controller.stop()
            self.controller.wait_until_stopped(timeout=4.0)
        self.destroy()

    # ── Controller Polling Loop ────────────────────────────────────────────

    def _poll_controller(self) -> None:
        for msg in self.controller.drain_messages():
            self._handle_message(msg)
        if not self._closing:
            self.after(60, self._poll_controller)

    def _handle_message(self, msg: UiMessage) -> None:
        if msg.kind == "state":
            self._apply_state(msg.payload)
        elif msg.kind == "handshake":
            p = msg.payload
            self.var_hs_session.set(str(p.get("session_id", "-")))
            self.var_hs_worker.set(str(p.get("worker_url", "-")))
            self.var_hs_timer.set(f"{p.get('elapsed', 0)}s / {p.get('timeout', 300)}s")
            self._show_banner("handshake")
        elif msg.kind == "snapshot":
            self._apply_snapshot(msg.payload)
        elif msg.kind == "event":
            self._append_event(msg.payload)
        elif msg.kind == "error":
            self._append_event(RunEvent("ERROR", str(msg.payload)))
            self._apply_state({"status": "error", "label": "Error"})
        elif msg.kind == "summary":
            p = msg.payload
            elapsed = int(p.get("elapsed_sec", 0))
            freed = _fmt_bytes_short(int(p.get("freed_bytes", 0)))
            m, s = divmod(elapsed, 60)
            self._append_event(
                RunEvent(
                    "INFO",
                    f"Session closed ({m}m {s:02d}s) · staging purged ({freed}) · RAM secrets zeroed",
                )
            )

    def _apply_state(self, payload: dict[str, str]) -> None:
        status = payload.get("status", "offline")
        label = payload.get("label", "Offline")
        self._current_status = status
        self.var_status.set(label)

        style_map = {
            "offline": "StatusOffline.TLabel",
            "connecting": "StatusWarn.TLabel",
            "awaiting_approval": "StatusWarn.TLabel",
            "connected": "StatusOk.TLabel",
            "paused": "StatusWarn.TLabel",
            "disconnecting": "StatusWarn.TLabel",
            "error": "StatusError.TLabel",
        }
        self.lbl_status.configure(style=style_map.get(status, "StatusOffline.TLabel"))

        if status == "connected":
            self._show_banner(None)
            self.var_vault.set("Unlocked (RAM only)")
            self.btn_connect.configure(text="Safe Disconnect", style="Danger.TButton", state="normal")
            self.btn_pause.configure(state="normal", text="Pause Queue")
            self.btn_abort.configure(state="normal")
        elif status == "paused":
            self._show_banner(None)
            self.var_vault.set("Unlocked (RAM only)")
            self.btn_connect.configure(text="Safe Disconnect", style="Danger.TButton", state="normal")
            self.btn_pause.configure(state="normal", text="Resume Queue")
            self.btn_abort.configure(state="normal")
        elif status in ("connecting", "awaiting_approval"):
            self.var_vault.set("Awaiting Approval")
            self.btn_connect.configure(text="Cancel", style="Secondary.TButton", state="normal")
            self.btn_pause.configure(state="disabled")
            self.btn_abort.configure(state="disabled")
        elif status == "disconnecting":
            self.btn_connect.configure(text="Disconnecting...", state="disabled")
            self.btn_pause.configure(state="disabled")
            self.btn_abort.configure(state="disabled")
        else:
            if self.cfg is None:
                self._show_banner("setup")
            else:
                self._show_banner(None)
            self.var_vault.set("Locked")
            self.btn_connect.configure(
                text="Connect",
                style="Primary.TButton",
                state="normal" if self.cfg is not None else "disabled",
            )
            self.btn_pause.configure(state="disabled", text="Pause Queue")
            self.btn_abort.configure(state="disabled")

    def _apply_snapshot(self, snap: LiveSnapshot) -> None:
        self.var_fe_group.set(f"{snap.frontend_title} ({snap.frontend_rpm} / 20 · 64s)")
        self.var_be_group.set(f"{snap.backend_title} ({snap.backend_rpm} / 19 rpm)")
        self.var_hb.set(f"{snap.last_hb_age}s ago")

        if snap.watch_mode != bool(self.var_watch.get()):
            self.var_watch.set(snap.watch_mode)

        if snap.job_id is not None:
            self.var_job.set(f"#{snap.job_id} · {snap.job_type}")
            self.btn_abort.configure(state="normal")
        else:
            self.var_job.set("Idle")
            self.btn_abort.configure(state="disabled")

        if snap.playlist_total > 0:
            queued_note = (
                f" · {snap.queued_playlists} queued" if snap.queued_playlists > 0 else ""
            )
            self.var_playlist.set(
                f"{snap.playlist_name} ({snap.playlist_idx}/{snap.playlist_total}{queued_note})"
            )
        else:
            self.var_playlist.set(snap.playlist_name or "-")

        stage_text = snap.stage or "Idle"
        if snap.paused and snap.pause_reason and snap.pause_reason not in stage_text:
            stage_text = f"Paused · {snap.pause_reason}"
        self.var_stage.set(stage_text)
        self.var_track.set(snap.track_label or "-")
        meta_bits = [f"ISRC: {snap.track_isrc or '-'}", f"Size: {snap.track_size_label or '-'}"]
        if snap.track_meta:
            meta_bits.append(snap.track_meta)
        self.var_track_detail.set("  ·  ".join(meta_bits))

        # File transfer progress
        if snap.file_total_bytes > 0:
            pct = min(100.0, (snap.file_done_bytes / snap.file_total_bytes) * 100.0)
            self.pb_transfer["value"] = pct
            self.var_transfer_text.set(
                f"Transfer [{snap.file_phase}]: {pct:.0f}% · "
                f"{_fmt_bytes_short(snap.file_done_bytes)} / {_fmt_bytes_short(snap.file_total_bytes)} · "
                f"{snap.file_speed_label} · ETA {snap.file_eta_label}"
            )
        elif snap.file_phase and snap.file_phase != "-":
            self.pb_transfer["value"] = 100.0 if snap.file_phase == "CACHED" else 0.0
            self.var_transfer_text.set(f"Transfer [{snap.file_phase}]")
        else:
            self.pb_transfer["value"] = 0.0
            self.var_transfer_text.set("Transfer: Idle")

        # Playlist progress
        if snap.total > 0:
            pl_pct = min(100.0, (snap.done / snap.total) * 100.0)
            self.pb_playlist["value"] = pl_pct
            self.var_progress_text.set(
                f"Playlist Progress: {snap.done} / {snap.total} tracks ({pl_pct:.0f}%) · ETA {snap.eta_label}"
            )
        else:
            self.pb_playlist["value"] = 0.0
            self.var_progress_text.set("Playlist Progress: 0 / 0 tracks · ETA -")

        # Counters
        self.var_cached.set(str(snap.cached))
        self.var_uploaded.set(str(snap.uploaded))
        self.var_removed.set(str(snap.removed))
        self.var_failed.set(str(snap.failed))

        # Completed jobs list (only append newly completed items)
        existing_count = self.completed_list.size()
        if len(snap.completed_jobs) > existing_count:
            for line in snap.completed_jobs[existing_count:]:
                self.completed_list.insert(tk.END, line)
            self.completed_list.yview_moveto(1.0)

    # ── Event Log Helpers ──────────────────────────────────────────────────

    def _append_event(self, ev: RunEvent) -> None:
        self._log_buffer.append(ev)
        if len(self._log_buffer) > MAX_LOG_ENTRIES:
            del self._log_buffer[: len(self._log_buffer) - MAX_LOG_ENTRIES]
        if self.var_warn_only.get() and ev.kind not in ("WARN", "ERROR"):
            return
        self._insert_log_line(ev)

    def _insert_log_line(self, ev: RunEvent) -> None:
        tag = ev.kind if ev.kind in (
            "INFO", "MATCH", "MEDIA", "BACKEND", "BUNDLE", "PUBLISH", "WARN", "ERROR"
        ) else "INFO"
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, f"{ev.timestamp}  ", "TIME")
        self.log_text.insert(tk.END, f"{ev.kind:<7}  ", tag)
        self.log_text.insert(tk.END, f"{ev.message}\n", "INFO" if tag != "ERROR" else "ERROR")
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _rerender_log(self) -> None:
        warn_only = bool(self.var_warn_only.get())
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        for ev in self._log_buffer:
            if warn_only and ev.kind not in ("WARN", "ERROR"):
                continue
            tag = ev.kind if ev.kind in (
                "INFO", "MATCH", "MEDIA", "BACKEND", "BUNDLE", "PUBLISH", "WARN", "ERROR"
            ) else "INFO"
            self.log_text.insert(tk.END, f"{ev.timestamp}  ", "TIME")
            self.log_text.insert(tk.END, f"{ev.kind:<7}  ", tag)
            self.log_text.insert(tk.END, f"{ev.message}\n", "INFO" if tag != "ERROR" else "ERROR")
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _clear_log(self) -> None:
        self._log_buffer.clear()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")

    def _export_log(self) -> None:
        if not self._log_buffer:
            messagebox.showinfo("Export Log", "Event log is currently empty.", parent=self)
            return
        dest = filedialog.asksaveasfilename(
            parent=self,
            title="Export Event Log",
            defaultextension=".log",
            initialfile="melora-node-session.log",
            filetypes=[("Log files", "*.log"), ("Text files", "*.txt")],
        )
        if not dest:
            return
        lines = [f"{ev.timestamp}  {ev.kind:<7}  {ev.message}" for ev in self._log_buffer]
        Path(dest).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._append_event(RunEvent("INFO", f"Exported {len(lines)} log lines to {dest}"))

    # ── Safe Shutdown ──────────────────────────────────────────────────────

    def _on_close_window(self) -> None:
        if self.controller.is_running:
            if not messagebox.askyesno(
                "Safe Disconnect",
                "A Melora session is currently active. Disconnect safely, purge staging, and exit?",
                parent=self,
            ):
                return
            self._closing = True
            self.controller.stop()
            self.controller.wait_until_stopped(timeout=4.0)
        else:
            self._closing = True
        self.destroy()


def launch_gui(*, watch_mode: bool = False) -> None:
    """Launch the Melora Node Tkinter desktop application."""
    app = MeloraDesktopApp(watch_mode=watch_mode)
    app.mainloop()
