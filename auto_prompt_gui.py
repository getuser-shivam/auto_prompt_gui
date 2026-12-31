#!/usr/bin/env python3
"""
Auto-Prompt Workflow GUI
Chains prompts sequentially and sends them to AI coding editors
for hands-free, automated development.
"""

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
import threading
import os
import sys
import json
import logging
import time
import re
import webbrowser
from pathlib import Path
from typing import Dict, List, Optional
from datetime import datetime

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from workflow_engine import WorkflowEngine, Workflow, WorkflowStep
from editor_bridge import EditorBridge
from media_workflow import (
    GEMINI_HOME, YOUTUBE_HOME, MEDIA_EDITORS, default_output, media_url, infer_media_step,
)
from ai_chatbot import AIChatbot
from git_sync import GitSyncError, inspect_git_project, safe_remote_display, sync_git_project
try:
    from playwright_browser_manager import get_playwright_manager, normalize_ai_studio_url
    _studio_import_error = ""
except ImportError as exc:
    get_playwright_manager = None
    _studio_import_error = str(exc)

logger = logging.getLogger(__name__)
STUDIO_HOME = "https://aistudio.google.com/"
LEGACY_PORTFOLIO_URL = (
    "https://aistudio.google.com/u/1/apps/c3190ca2-5e09-4827-9b56-bf05b56b8a91"
    "?showPreview=true&showAssistant=true"
)

# ─────────────────────────────────────────────────────
# Color Palette
# ─────────────────────────────────────────────────────
COLORS = {
    "bg_dark": "#0d1117",
    "bg_mid": "#161b22",
    "bg_card": "#1c2128",
    "bg_input": "#21262d",
    "bg_hover": "#282e36",
    "border": "#30363d",
    "border_light": "#3d444d",
    "text": "#e6edf3",
    "text_dim": "#8b949e",
    "text_muted": "#6e7681",
    "accent": "#58a6ff",
    "accent_hover": "#79c0ff",
    "green": "#3fb950",
    "green_dim": "#1a7f37",
    "red": "#f85149",
    "red_dim": "#a4252a",
    "yellow": "#d29922",
    "purple": "#bc8cff",
    "orange": "#f0883e",
    "cyan": "#39d2c0",
}

STATUS_COLORS = {
    "pending": COLORS["text_muted"],
    "running": COLORS["accent"],
    "completed": COLORS["green"],
    "failed": COLORS["red"],
    "skipped": COLORS["text_dim"],
}

STATUS_ICONS = {
    "pending": "○",
    "running": "⏳",
    "completed": "✅",
    "failed": "❌",
    "skipped": "⏭️",
}


class StepOverlay(tk.Toplevel):
    """Floating, always-on-top status window for workflow execution."""

    def __init__(self, parent, stop_callback):
        super().__init__(parent)
        self.overrideredirect(True)        # Remove window decorations
        self.attributes("-topmost", True)  # Always on top
        self.attributes("-alpha", 0.9)     # Slight transparency
        
        self._x = 0
        self._y = 0
        
        # Initial position (center-ish top)
        screen_w = self.winfo_screenwidth()
        self.geometry(f"340x60+{int(screen_w/2 - 170)}+40")
        
        self.configure(bg=COLORS["bg_card"], bd=1, relief="solid", highlightthickness=1, highlightbackground=COLORS["border"])
        
        # Make draggable
        self.bind("<Button-1>", self._start_move)
        self.bind("<B1-Motion>", self._do_move)
        
        # Layout
        content = tk.Frame(self, bg=COLORS["bg_card"], padx=12, pady=8)
        content.pack(fill=tk.BOTH, expand=True)
        
        self._status_label = tk.Label(
            content, text="Initializing...",
            font=("Segoe UI", 10, "bold"), bg=COLORS["bg_card"], fg=COLORS["accent"]
        )
        self._status_label.pack(side=tk.LEFT, fill=tk.X, expand=True, anchor="w")
        
        # Small Stop Button
        self._stop_btn = tk.Button(
            content, text="⏹ STOP", font=("Segoe UI", 8, "bold"),
            bg=COLORS["red_dim"], fg="#ffffff",
            activebackground=COLORS["red"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=4,
            command=stop_callback
        )
        self._stop_btn.pack(side=tk.RIGHT, padx=(10, 0))
        
        # Grip icon for dragging
        tk.Label(content, text="⠿", font=("Segoe UI", 12), bg=COLORS["bg_card"], fg=COLORS["text_muted"]).pack(side=tk.RIGHT, padx=(8, 0))

    def update_status(self, text):
        self._status_label.config(text=text)
        self.lift()

    def _start_move(self, event):
        self._x = event.x
        self._y = event.y

    def _do_move(self, event):
        deltax = event.x - self._x
        deltay = event.y - self._y
        x = self.winfo_x() + deltax
        y = self.winfo_y() + deltay
        self.geometry(f"+{x}+{y}")


class AutoPromptGUI:
    """Modern dark-themed GUI for auto-prompt workflow execution"""

    WORKFLOW_SAVE_DIR = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "workflows"
    )

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("🤖 Auto-Prompt Workflow Runner [Quota & Timeout Fix]")
        self.root.geometry("1100x780")
        self.root.minsize(900, 600)
        self.root.configure(bg=COLORS["bg_dark"])

        # Core components
        self.bridge = EditorBridge(editor="antigravity")
        self.engine = WorkflowEngine()
        self.engines = {}
        self.bridges = {}
        self._workflow_target_settings = {}
        self._default_project_path = str(Path.cwd())
        self._default_editor_key = "antigravity"
        self._default_mode = "clipboard"
        self._workflow_started_at = {}
        self._git_operation_active = False
        self._github_lookup_generation = 0
        self._overlays = {}
        self.chatbot = AIChatbot()
        self._last_chat_response = ""
        self._overlay: Optional[StepOverlay] = None

        # Bind engine callbacks
                                                
                        
        # Bridge status callback for live AI status
        self.bridge.on_status_change = self._on_bridge_status
        
        # Chatbot callbacks
        self.chatbot.on_response = self._on_chat_response
        self.chatbot.on_error = self._on_chat_error
        self.chatbot.on_status = self._on_chat_status

        # UI state
        self._active_workflow: Optional[Workflow] = None
        self._last_workflow_name = ""
        self._execution_thread: Optional[threading.Thread] = None
        self._chat_panel_visible = False
        self._connection_monitor_id = None
        self._connection_monitor_active = False
        self._connection_monitor_generation = 0
        self._studio_connecting = set()
        self._studio_publishing = set()
        self._all_workflows = dict(self.engine.builtin_workflows)
        self.hidden_workflows: List[str] = []
        self.pinned_workflows: List[str] = ["iPortfolio"]
        self._step_frames = []
        self._editor_options = list(self.bridge.supported_editors)
        self._editor_display_by_key = {
            key: EditorBridge.EDITORS.get(key, {}).get("display", key)
            for key in self._editor_options
        }
        self._editor_display_options = [self._editor_display_by_key[key] for key in self._editor_options]
        self._editor_key_by_display = {
            display: key for key, display in self._editor_display_by_key.items()
        }
        self._editor_display_var = tk.StringVar(
            value=self._editor_display_by_key.get("antigravity", "antigravity")
        )
        
        # Mode options for the dropdown
        self.MODES = ["clipboard", "file_drop", "terminal", "auto_interact"]
        self._auto_launch_var = tk.BooleanVar(value=True)
        self._wf_enabled_var = tk.BooleanVar(value=True)
        self._auto_pilot_var = tk.BooleanVar(value=False)
        self._context_agent_var = tk.BooleanVar(value=False)
        self._use_ocr_var = tk.BooleanVar(value=True)
        self._refresh_step_var = tk.BooleanVar(value=False)
        self._auto_rotate_var = tk.BooleanVar(value=True)
        self._auto_republish_var = tk.BooleanVar(value=False)
        self._delay_var = tk.StringVar(value="3.0")
        self._global_delay_var = tk.StringVar(value="")  # Empty = use default delay
        self._loop_var = tk.BooleanVar(value=False)
        self._loop_interval_var = tk.StringVar(value="2")  # 2 mins
        
        # Stop every X steps
        self._stop_every_x_var = tk.StringVar(value="0")  # 0 = disabled
        
        # Overlay visibility
        self._enable_overlay_var = tk.BooleanVar(value=True)
        
        # Chat Provider & Model
        self._chat_provider_var = tk.StringVar(value=self.chatbot.provider)
        self._chat_model_var = tk.StringVar(value=self.chatbot.model)

        # Load saved workflows
        saved = self.engine.load_all_saved(self.WORKFLOW_SAVE_DIR)
        self._all_workflows.update(saved)

        # Build UI
        self._setup_styles()
        self._build_ui()

        # Load settings (including hidden workflows)
        self._load_settings()

        # Populate sidebar (respecting hidden status)
        self._populate_workflow_list()

        # Restore the last selected workflow so startup does not unexpectedly
        # open a different project's workflow after the user switches tasks.
        if self._all_workflows:
            visible_names = [n for n in self._all_workflows.keys() if n not in self.hidden_workflows]
            if visible_names:
                preferred_name = self._last_workflow_name
                self._select_workflow(
                    preferred_name if preferred_name in visible_names else visible_names[0]
                )
            else:
                self._select_workflow(list(self._all_workflows.keys())[0])

        # Chat Provider Trace (Add after load to prevent redundant save)
        self._chat_provider_var.trace_add("write", lambda *a: self._on_provider_change())
        self._chat_model_var.trace_add("write", self._on_model_change)
        
        # Proactive save on change (Add after load)
        self._global_delay_var.trace_add("write", lambda *a: self._save_settings())
        self._loop_var.trace_add("write", lambda *a: self._save_settings())
        self._loop_interval_var.trace_add("write", lambda *a: self._save_settings())
        self._stop_every_x_var.trace_add("write", lambda *a: self._save_settings())
        self._enable_overlay_var.trace_add("write", lambda *a: self._save_settings())
        self._use_ocr_var.trace_add("write", lambda *a: self._on_ocr_toggle())
        self._auto_rotate_var.trace_add("write", lambda *a: self._on_auto_rotate_toggle())
        self._auto_republish_var.trace_add("write", lambda *a: self._on_auto_republish_toggle())
        self._project_var.trace_add("write", self._on_project_path_change)

        # Sync UI and Bridge state
        self._on_editor_change()
        self._on_mode_change()

        # Update initial Project Label text
        self._update_project_ui_labels()

        # Close handler
        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)

        # A running workflow is persisted as an interrupted checkpoint when
        # the application closes.  Reconnect the selected workflow after the
        # UI has loaded so a restart resumes the exact saved step instead of
        # leaving the user at a static "Resume" button with no worker thread.
        # Explicitly stopped workflows remain manual: only crash/close
        # checkpoints are resumed automatically.
        self._startup_resume_scheduled = True
        self.root.after(1200, self._resume_checkpoint_on_startup)

    # ═══════════════════════════════════════════════════
    # STYLES
    # ═══════════════════════════════════════════════════
    def _setup_styles(self):
        style = ttk.Style()
        style.theme_use("clam")

        # Global background
        style.configure(".", background=COLORS["bg_dark"], foreground=COLORS["text"],
                         borderwidth=0, focuscolor=COLORS["accent"])

        # Frames
        style.configure("Dark.TFrame", background=COLORS["bg_dark"])
        style.configure("Card.TFrame", background=COLORS["bg_card"])
        style.configure("Mid.TFrame", background=COLORS["bg_mid"])

        # Labels
        style.configure("Title.TLabel", background=COLORS["bg_dark"],
                         foreground=COLORS["text"], font=("Segoe UI", 18, "bold"))
        style.configure("Subtitle.TLabel", background=COLORS["bg_dark"],
                         foreground=COLORS["text_dim"], font=("Segoe UI", 10))
        style.configure("Card.TLabel", background=COLORS["bg_card"],
                         foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background=COLORS["bg_card"],
                         foreground=COLORS["text"], font=("Segoe UI", 11, "bold"))
        style.configure("Mid.TLabel", background=COLORS["bg_mid"],
                         foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Dim.TLabel", background=COLORS["bg_dark"],
                         foreground=COLORS["text_dim"], font=("Segoe UI", 9))
        style.configure("Accent.TLabel", background=COLORS["bg_dark"],
                         foreground=COLORS["accent"], font=("Segoe UI", 10, "bold"))

        # Buttons
        style.configure("Action.TButton", background=COLORS["accent"],
                         foreground="#ffffff", font=("Segoe UI", 10, "bold"),
                         padding=(14, 6))
        style.map("Action.TButton",
                   background=[("active", COLORS["accent_hover"])],
                   foreground=[("active", "#ffffff")])

        style.configure("Danger.TButton", background=COLORS["red_dim"],
                         foreground="#ffffff", font=("Segoe UI", 10, "bold"),
                         padding=(14, 6))
        style.map("Danger.TButton",
                   background=[("active", COLORS["red"])])

        style.configure("Ghost.TButton", background=COLORS["bg_mid"],
                         foreground=COLORS["text_dim"], font=("Segoe UI", 9),
                         padding=(8, 4))
        style.map("Ghost.TButton",
                   background=[("active", COLORS["bg_hover"])],
                   foreground=[("active", COLORS["text"])])

        style.configure("Sidebar.TButton", background=COLORS["bg_mid"],
                         foreground=COLORS["text"], font=("Segoe UI", 10),
                         padding=(10, 8), anchor="w")
        style.map("Sidebar.TButton",
                   background=[("active", COLORS["bg_hover"])])

        style.configure("SidebarActive.TButton", background=COLORS["bg_card"],
                         foreground=COLORS["accent"], font=("Segoe UI", 10, "bold"),
                         padding=(10, 8), anchor="w")

        # Entry
        style.configure("Dark.TEntry", fieldbackground=COLORS["bg_input"],
                         foreground=COLORS["text"], insertcolor=COLORS["text"],
                         borderwidth=1, relief="solid")

        # Combobox
        style.configure("Dark.TCombobox", fieldbackground=COLORS["bg_input"],
                         foreground=COLORS["text"],
                         selectbackground=COLORS["accent"],
                         selectforeground="#ffffff")
        style.map("Dark.TCombobox",
                   fieldbackground=[("readonly", COLORS["bg_input"])],
                   foreground=[("readonly", COLORS["text"])])

        # Progressbar
        style.configure("Accent.Horizontal.TProgressbar",
                         troughcolor=COLORS["bg_input"],
                         background=COLORS["accent"],
                         darkcolor=COLORS["accent"],
                         lightcolor=COLORS["accent_hover"],
                         bordercolor=COLORS["border"],
                         thickness=6)

        # Separator
        style.configure("Dark.TSeparator", background=COLORS["border"])

        # LabelFrame
        style.configure("Card.TLabelframe", background=COLORS["bg_card"],
                         foreground=COLORS["text_dim"],
                         bordercolor=COLORS["border"])
        style.configure("Card.TLabelframe.Label", background=COLORS["bg_card"],
                         foreground=COLORS["text_dim"],
                         font=("Segoe UI", 9, "bold"))

        # Scrollbar styling
        style.configure("Vertical.TScrollbar", gripcount=0,
                         background=COLORS["bg_card"], troughcolor=COLORS["bg_dark"],
                         bordercolor=COLORS["border"], arrowcolor=COLORS["text_dim"],
                         lightcolor=COLORS["bg_card"], darkcolor=COLORS["bg_card"])
        style.map("Vertical.TScrollbar",
                  background=[("active", COLORS["bg_hover"]), ("pressed", COLORS["accent"])])

    # ═══════════════════════════════════════════════════
    # BUILD UI
    # ═══════════════════════════════════════════════════
    def _build_ui(self):
        # ── Top Bar ──
        top_bar = tk.Frame(self.root, bg=COLORS["bg_mid"], height=56)
        top_bar.pack(fill=tk.X, side=tk.TOP)
        top_bar.pack_propagate(False)

        tk.Label(top_bar, text="⚡", font=("Segoe UI", 20),
                 bg=COLORS["bg_mid"], fg=COLORS["yellow"]).pack(side=tk.LEFT, padx=(16, 4))
        tk.Label(top_bar, text="Auto-Prompt Workflow Runner", font=("Segoe UI", 14, "bold"),
                 bg=COLORS["bg_mid"], fg=COLORS["text"]).pack(side=tk.LEFT)
        tk.Label(top_bar, text="Chain prompts → Auto develop", font=("Segoe UI", 9),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(12, 0))

        # Settings button
        settings_btn = tk.Button(
            top_bar, text="⚙ Settings", font=("Segoe UI", 9),
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=12, pady=4,
            command=self._show_settings,
        )
        settings_btn.pack(side=tk.RIGHT, padx=16)

        # AI Chat toggle button
        self._chat_toggle_btn = tk.Button(
            top_bar, text="🤖 AI Chat", font=("Segoe UI", 9, "bold"),
            bg=COLORS["purple"], fg="#ffffff",
            activebackground=COLORS["accent"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=12, pady=4,
            command=self._toggle_chat_panel,
        )
        self._chat_toggle_btn.pack(side=tk.RIGHT, padx=(0, 6))

        # ── Main horizontal split ──
        main = tk.PanedWindow(self.root, orient=tk.HORIZONTAL,
                               bg=COLORS["border"], sashwidth=2, sashrelief="flat")
        main.pack(fill=tk.BOTH, expand=True, padx=0, pady=0)

        # ── LEFT: Workflow Sidebar ──
        sidebar = tk.Frame(main, bg=COLORS["bg_mid"], width=220)
        main.add(sidebar, minsize=180, width=220)

        sidebar_header = tk.Frame(sidebar, bg=COLORS["bg_mid"])
        sidebar_header.pack(fill=tk.X, padx=12, pady=(14, 6))
        tk.Label(sidebar_header, text="WORKFLOWS", font=("Segoe UI", 9, "bold"),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT)

        add_btn = tk.Button(
            sidebar_header, text="+ New", font=("Segoe UI", 8, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=2,
            command=self._new_workflow,
        )
        add_btn.pack(side=tk.RIGHT)

        self._unhide_btn = tk.Button(
            sidebar_header, text="👁 Show", font=("Segoe UI", 8),
            bg=COLORS["bg_mid"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=6, pady=2,
            command=self._show_unhide_dialog,
        )
        # Initially hidden, shown in _populate_workflow_list if needed
        self._unhide_btn.pack_forget()

        # Scrollable workflow list
        sidebar_scroll_frame = tk.Frame(sidebar, bg=COLORS["bg_mid"])
        sidebar_scroll_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        self._sidebar_canvas = tk.Canvas(
            sidebar_scroll_frame, bg=COLORS["bg_mid"],
            highlightthickness=0, bd=0,
        )
        sidebar_scrollbar = ttk.Scrollbar(sidebar_scroll_frame, orient="vertical",
                                         command=self._sidebar_canvas.yview)
        self._sidebar_list_frame = tk.Frame(self._sidebar_canvas, bg=COLORS["bg_mid"])
        
        self._sidebar_list_frame.bind("<Configure>",
                                lambda e: self._sidebar_canvas.configure(
                                    scrollregion=self._sidebar_canvas.bbox("all")))

        self._sidebar_canvas_window = self._sidebar_canvas.create_window(
            (0, 0), window=self._sidebar_list_frame, anchor="nw"
        )
        self._sidebar_canvas.configure(yscrollcommand=sidebar_scrollbar.set)

        sidebar_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._sidebar_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Make canvas resize inner frame width
        self._sidebar_canvas.bind("<Configure>", 
                                  lambda e: self._sidebar_canvas.itemconfig(self._sidebar_canvas_window, width=e.width))

        # Mouse wheel scrolling
        def _on_sidebar_mousewheel(event):
            self._sidebar_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        
        self._sidebar_canvas.bind("<Enter>", lambda e: self._sidebar_canvas.bind_all("<MouseWheel>", _on_sidebar_mousewheel))
        self._sidebar_canvas.bind("<Leave>", lambda e: self._sidebar_canvas.unbind_all("<MouseWheel>"))

        # ── RIGHT: Main content area ──
        right = tk.Frame(main, bg=COLORS["bg_dark"])
        main.add(right, minsize=600)

        # ── Right top split: config bar + steps ──
        # Config bar
        config_bar = tk.Frame(right, bg=COLORS["bg_card"])
        config_bar.pack(fill=tk.X, padx=12, pady=(10, 0))

        # Separate target actions from editor settings so narrow windows do not
        # pack controls off the edge of a single crowded row.
        target_row = tk.Frame(config_bar, bg=COLORS["bg_card"])
        target_row.pack(fill=tk.X, padx=10, pady=(3, 0))
        options_row = tk.Frame(config_bar, bg=COLORS["bg_card"])
        options_row.pack(fill=tk.X, padx=10, pady=(1, 3))

        # Container for project path / cloud target controls
        self._target_frame = tk.Frame(target_row, bg=COLORS["bg_card"])
        self._target_frame.pack(fill=tk.X, expand=True)

        self._project_label = tk.Label(self._target_frame, text="📁 Project:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text_dim"])
        self._project_label.pack(side=tk.LEFT, padx=(0, 4))
        
        self._project_var = tk.StringVar(value=self._default_project_path)
        self._project_entry = tk.Entry(
            self._target_frame, textvariable=self._project_var,
            font=("Segoe UI", 9), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0,
        )
        self._project_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=3)
        self._project_entry.bind("<Return>", lambda _event: self._refresh_github_remote_url())
        self._project_entry.bind("<FocusOut>", lambda _event: self._refresh_github_remote_url())

        self._browse_btn = tk.Button(
            self._target_frame, text="Browse", font=("Segoe UI", 8),
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=8,
            command=self._browse_project,
        )
        self._browse_btn.pack(side=tk.LEFT, padx=(0, 4))

        self._studio_url_row = tk.Frame(config_bar, bg=COLORS["bg_card"])
        self._studio_url_label = tk.Label(
            self._studio_url_row, text="Studio URL", font=("Segoe UI", 9),
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
        )
        self._studio_url_label.pack(side=tk.LEFT, padx=(0, 6))
        self._studio_url_var = tk.StringVar(value=STUDIO_HOME)
        self._studio_url_entry = tk.Entry(
            self._studio_url_row, textvariable=self._studio_url_var,
            font=("Segoe UI", 9), bg=COLORS["bg_input"], fg=COLORS["text"],
            insertbackground=COLORS["text"], disabledbackground=COLORS["bg_input"],
            disabledforeground=COLORS["text_dim"], relief="flat", bd=0,
        )
        self._studio_url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=3)
        self._studio_url_entry.bind("<Return>", lambda _event: self._save_studio_url())
        self._save_studio_url_btn = tk.Button(
            self._studio_url_row, text="Save URL", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["accent"], relief="flat", bd=0,
            padx=8, command=self._save_studio_url,
        )
        self._save_studio_url_btn.pack(side=tk.LEFT)
        self._editor_options_row = options_row

        self._media_frame = tk.Frame(config_bar, bg=COLORS["bg_card"])
        self._media_youtube_var = tk.StringVar(value=YOUTUBE_HOME)
        self._media_output_var = tk.StringVar()
        # Media model routing is automatic: prefer Neon and fall back to
        # Helium when Gemini reports Neon's limit.  Keep this internal value
        # only for migrating older settings; do not expose a selector here.
        self._media_model_var = tk.StringVar(value="Automatic (Neon → Helium)")
        # Media uses the same persistent managed Playwright profile as Google
        # AI Studio; it never depends on chrome://inspect consent dialogs.
        self._media_browser_var = tk.StringVar(value="Chrome")
        # Media uploads are public by default and not made for kids. Keep this as
        # an internal value for the upload bridge, but do not expose a selector
        # that can accidentally produce an invalid upload configuration.
        self._media_audience_var = tk.StringVar(value="not made for kids")
        media_row = tk.Frame(self._media_frame, bg=COLORS["bg_card"])
        self._media_youtube_row = media_row
        media_row.pack(fill=tk.X)
        tk.Label(media_row, text="YouTube Studio URL", bg=COLORS["bg_card"],
                 fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(0, 5))
        tk.Entry(media_row, textvariable=self._media_youtube_var, bg=COLORS["bg_input"],
                 fg=COLORS["text"], insertbackground=COLORS["text"], relief="flat").pack(
                     side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
        media_options = tk.Frame(self._media_frame, bg=COLORS["bg_card"])
        self._media_options_row = media_options
        media_options.pack(fill=tk.X, pady=3)
        tk.Label(media_options, text="Output folder", bg=COLORS["bg_card"],
                 fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(0, 5))
        tk.Entry(media_options, textvariable=self._media_output_var, bg=COLORS["bg_input"],
                 fg=COLORS["text"], insertbackground=COLORS["text"], relief="flat").pack(
                     side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
        tk.Button(media_options, text="Browse…", command=self._browse_media_output,
                  bg=COLORS["bg_input"], fg=COLORS["cyan"], relief="flat").pack(side=tk.LEFT, padx=4)
        tk.Label(media_options, text="Browser", bg=COLORS["bg_card"],
                 fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=4)
        ttk.Combobox(media_options, textvariable=self._media_browser_var,
                     values=("Chrome", "Edge"), state="readonly", width=8).pack(side=tk.LEFT)
        self._media_model_frame = tk.Frame(media_options, bg=COLORS["bg_card"])
        # Deliberately not packed: model choice belongs to the automatic
        # Gemini routing policy, not to a manual runner control.
        tk.Label(media_options, text="Audience: not made for kids", bg=COLORS["bg_card"],
                 fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=4)
        tk.Button(media_options, text="Save settings", command=self._save_media_settings,
                  bg=COLORS["bg_input"], fg=COLORS["cyan"], relief="flat").pack(side=tk.LEFT, padx=4)

        self._open_url_btn = tk.Button(
            self._target_frame, text="🌐 Connect / Open Studio", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["cyan"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["cyan"],
            relief="flat", bd=0, padx=8,
            command=self._open_project_url,
        )

        self._republish_btn = tk.Button(
            self._target_frame, text="🚀 Publish / Republish", font=("Segoe UI", 8, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8,
            command=self._on_manual_republish,
        )

        self._browser_usage_var = tk.StringVar(value="Model: waiting for Studio | prompts: 0 | quota switches: 0")
        self._browser_usage_label = tk.Label(
            self._target_frame, textvariable=self._browser_usage_var,
            font=("Segoe UI", 8), bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            anchor="w",
        )

        # Editor selector
        tk.Label(options_row, text="Editor:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(8, 4))
        editor_combo = ttk.Combobox(
            options_row, textvariable=self._editor_display_var,
            values=self._editor_display_options,
            state="readonly", width=18, style="Dark.TCombobox",
        )
        editor_combo.pack(side=tk.LEFT, padx=(0, 8))
        editor_combo.bind("<<ComboboxSelected>>", self._on_editor_change)

        # Send mode
        tk.Label(options_row, text="Mode:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(8, 4))
        self._mode_var = tk.StringVar(value="clipboard")
        mode_combo = ttk.Combobox(
            options_row, textvariable=self._mode_var,
            values=["clipboard", "file_drop", "terminal", "auto_interact"],
            state="readonly", width=12, style="Dark.TCombobox",
        )
        mode_combo.pack(side=tk.LEFT, padx=(0, 10))
        mode_combo.bind("<<ComboboxSelected>>", self._on_mode_change)

        # Step Delay Override (Global)
        tk.Label(options_row, text="Step Delay Override (s):", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(8, 4))
        tk.Entry(options_row, textvariable=self._global_delay_var, width=5,
                 font=("Cascadia Code", 9), bg=COLORS["bg_input"], fg=COLORS["text"],
                 relief="flat", justify="center").pack(side=tk.LEFT, padx=(0, 4))
        
        tk.Button(
            options_row, text="⚡ Apply", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["yellow"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["yellow"],
            relief="flat", bd=0, padx=8, pady=2,
            command=self._apply_global_delay,
        ).pack(side=tk.LEFT, padx=(0, 8))

        # ── Vertical split: steps editor on top, execution log on bottom ──
        content_pane = tk.PanedWindow(right, orient=tk.VERTICAL,
                                       bg=COLORS["border"], sashwidth=2, sashrelief="flat")
        content_pane.pack(fill=tk.BOTH, expand=True, padx=12, pady=8)

        # ── STEP EDITOR ──
        steps_outer = tk.Frame(content_pane, bg=COLORS["bg_card"])
        content_pane.add(steps_outer, minsize=200, height=340)

        steps_header = tk.Frame(steps_outer, bg=COLORS["bg_card"])
        steps_header.pack(fill=tk.X, padx=12, pady=(10, 4))

        self._wf_title_label = tk.Label(
            steps_header, text="Select a workflow",
            font=("Segoe UI", 13, "bold"), bg=COLORS["bg_card"], fg=COLORS["text"],
        )
        self._wf_title_label.pack(side=tk.LEFT)

        self._wf_desc_label = tk.Label(
            steps_header, text="",
            font=("Segoe UI", 9), bg=COLORS["bg_card"], fg=COLORS["text_dim"],
        )
        self._wf_desc_label.pack(side=tk.LEFT, padx=(12, 0))

        # Workflow actions row
        wf_actions = tk.Frame(steps_outer, bg=COLORS["bg_card"])
        wf_actions.pack(fill=tk.X, padx=12, pady=(0, 6))

        add_step_btn = tk.Button(
            wf_actions, text="+ Add Step", font=("Segoe UI", 9, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=3,
            command=self._add_step,
        )
        add_step_btn.pack(side=tk.LEFT)

        # Variables button
        vars_btn = tk.Button(
            wf_actions, text="{ } Variables", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=10, pady=3,
            command=self._edit_variables,
        )
        vars_btn.pack(side=tk.LEFT, padx=(8, 0))

        save_wf_btn = tk.Button(
            wf_actions, text="💾 Save", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=10, pady=3,
            command=self._save_current_workflow,
        )
        save_wf_btn.pack(side=tk.LEFT, padx=(8, 0))

        rename_wf_btn = tk.Button(
            wf_actions, text="✎ Rename", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["cyan"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["cyan"],
            relief="flat", bd=0, padx=10, pady=3,
            command=self._rename_workflow,
        )
        rename_wf_btn.pack(side=tk.LEFT, padx=(8, 0))

        delete_wf_btn = tk.Button(
            wf_actions, text="🗑 Delete Workflow", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["red"],
            activebackground=COLORS["red_dim"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=3,
            command=self._delete_workflow,
        )
        delete_wf_btn.pack(side=tk.RIGHT)

        # Workflow Enabled checkbox
        self._wf_enabled_var = tk.BooleanVar(value=True)
        enabled_cb = tk.Checkbutton(
            wf_actions, text="Enabled", variable=self._wf_enabled_var,
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_card"],
            font=("Segoe UI", 9)
        )
        enabled_cb.pack(side=tk.RIGHT, padx=(4, 0))

        # Step delay (default for new steps) hidden as it's confusing. Use global override or per-step.
        self._delay_var = tk.StringVar(value="5")

        # Scrollable steps list
        steps_canvas_frame = tk.Frame(steps_outer, bg=COLORS["bg_card"])
        steps_canvas_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 8))

        self._steps_canvas = tk.Canvas(
            steps_canvas_frame, bg=COLORS["bg_card"],
            highlightthickness=0, bd=0,
        )
        steps_scrollbar = ttk.Scrollbar(steps_canvas_frame, orient="vertical",
                                         command=self._steps_canvas.yview)
        self._steps_inner = tk.Frame(self._steps_canvas, bg=COLORS["bg_card"])
        self._steps_inner.bind("<Configure>",
                                lambda e: self._steps_canvas.configure(
                                    scrollregion=self._steps_canvas.bbox("all")))

        self._steps_canvas_window = self._steps_canvas.create_window(
            (0, 0), window=self._steps_inner, anchor="nw"
        )
        self._steps_canvas.configure(yscrollcommand=steps_scrollbar.set)

        steps_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._steps_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Make canvas resize inner frame width
        self._steps_canvas.bind("<Configure>", self._on_canvas_resize)

        # Mouse wheel scrolling
        def _on_steps_mousewheel(event):
            self._steps_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        
        self._steps_canvas.bind("<Enter>", lambda e: self._steps_canvas.bind_all("<MouseWheel>", _on_steps_mousewheel))
        self._steps_canvas.bind("<Leave>", lambda e: self._steps_canvas.unbind_all("<MouseWheel>"))

        # ── EXECUTION LOG ──
        exec_outer = tk.Frame(content_pane, bg=COLORS["bg_mid"])
        content_pane.add(exec_outer, minsize=180)

        exec_header = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        exec_header.pack(fill=tk.X, padx=12, pady=(10, 4))

        tk.Label(exec_header, text="EXECUTION LOG", font=("Segoe UI", 9, "bold"),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT)

        # Keep actions on their own full-width row. The old layout squeezed
        # Run/Pause/Stop beside long status text, hiding controls on narrow windows.
        self._ai_status_var = tk.StringVar(value="")
        ctrl_frame = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        ctrl_frame.pack(fill=tk.X, padx=12, pady=(0, 4))

        self._run_btn = tk.Button(
            ctrl_frame, text="▶  Run", font=("Segoe UI", 10, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=14, pady=4,
            command=self._run_workflow,
        )
        self._run_btn.pack(side=tk.LEFT, padx=(0, 6))

        self._pause_btn = tk.Button(
            ctrl_frame, text="⏸ Pause", font=("Segoe UI", 10),
            bg=COLORS["bg_card"], fg=COLORS["yellow"],
            activebackground=COLORS["yellow"], activeforeground="#000000",
            relief="flat", bd=0, padx=14, pady=4,
            command=self._pause_resume,
            state="disabled",
        )
        self._pause_btn.pack(side=tk.LEFT, padx=(0, 6))

        self._stop_btn = tk.Button(
            ctrl_frame, text="⏹ Stop", font=("Segoe UI", 10),
            bg=COLORS["bg_card"], fg=COLORS["red"],
            activebackground=COLORS["red"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=14, pady=4,
            command=self._stop_workflow,
            state="disabled",
        )
        self._stop_btn.pack(side=tk.LEFT, padx=(0, 6))

        self._reset_steps_btn = tk.Button(
            ctrl_frame, text="↺ Reset steps", font=("Segoe UI", 9),
            bg=COLORS["bg_card"], fg=COLORS["yellow"],
            activebackground=COLORS["yellow"], activeforeground="#000000",
            relief="flat", bd=0, padx=10, pady=4,
            command=self._reset_steps,
            state="disabled",
        )
        self._reset_steps_btn.pack(side=tk.LEFT, padx=(0, 6))

        clear_btn = tk.Button(
            ctrl_frame, text="Clear", font=("Segoe UI", 9),
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["text"],
            relief="flat", bd=0, padx=10, pady=4,
            command=self._clear_log,
        )
        clear_btn.pack(side=tk.RIGHT)

        status_row = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        status_row.pack(fill=tk.X, padx=12, pady=(0, 3))
        self._ai_status_label = tk.Label(
            status_row, textvariable=self._ai_status_var,
            font=("Segoe UI", 9, "bold"), bg=COLORS["bg_mid"], fg=COLORS["cyan"],
            anchor="w", justify=tk.LEFT, wraplength=760,
        )
        self._ai_status_label.pack(fill=tk.X)

        # Split loop settings across two rows so checkboxes remain visible at
        # the app's supported minimum window width.
        loop_row = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        loop_row.pack(fill=tk.X, padx=12, pady=(0, 2))
        loop_options_row = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        loop_options_row.pack(fill=tk.X, padx=12, pady=(0, 6))

        self._github_row = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        tk.Label(
            self._github_row, text="GitHub URL:", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_mid"], fg=COLORS["text_dim"],
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._github_url_var = tk.StringVar(value="")
        self._github_url_entry = tk.Entry(
            self._github_row, textvariable=self._github_url_var,
            font=("Segoe UI", 8), bg=COLORS["bg_input"], fg=COLORS["text"],
            insertbackground=COLORS["text"], relief="flat", bd=0,
        )
        self._github_url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=3)
        self._git_pull_btn = tk.Button(
            self._github_row, text="⬇ Pull", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["cyan"], relief="flat", bd=0, padx=9,
            command=lambda: self._start_git_sync("pull"),
        )
        self._git_pull_btn.pack(side=tk.LEFT, padx=(0, 4))
        self._git_push_btn = tk.Button(
            self._github_row, text="⬆ Push", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["green"], relief="flat", bd=0, padx=9,
            command=lambda: self._start_git_sync("push"),
        )
        self._git_push_btn.pack(side=tk.LEFT)

        self._loop_cb = tk.Checkbutton(
            loop_row, text="Repeat workflow", variable=self._loop_var,
            bg=COLORS["bg_mid"], fg=COLORS["text"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 9, "bold"), command=self._on_loop_toggle
        )
        self._loop_cb.pack(side=tk.LEFT)

        self._use_ocr_cb = tk.Checkbutton(
            loop_options_row, text="Auto OCR Click", variable=self._use_ocr_var,
            bg=COLORS["bg_mid"], fg=COLORS["accent"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 8, "bold")
        )

        self._refresh_step_cb = tk.Checkbutton(
            loop_options_row, text="🔄 Refresh on Step", variable=self._refresh_step_var,
            bg=COLORS["bg_mid"], fg=COLORS["yellow"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 8, "bold"),
            command=self._on_refresh_step_toggle
        )

        self._auto_rotate_cb = tk.Checkbutton(
            loop_options_row, text="🔀 Auto-Switch Model", variable=self._auto_rotate_var,
            bg=COLORS["bg_mid"], fg=COLORS["cyan"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 8, "bold"),
            command=self._on_auto_rotate_toggle
        )

        self._auto_republish_cb = tk.Checkbutton(
            loop_options_row, text="🚀 Auto-Publish on Completion", variable=self._auto_republish_var,
            bg=COLORS["bg_mid"], fg=COLORS["green"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 8, "bold"),
            command=self._on_auto_republish_toggle
        )

        self._context_agent_cb = tk.Checkbutton(
            loop_options_row, text="🛸 Context Agent", variable=self._context_agent_var,
            bg=COLORS["bg_mid"], fg=COLORS["cyan"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_mid"],
            font=("Segoe UI", 9, "bold"),
            command=self._on_context_agent_toggle
        )
        self._context_agent_cb.pack(side=tk.LEFT, padx=(8, 0))
        # Workflow steps are intentionally sent exactly as authored. Context
        # injection is not implemented for this control, so don't present it
        # as an active workflow feature.
        self._context_agent_cb.configure(
            state=tk.DISABLED,
            text="🛸 Context Agent (not applied to workflow steps)",
            disabledforeground=COLORS["text_dim"],
        )

        tk.Label(loop_row, text="Interval after full run (min):", font=("Segoe UI", 9),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(12, 4))
        
        tk.Entry(
            loop_row, textvariable=self._loop_interval_var, width=5,
            font=("Segoe UI", 9), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0, justify="center"
        ).pack(side=tk.LEFT, ipady=2)

        # Checkpoint pauses only after X successful steps have completed.
        tk.Label(loop_row, text="Pause after X completed steps:", font=("Segoe UI", 9),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(20, 4))
        
        tk.Entry(
            loop_row, textvariable=self._stop_every_x_var, width=5,
            font=("Segoe UI", 9), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0, justify="center"
        ).pack(side=tk.LEFT, ipady=2)
        
        tk.Label(loop_row, text="(0=off)", font=("Segoe UI", 8),
                 bg=COLORS["bg_mid"], fg=COLORS["text_muted"]).pack(side=tk.LEFT, padx=(4, 0))

        # Progress bar
        self._progress_frame = tk.Frame(exec_outer, bg=COLORS["bg_mid"])
        prog_frame = self._progress_frame
        prog_frame.pack(fill=tk.X, padx=12, pady=(0, 4))
        self._progress_var = tk.DoubleVar(value=0)
        self._progress_bar = ttk.Progressbar(
            prog_frame, variable=self._progress_var,
            maximum=100, style="Accent.Horizontal.TProgressbar",
        )
        self._progress_bar.pack(fill=tk.X)

        # Log text with scrollbar
        log_container = tk.Frame(exec_outer, bg=COLORS["bg_dark"])
        log_container.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        self._log_text = tk.Text(
            log_container, wrap=tk.WORD,
            bg=COLORS["bg_dark"], fg=COLORS["text"],
            font=("Cascadia Code", 9), relief="flat", bd=0,
            insertbackground=COLORS["text"],
            selectbackground=COLORS["accent"],
            padx=12, pady=8,
        )
        log_scrollbar = ttk.Scrollbar(log_container, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=log_scrollbar.set)
        
        self._log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Log tags
        self._log_text.tag_configure("timestamp", foreground=COLORS["text_muted"])
        self._log_text.tag_configure("info", foreground=COLORS["accent"])
        self._log_text.tag_configure("success", foreground=COLORS["green"])
        self._log_text.tag_configure("error", foreground=COLORS["red"])
        self._log_text.tag_configure("warning", foreground=COLORS["yellow"])
        self._log_text.tag_configure("step", foreground=COLORS["purple"])
        self._log_text.tag_configure("dim", foreground=COLORS["text_dim"])

        # Status bar
        status_bar = tk.Frame(self.root, bg=COLORS["bg_mid"], height=28)
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)
        status_bar.pack_propagate(False)

        self._status_var = tk.StringVar(value="Ready")
        tk.Label(status_bar, textvariable=self._status_var, font=("Segoe UI", 8),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=12)

        self._editor_status = tk.Label(
            status_bar, text="⚡ Antigravity IDE", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_mid"], fg=COLORS["accent"],
        )
        self._editor_status.pack(side=tk.RIGHT, padx=12)

        self._chatbot_status_label = tk.Label(
            status_bar, text=self.chatbot.status_text, font=("Segoe UI", 8),
            bg=COLORS["bg_mid"], fg=COLORS["text_dim"],
        )
        self._chatbot_status_label.pack(side=tk.RIGHT, padx=(0, 12))

        # ── AI CHAT PANEL (initially hidden) ──
        self._chat_panel = tk.Frame(self.root, bg=COLORS["bg_card"], width=340)
        # Not packed yet — toggled by _toggle_chat_panel

        # Chat panel header
        chat_header = tk.Frame(self._chat_panel, bg=COLORS["bg_mid"])
        chat_header.pack(fill=tk.X)

        tk.Label(chat_header, text="🤖 AI Assistant", font=("Segoe UI", 11, "bold"),
                 bg=COLORS["bg_mid"], fg=COLORS["text"]).pack(side=tk.LEFT, padx=12, pady=8)

        self._chat_status_var = tk.StringVar(value=self.chatbot.status_text)
        tk.Label(chat_header, textvariable=self._chat_status_var, font=("Segoe UI", 8),
                 bg=COLORS["bg_mid"], fg=COLORS["text_dim"]).pack(side=tk.LEFT, padx=(0, 8), pady=8)

        tk.Button(
            chat_header, text="🗑", font=("Segoe UI", 9),
            bg=COLORS["bg_mid"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"],
            relief="flat", bd=0, padx=6,
            command=self._clear_chat,
        ).pack(side=tk.RIGHT, padx=8)

        # Quick action buttons
        actions_frame = tk.Frame(self._chat_panel, bg=COLORS["bg_card"])
        actions_frame.pack(fill=tk.X, padx=8, pady=(6, 4))

        tk.Button(
            actions_frame, text="✨ Generate Workflow", font=("Segoe UI", 8, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=3,
            command=self._ai_generate_workflow,
        ).pack(side=tk.LEFT, padx=(0, 4))

        tk.Button(
            actions_frame, text="🔧 Refine Step", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["accent"],
            activebackground=COLORS["accent"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=3,
            command=self._ai_refine_prompt,
        ).pack(side=tk.LEFT, padx=(4, 4))

        tk.Button(
            actions_frame, text="✨ Suggest", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["green"],
            activebackground=COLORS["green"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=3,
            command=lambda: self._ai_generate_workflow("Suggest the next logical development step based on my project context."),
        ).pack(side=tk.LEFT, padx=(0, 4))

        tk.Button(
            actions_frame, text="📋 Sync", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["purple"],
            activebackground=COLORS["purple"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=8, pady=3,
            command=self._on_sync_project,
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Checkbutton(
            actions_frame, text="🔄 Auto-Pilot", variable=self._auto_pilot_var,
            font=("Segoe UI", 8), bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_card"], activeforeground=COLORS["text"],
            selectcolor=COLORS["bg_input"], bd=0
        ).pack(side=tk.LEFT)

        # Chat messages display with scrollbar
        chat_container = tk.Frame(self._chat_panel, bg=COLORS["bg_dark"])
        chat_container.pack(fill=tk.BOTH, expand=True, padx=8, pady=(4, 4))

        self._chat_display = tk.Text(
            chat_container, wrap=tk.WORD,
            bg=COLORS["bg_dark"], fg=COLORS["text"],
            font=("Segoe UI", 9), relief="flat", bd=0,
            insertbackground=COLORS["text"],
            selectbackground=COLORS["accent"],
            padx=10, pady=8, state="disabled",
        )
        chat_scrollbar = ttk.Scrollbar(chat_container, orient="vertical", command=self._chat_display.yview)
        self._chat_display.configure(yscrollcommand=chat_scrollbar.set)
        
        self._chat_display.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        chat_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Chat display tags
        self._chat_display.tag_configure("user", foreground=COLORS["accent"], font=("Segoe UI", 9, "bold"))
        self._chat_display.tag_configure("bot", foreground=COLORS["green"])
        self._chat_display.tag_configure("error", foreground=COLORS["red"])
        self._chat_display.tag_configure("system", foreground=COLORS["text_muted"], font=("Segoe UI", 8, "italic"))

        # Chat input area
        chat_input_frame = tk.Frame(self._chat_panel, bg=COLORS["bg_card"])
        chat_input_frame.pack(fill=tk.X, padx=8, pady=(0, 8))

        self._chat_input = tk.Text(
            chat_input_frame, height=3, wrap=tk.WORD,
            bg=COLORS["bg_input"], fg=COLORS["text"],
            font=("Segoe UI", 9), relief="flat", bd=0,
            insertbackground=COLORS["text"],
            selectbackground=COLORS["accent"],
            padx=8, pady=6,
        )
        self._chat_input.pack(fill=tk.X, pady=(0, 4))
        self._chat_input.bind("<Return>", self._on_chat_enter)
        self._chat_input.insert("1.0", "")

        send_chat_btn = tk.Button(
            chat_input_frame, text="Send  ➤", font=("Segoe UI", 9, "bold"),
            bg=COLORS["accent"], fg="#ffffff",
            activebackground=COLORS["accent_hover"], activeforeground="#ffffff",
            relief="flat", bd=0, padx=14, pady=4,
            command=self._send_chat_message,
        )
        send_chat_btn.pack(side=tk.RIGHT)

        tk.Button(
            chat_input_frame, text="✨ Load Steps", font=("Segoe UI", 8),
            bg=COLORS["bg_input"], fg=COLORS["accent"],
            activebackground=COLORS["bg_hover"],
            relief="flat", bd=0, padx=8,
            command=self._on_manual_load_steps,
        ).pack(side=tk.RIGHT, padx=4)

    # ═══════════════════════════════════════════════════
    # CANVAS HELPERS
    # ═══════════════════════════════════════════════════
    def _on_canvas_resize(self, event):
        self._steps_canvas.itemconfig(self._steps_canvas_window, width=event.width)

    # ═══════════════════════════════════════════════════
    # SIDEBAR
    # ═══════════════════════════════════════════════════
    def _populate_workflow_list(self):
        for child in self._sidebar_list_frame.winfo_children():
            child.destroy()
            
        # Show/hide unhide button
        if self.hidden_workflows:
            self._unhide_btn.pack(side=tk.RIGHT, padx=4)
        else:
            self._unhide_btn.pack_forget()

        # Sort workflows so current & running & pinned are at the top
        def _wf_sort_key(item):
            name, wf = item
            is_active = bool(self._active_workflow and self._active_workflow.name == name)
            engine = self.engines.get(name)
            is_running = bool(engine and engine.is_running)
            is_pinned = name in getattr(self, "pinned_workflows", [])
            if is_running and is_active:
                return (0, name.lower())
            elif is_running:
                return (1, name.lower())
            elif is_active:
                return (2, name.lower())
            elif is_pinned:
                return (3, name.lower())
            return (4, name.lower())

        visible_wfs = [
            (name, wf) for name, wf in self._all_workflows.items()
            if name not in self.hidden_workflows
        ]
        visible_wfs.sort(key=_wf_sort_key)

        for name, wf in visible_wfs:
            is_active = (self._active_workflow and self._active_workflow.name == name)
            engine = self.engines.get(name)
            is_running = bool(engine and engine.is_running)
            is_pinned = name in getattr(self, "pinned_workflows", [])
            btn_bg = COLORS["bg_card"] if is_active else COLORS["bg_mid"]
            btn_fg = COLORS["accent"] if is_active else COLORS["text"]
            btn_font = ("Segoe UI", 10, "bold") if is_active else ("Segoe UI", 10)

            btn_frame = tk.Frame(self._sidebar_list_frame, bg=btn_bg, cursor="hand2")
            btn_frame.pack(fill=tk.X, pady=2, ipady=6)

            # Left accent bar for active
            if is_active:
                accent_bar = tk.Frame(btn_frame, bg=COLORS["accent"], width=3)
                accent_bar.pack(side=tk.LEFT, fill=tk.Y)

            # Pin / Unpin button on right
            pin_btn = tk.Label(
                btn_frame,
                text="📌" if is_pinned else "📍",
                font=("Segoe UI", 9),
                bg=btn_bg,
                fg=COLORS["accent"] if is_pinned else COLORS["text_dim"],
                cursor="hand2",
            )
            pin_btn.pack(side=tk.RIGHT, padx=6)
            pin_btn.bind("<Button-1>", lambda e, n=name: self._toggle_pin_workflow(n))

            icon = "⏳" if is_running else ("▶" if is_active else "○")
            label = tk.Label(
                btn_frame, text=f"  {icon}  {name}",
                font=btn_font, bg=btn_bg, fg=btn_fg,
                anchor="w",
            )
            label.pack(fill=tk.X, padx=4)

            desc = tk.Label(
                btn_frame, text=f"     {len(wf.steps)} steps" + (" · RUNNING" if is_running else ""),
                font=("Segoe UI", 8), bg=btn_bg, fg=COLORS["text_muted"],
                anchor="w",
            )
            desc.pack(fill=tk.X, padx=4)

            # Click handler
            for widget in (btn_frame, label, desc):
                widget.bind("<Button-1>", lambda e, n=name: self._select_workflow(n))

    def _toggle_pin_workflow(self, name: str):
        if not hasattr(self, "pinned_workflows"):
            self.pinned_workflows = []
        if name in self.pinned_workflows:
            self.pinned_workflows.remove(name)
            self._log(f"Unpinned workflow: {name}", "info")
        else:
            self.pinned_workflows.append(name)
            self._log(f"📌 Pinned workflow: {name} to top", "info")
        self._populate_workflow_list()
        self._save_settings()

    def _select_workflow(self, name: str):
        if name in self._all_workflows:
            previous_name = self._active_workflow.name if self._active_workflow else None
            if previous_name:
                self._capture_workflow_target(previous_name)
            self._active_workflow = self._all_workflows[name]
            self._last_workflow_name = name
            target = self._workflow_target_settings.get(name, {})
            studio_url = self._studio_url_for_workflow(name)
            editor_key = self._normalize_editor_key(
                target.get("editor", self._default_editor_key)
            )
            self._editor_display_var.set(
                self._editor_display_by_key.get(editor_key, self._editor_display_options[0])
            )
            self._mode_var.set(self._normalize_mode(target.get("mode", self._default_mode)))
            self._project_var.set(target.get("project_path", self._default_project_path))
            if self._project_var.get().startswith(STUDIO_HOME):
                if target:
                    target.setdefault("browser_url", studio_url)
                elif not previous_name and self._get_selected_editor_key() == "google_ai_studio":
                    # A settings file from before per-workflow URLs used a single
                    # project path for the first selected workflow.
                    studio_url = self._project_var.get()
                    self._workflow_target_settings.setdefault(name, {})["browser_url"] = studio_url
                self._project_var.set(self._default_project_path)
            self._studio_url_var.set(studio_url)
            self._media_youtube_var.set(target.get("youtube_url", YOUTUBE_HOME))
            self._media_output_var.set(target.get("media_output", ""))
            self._media_model_var.set("Automatic (Neon → Helium)")
            self._media_browser_var.set(target.get("media_browser", "Chrome"))
            self._media_audience_var.set("not made for kids")
            self._on_editor_change()
            self.bridge.mode = self._mode_var.get()
            existing_engine = self.engines.get(name)
            existing_bridge = self.bridges.get(name)
            if existing_bridge and not (existing_engine and existing_engine.is_running):
                existing_bridge.editor = self._get_selected_editor_key()
                existing_bridge.mode = self._mode_var.get()
                if existing_bridge.editor != "google_ai_studio":
                    existing_bridge.project_path = self._project_var.get() or Path.cwd()
            self._wf_title_label.config(text=self._active_workflow.name)
            self._wf_desc_label.config(text=self._active_workflow.description)
            self._render_steps()
            self._populate_workflow_list()
            self._overlay = self._overlays.get(name)
            self._update_ui_state()
            self._save_settings()

    def _resume_checkpoint_on_startup(self):
        """Resume a crash/close checkpoint after the GUI is fully initialized."""
        if not getattr(self, "_startup_resume_scheduled", False):
            return
        self._startup_resume_scheduled = False
        workflow = self._active_workflow
        if workflow is None:
            return
        try:
            engine = self._get_engine(workflow.name)
            record = engine._read_checkpoints().get(workflow.name)
            status = str(record.get("status") or "").casefold() if isinstance(record, dict) else ""
            if status not in {"running", "interrupted"} or engine.resume_step_index is None:
                return
            editor_key = self._get_selected_editor_key()
            if editor_key in MEDIA_EDITORS and not self._media_checkpoint_matches_step(
                workflow, workflow.name, engine.resume_step_index
            ):
                self._log(
                    "Saved media checkpoint does not match the current manifest; automatic resume was withheld.",
                    "warning",
                )
                return
            self._log(
                f"↻ Automatically resuming {workflow.name} at Step {engine.resume_step_index + 1} after application restart.",
                "warning",
            )
            self._start_selected_workflow()
        except Exception as exc:
            self._log(f"Automatic checkpoint resume could not start: {exc}", "error")

    def _capture_workflow_target(self, wf_name: str):
        if not wf_name:
            return
        entry = self._workflow_target_settings.get(wf_name, {})
        editor_key = self._get_selected_editor_key()
        entry["editor"] = editor_key
        entry["mode"] = self._normalize_mode(self._mode_var.get())
        entry["project_path"] = self._project_var.get()
        if editor_key in MEDIA_EDITORS:
            entry.update(
                browser_url=self._studio_url_var.get().strip(),
                youtube_url=self._media_youtube_var.get().strip(),
                media_output=self._media_output_var.get().strip(),
                media_model="Automatic (Neon → Helium)",
                media_browser=self._media_browser_var.get(),
                media_audience="not made for kids",
                media_visibility="public",
            )
        self._workflow_target_settings[wf_name] = entry

    def _studio_url_for_workflow(self, wf_name: str) -> str:
        target = self._workflow_target_settings.get(wf_name, {})
        editor = self._normalize_editor_key(target.get("editor", self._default_editor_key))
        if editor in MEDIA_EDITORS:
            return target.get("browser_url") or (GEMINI_HOME if editor == "gemini" else YOUTUBE_HOME)
        # Earlier versions sometimes saved the Studio address in the folder field.
        legacy_path = target.get("project_path", "")
        if not isinstance(legacy_path, str) or not legacy_path.startswith(STUDIO_HOME):
            legacy_path = ""
        return target.get("browser_url") or legacy_path or (
            LEGACY_PORTFOLIO_URL if wf_name == "iPortfolio" else STUDIO_HOME
        )

    def _save_studio_url(self, *, for_connect=False) -> Optional[str]:
        if not self._active_workflow:
            messagebox.showwarning("Select a workflow", "Select a workflow to configure its Studio URL.")
            return None

        wf_name = self._active_workflow.name
        if self._get_selected_editor_key() in MEDIA_EDITORS:
            return self._save_media_settings()
        if self._studio_target_busy(wf_name):
            return None
        if not get_playwright_manager:
            self._log_studio_connection_failure(wf_name, f"The browser engine could not load. {_studio_import_error}")
            return None
        try:
            url = normalize_ai_studio_url(self._studio_url_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid Studio URL", str(exc))
            self._studio_url_entry.focus_set()
            return None

        self._capture_workflow_target(wf_name)
        target = self._workflow_target_settings[wf_name]
        previous = target.get("browser_url")
        target["browser_url"] = url
        if not self._save_settings():
            if previous is None:
                target.pop("browser_url", None)
            else:
                target["browser_url"] = previous
            return None
        self._studio_url_var.set(url)
        self._get_bridge(wf_name).configured_browser_url = url
        if not for_connect:
            self._log(f"[{wf_name}] Studio URL saved. Click Connect / Open Studio to open it.", "success")
            self._start_connection_monitor()
        return url

    def _browse_media_output(self):
        """Choose the local folder where Gemini artifacts are collected."""
        if not self._active_workflow:
            return
        current = self._media_output_var.get().strip()
        initial = current if current and os.path.isdir(current) else str(default_output(self._active_workflow.name))
        selected = filedialog.askdirectory(
            parent=self.root,
            title="Choose Gemini output folder",
            initialdir=initial if os.path.isdir(initial) else str(Path.home() / "Downloads"),
            mustexist=False,
        )
        if selected:
            self._media_output_var.set(selected)
            self._save_media_settings()

    def _save_media_settings(self):
        if not self._active_workflow:
            return None
        editor = self._get_selected_editor_key()
        try:
            primary = media_url(self._studio_url_var.get(), "gemini" if editor == "gemini" else "youtube")
            youtube = media_url(self._media_youtube_var.get(), "youtube") if editor == "gemini" else primary
        except ValueError as exc:
            messagebox.showerror("Invalid media URL", str(exc))
            return None
        self._studio_url_var.set(primary)
        if editor == "youtube_studio":
            self._media_youtube_var.set(primary)
        self._media_youtube_var.set(youtube)
        # The upload policy is deliberately fixed for this workflow. This
        # keeps the UI and the YouTube upload bridge in agreement.
        self._media_audience_var.set("not made for kids")
        wf_name = self._active_workflow.name
        self._capture_workflow_target(wf_name)
        if not self._save_settings():
            return None
        self._log(f"[{wf_name}] Media settings saved.", "info")
        return primary

    def _configure_media_bridge(self, bridge, wf_name):
        editor = self._get_selected_editor_key()
        primary = self._studio_url_var.get().strip()
        youtube = self._media_youtube_var.get().strip() if editor == "gemini" else primary
        media = bridge.configure_media(
            gemini=primary if editor == "gemini" else GEMINI_HOME,
            youtube=youtube,
            output=self._media_output_var.get().strip() or str(default_output(wf_name)),
            # Gemini model selection is handled internally by MediaWorkflow;
            # never pass a user-selected model from the runner UI.
            model="",
            browser=self._media_browser_var.get(),
            audience="not made for kids",
            visibility="public",
            target_changed=lambda url, name=wf_name: self._media_target_changed(name, url),
        )
        return media

    def _media_target_changed(self, wf_name, url):
        """Persist a Gemini rollover URL as the workflow's active target."""
        def apply():
            target = self._workflow_target_settings.setdefault(wf_name, {})
            target["browser_url"] = url
            if self._active_workflow and self._active_workflow.name == wf_name:
                self._studio_url_var.set(url)
            self._save_settings()
            self._log(f"[{wf_name}] Gemini chat target updated to {url}", "info")
        try:
            self.root.after(0, apply)
        except Exception:
            # The callback can fire during shutdown; the manifest remains the
            # authoritative resume target even if Tk is already closing.
            try:
                apply()
            except Exception:
                pass

    def _open_media(self, service):
        if not self._active_workflow:
            return
        if self._get_engine(self._active_workflow.name).is_running:
            self._log("Stop or finish the workflow before changing its media connection.", "warning")
            return
        if self._save_media_settings() is None:
            return
        wf_name = self._active_workflow.name
        try:
            media = self._configure_media_bridge(self._get_bridge(wf_name), wf_name)
        except ValueError as exc:
            self._log(str(exc), "error")
            return
        def connect():
            try:
                detail = media.connect(service)
                self.root.after(0, self._log, f"[{wf_name}] {detail}", "info")
            except Exception as exc:
                self.root.after(0, self._log, f"[{wf_name}] Media connection failed: {exc}", "error")
        threading.Thread(target=connect, daemon=True).start()

    def _show_unhide_dialog(self):
        if not self.hidden_workflows:
            return
            
        dialog = tk.Toplevel(self.root)
        dialog.title("Hidden Workflows")
        dialog.geometry("340x450")
        dialog.configure(bg=COLORS["bg_card"])
        dialog.transient(self.root)
        dialog.grab_set()
        
        tk.Label(dialog, text="Hidden Workflows", font=("Segoe UI", 11, "bold"),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(pady=15)
                 
        list_container = tk.Frame(dialog, bg=COLORS["bg_card"])
        list_container.pack(fill=tk.BOTH, expand=True, padx=20)
        
        def unhide(name):
            if name in self.hidden_workflows:
                self.hidden_workflows.remove(name)
                self._populate_workflow_list()
                self._save_settings()
                if not self.hidden_workflows:
                    dialog.destroy()
                else:
                    refresh()

        def refresh():
            for child in list_container.winfo_children(): child.destroy()
            for name in self.hidden_workflows:
                f = tk.Frame(list_container, bg=COLORS["bg_mid"])
                f.pack(fill=tk.X, pady=2)
                tk.Label(f, text=name, bg=COLORS["bg_mid"], fg=COLORS["text"], font=("Segoe UI", 9)).pack(side=tk.LEFT, padx=10, pady=8)
                tk.Button(f, text="Unhide", font=("Segoe UI", 8, "bold"), bg=COLORS["accent"], fg="#ffffff",
                          relief="flat", bd=0, padx=10, pady=4,
                          command=lambda n=name: unhide(n)).pack(side=tk.RIGHT, padx=5)
        
        refresh()
        
        tk.Button(dialog, text="Close", font=("Segoe UI", 10), bg=COLORS["bg_input"], fg=COLORS["text"],
                  relief="flat", padx=20, pady=6, command=dialog.destroy).pack(pady=20)

    # ═══════════════════════════════════════════════════
    # STEP EDITOR
    # ═══════════════════════════════════════════════════
    def _render_steps(self):
        """Render all steps of the active workflow in the editor"""
        for child in self._steps_inner.winfo_children():
            child.destroy()
        self._step_frames.clear()

        if not self._active_workflow:
            return

        for i, step in enumerate(self._active_workflow.steps):
            self._create_step_card(i, step)

    def _create_step_card(self, index: int, step: WorkflowStep):
        """Create a single step card widget"""
        status_color = STATUS_COLORS.get(step.status, COLORS["text_muted"])
        status_icon = STATUS_ICONS.get(step.status, "○")

        card = tk.Frame(self._steps_inner, bg=COLORS["bg_input"], bd=0,
                         highlightbackground=COLORS["border"], highlightthickness=1)
        card.pack(fill=tk.X, padx=6, pady=3, ipady=4)

        # Header row
        header = tk.Frame(card, bg=COLORS["bg_input"])
        header.pack(fill=tk.X, padx=8, pady=(6, 2))

        # Status dot
        tk.Label(header, text=status_icon, font=("Segoe UI", 10),
                 bg=COLORS["bg_input"], fg=status_color).pack(side=tk.LEFT, padx=(0, 6))

        # Step name — editable
        name_var = tk.StringVar(value=step.name)
        name_entry = tk.Entry(
            header, textvariable=name_var,
            font=("Segoe UI", 10, "bold"), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0,
        )
        name_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        name_var.trace_add("write", lambda *a, i=index, v=name_var: self._update_step_name(i, v.get()))

        # Step success/failure badges
        if getattr(step, "success_count", 0) > 0 or getattr(step, "failure_count", 0) > 0:
            badge_text = f"✅{step.success_count}"
            if step.failure_count > 0:
                badge_text += f" ❌{step.failure_count}"
            tk.Label(
                header, text=badge_text,
                font=("Segoe UI", 8, "bold"),
                bg=COLORS["bg_dark"],
                fg=COLORS["green"] if step.failure_count == 0 else COLORS["yellow"],
                padx=6, pady=1
            ).pack(side=tk.LEFT, padx=(6, 4))

        enabled_var = tk.BooleanVar(value=step.enabled)
        enabled_cb = tk.Checkbutton(
            header, text="Enabled", variable=enabled_var,
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_input"],
            font=("Segoe UI", 8),
            command=lambda i=index, v=enabled_var: self._toggle_step(i, v.get()),
        )
        enabled_cb.pack(side=tk.RIGHT, padx=(4, 0))

        # Individual Step Delay
        tk.Label(header, text="Delay(s):", font=("Segoe UI", 8),
                 bg=COLORS["bg_input"], fg=COLORS["text_dim"]).pack(side=tk.RIGHT, padx=(4, 0))
        delay_var = tk.StringVar(value=str(step.delay_after))
        delay_entry = tk.Entry(
            header, textvariable=delay_var, width=4,
            font=("Segoe UI", 8), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0, justify="center"
        )
        delay_entry.pack(side=tk.RIGHT, padx=(0, 2))
        delay_var.trace_add("write", lambda *a, i=index, v=delay_var: self._update_step_delay(i, v.get()))

        # Move / delete buttons
        btn_frame = tk.Frame(header, bg=COLORS["bg_input"])
        btn_frame.pack(side=tk.RIGHT, padx=(8, 0))

        # Direct position editing lets a step jump to any place in the workflow.
        # Workflow.move_step removes it from its old index and inserts it at the
        # requested index, shifting the intervening steps automatically.
        tk.Label(
            btn_frame, text="Move to", font=("Segoe UI", 8),
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
        ).pack(side=tk.LEFT, padx=(0, 2))
        position_var = tk.StringVar(value=str(index + 1))
        position_entry = tk.Entry(
            btn_frame, textvariable=position_var, width=3,
            font=("Segoe UI", 8), bg=COLORS["bg_dark"], fg=COLORS["text"],
            insertbackground=COLORS["text"], relief="flat", justify="center",
        )
        position_entry.pack(side=tk.LEFT, padx=(0, 3))
        position_entry.bind(
            "<Return>",
            lambda _event, i=index, v=position_var: self._move_step_to_position(i, v.get()),
        )
        tk.Button(
            btn_frame, text="Move", font=("Segoe UI", 8),
            bg=COLORS["bg_input"], fg=COLORS["cyan"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["cyan"],
            relief="flat", bd=0, padx=4,
            command=lambda i=index, v=position_var: self._move_step_to_position(i, v.get()),
        ).pack(side=tk.LEFT, padx=(0, 4))

        if index > 0:
            tk.Button(
                btn_frame, text="↑", font=("Segoe UI", 9),
                bg=COLORS["bg_input"], fg=COLORS["text_dim"],
                activebackground=COLORS["bg_hover"],
                relief="flat", bd=0, padx=4,
                command=lambda i=index: self._move_step(i, i - 1),
            ).pack(side=tk.LEFT)

        if index < len(self._active_workflow.steps) - 1:
            tk.Button(
                btn_frame, text="↓", font=("Segoe UI", 9),
                bg=COLORS["bg_input"], fg=COLORS["text_dim"],
                activebackground=COLORS["bg_hover"],
                relief="flat", bd=0, padx=4,
                command=lambda i=index: self._move_step(i, i + 1),
            ).pack(side=tk.LEFT)

        tk.Button(
            btn_frame, text="✕", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["red"],
            activebackground=COLORS["red_dim"],
            relief="flat", bd=0, padx=4,
            command=lambda i=index: self._remove_step(i),
        ).pack(side=tk.LEFT, padx=(4, 0))

        # AI Refine Button
        tk.Button(
            btn_frame, text="✨ AI", font=("Segoe UI", 8, "bold"),
            bg=COLORS["bg_input"], fg=COLORS["cyan"],
            activebackground=COLORS["bg_hover"], activeforeground=COLORS["cyan"],
            relief="flat", bd=0, padx=6,
            command=lambda i=index: self._ai_refine_prompt(i),
        ).pack(side=tk.LEFT, padx=(6, 0))

        # Prompt text area
        prompt_text = tk.Text(
            card, height=3, wrap=tk.WORD,
            bg=COLORS["bg_dark"], fg=COLORS["text"],
            font=("Cascadia Code", 9), relief="flat", bd=0,
            insertbackground=COLORS["text"],
            selectbackground=COLORS["accent"],
            padx=8, pady=4,
        )
        prompt_text.pack(fill=tk.X, padx=8, pady=(2, 8))
        prompt_text.insert("1.0", step.prompt)
        prompt_text.bind("<KeyRelease>",
                          lambda e, i=index, t=prompt_text: self._update_step_prompt(i, t))

        self._step_frames.append(card)

    def _update_step_name(self, index: int, name: str):
        if self._active_workflow and 0 <= index < len(self._active_workflow.steps):
            self._active_workflow.steps[index].name = name

    def _update_step_prompt(self, index: int, text_widget: tk.Text):
        if self._active_workflow and 0 <= index < len(self._active_workflow.steps):
            self._active_workflow.steps[index].prompt = text_widget.get("1.0", "end-1c")

    def _update_step_delay(self, index: int, value: str):
        if self._active_workflow and 0 <= index < len(self._active_workflow.steps):
            try:
                self._active_workflow.steps[index].delay_after = float(value)
            except ValueError:
                pass  # Ignore invalid input while typing

    def _toggle_step(self, index: int, enabled: bool):
        if self._active_workflow and 0 <= index < len(self._active_workflow.steps):
            self._active_workflow.steps[index].enabled = enabled

    def _move_step(self, from_idx: int, to_idx: int):
        workflow = self._active_workflow
        if not workflow:
            return

        engine = self.engines.get(workflow.name)
        if engine and engine.is_running:
            messagebox.showinfo("Workflow Running", "Stop or finish this workflow before reordering its steps.")
            return

        if not (0 <= from_idx < len(workflow.steps) and 0 <= to_idx < len(workflow.steps)):
            return
        if from_idx == to_idx:
            return

        workflow.move_step(from_idx, to_idx)
        # Keep generic step labels aligned with the visible workflow order while
        # preserving descriptive names such as "Review API contracts".
        for position, step in enumerate(workflow.steps, start=1):
            if re.fullmatch(r"Step\s+\d+", step.name.strip(), flags=re.IGNORECASE):
                step.name = f"Step {position}"
        self._render_steps()
        self._log(
            f"Moved '{workflow.steps[to_idx].name}' to position {to_idx + 1}.",
            "info",
        )
        # Reordering is an explicit edit action, so persist it immediately.
        self._save_current_workflow()

    def _move_step_to_position(self, from_idx: int, position: str):
        """Move a step to a one-based position in the current workflow."""
        if not self._active_workflow:
            return
        try:
            target_position = int(position.strip())
        except (AttributeError, ValueError):
            messagebox.showerror("Invalid Position", "Enter a whole-number step position.")
            return

        step_count = len(self._active_workflow.steps)
        if not 1 <= target_position <= step_count:
            messagebox.showerror(
                "Invalid Position",
                f"Choose a position from 1 to {step_count}.",
            )
            return

        self._move_step(from_idx, target_position - 1)

    def _remove_step(self, index: int):
        if self._active_workflow:
            step_name = self._active_workflow.steps[index].name
            if messagebox.askyesno("Remove Step", f"Remove '{step_name}'?"):
                self._active_workflow.remove_step(index)
                self._render_steps()

    def _add_step(self):
        if not self._active_workflow:
            messagebox.showinfo("Info", "Please select or create a workflow first.")
            return

        num = len(self._active_workflow.steps) + 1
        try:
            delay = float(self._delay_var.get())
        except ValueError:
            delay = 5.0

        new_step = WorkflowStep(
            name=f"Step {num}",
            prompt="Enter your prompt here...",
            delay_after=delay,
        )
        self._active_workflow.add_step(new_step)
        self._render_steps()

        # Scroll to bottom
        self.root.after(100, lambda: self._steps_canvas.yview_moveto(1.0))

    # ═══════════════════════════════════════════════════
    # WORKFLOW CRUD
    # ═══════════════════════════════════════════════════
    def _rename_workflow(self):
        """Rename the selected workflow and persist it under the new name."""
        workflow = self._active_workflow
        if not workflow:
            return

        old_name = workflow.name
        engine = self.engines.get(old_name)
        if engine and engine.is_running:
            messagebox.showinfo("Workflow Running", "Stop or finish this workflow before renaming it.")
            return
        if old_name in self._studio_connecting or old_name in self._studio_publishing:
            messagebox.showinfo("Workflow Busy", "Wait for the current Studio operation to finish before renaming this workflow.")
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Rename Workflow")
        dialog.geometry("420x180")
        dialog.configure(bg=COLORS["bg_card"])
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(
            dialog, text="New workflow name:", font=("Segoe UI", 10),
            bg=COLORS["bg_card"], fg=COLORS["text"],
        ).pack(padx=20, pady=(20, 4), anchor="w")
        name_var = tk.StringVar(value=old_name)
        name_entry = tk.Entry(
            dialog, textvariable=name_var, font=("Segoe UI", 11),
            bg=COLORS["bg_input"], fg=COLORS["text"],
            insertbackground=COLORS["text"], relief="flat",
        )
        name_entry.pack(fill=tk.X, padx=20, ipady=4)
        name_entry.focus_set()
        name_entry.selection_range(0, tk.END)

        def rename():
            new_name = name_var.get().strip()
            if not new_name:
                messagebox.showerror("Invalid Name", "Enter a workflow name.", parent=dialog)
                return
            if any(char in '<>:"/\\|?*' for char in new_name) or new_name.endswith("."):
                messagebox.showerror(
                    "Invalid Name",
                    'Workflow names cannot contain < > : " / \\ | ? * or end with a period.',
                    parent=dialog,
                )
                return
            if new_name == old_name:
                dialog.destroy()
                return

            collision = next(
                (name for name in self._all_workflows if name.casefold() == new_name.casefold() and name != old_name),
                None,
            )
            if collision:
                messagebox.showerror("Name Already Used", f"A workflow named '{collision}' already exists.", parent=dialog)
                return

            safe_name = new_name.lower().replace(" ", "_").replace("/", "_")
            new_path = Path(self.WORKFLOW_SAVE_DIR) / f"workflow_{safe_name}.json"
            old_path = Path(workflow.filepath).resolve() if workflow.filepath else None
            if new_path.exists() and (old_path is None or new_path.resolve() != old_path):
                messagebox.showerror(
                    "Workflow File Exists",
                    f"Cannot rename because this workflow file already exists:\n{new_path}",
                    parent=dialog,
                )
                return

            self._capture_workflow_target(old_name)
            target_settings = self._workflow_target_settings.pop(old_name, None)
            workflow.name = new_name
            try:
                new_saved_path = self.engine.save_workflow(workflow, self.WORKFLOW_SAVE_DIR)
            except Exception as exc:
                workflow.name = old_name
                if target_settings is not None:
                    self._workflow_target_settings[old_name] = target_settings
                messagebox.showerror("Rename Failed", f"Could not save the renamed workflow:\n{exc}", parent=dialog)
                return

            # The workflow object is shared with the editor; update every name-keyed
            # registry together so its target settings and bridge remain attached.
            self._all_workflows.pop(old_name, None)
            self._all_workflows[new_name] = workflow
            if target_settings is not None:
                self._workflow_target_settings[new_name] = target_settings

            is_builtin = old_name in self.engine.builtin_workflows
            if is_builtin:
                # Keep the renamed copy as a saved workflow and hide the original
                # built-in entry so it does not reappear beside the renamed copy.
                if old_name not in self.hidden_workflows:
                    self.hidden_workflows.append(old_name)
            else:
                self.hidden_workflows = [new_name if name == old_name else name for name in self.hidden_workflows]
            self.pinned_workflows = [new_name if name == old_name else name for name in self.pinned_workflows]

            bridge = self.bridges.pop(old_name, None)
            if bridge is not None:
                bridge.on_status_change = (
                    lambda status, detail, name=new_name:
                    self._on_workflow_bridge_status(name, status, detail)
                )
                self.bridges[new_name] = bridge

            renamed_engine = self.engines.pop(old_name, None)
            if renamed_engine is not None:
                renamed_engine.on_step_start = lambda i, step, name=new_name: self._on_step_start(i, step, name)
                renamed_engine.on_step_complete = lambda i, step, result, name=new_name: self._on_step_complete(i, step, result, name)
                renamed_engine.on_error = lambda i, step, error, name=new_name: self._on_step_error(i, step, error, name)
                renamed_engine.on_progress = lambda i, total, pct, name=new_name: self._on_progress(i, total, pct, name)
                renamed_engine.on_workflow_done = lambda wf, status, name=new_name: self._on_workflow_done(wf, status, name)
                renamed_engine.on_loop_wait = lambda remaining, name=new_name: self._on_loop_wait(remaining, name)
                renamed_engine.on_step_retry = lambda i, step, count, limit, result, name=new_name: self._on_step_retry(i, step, count, limit, result, name)
                renamed_engine.on_step_failure_recovery = lambda i, step, result, name=new_name: self._on_step_failure_recovery(i, step, result, name)
                self.engines[new_name] = renamed_engine

            self._destroy_workflow_overlay(old_name)
            self._overlay = None
            started_at = self._workflow_started_at.pop(old_name, None)
            if started_at is not None:
                self._workflow_started_at[new_name] = started_at
            workflow.filepath = new_saved_path

            # Remove the previous saved copy only when it belongs to the app's
            # workflow directory. Imported files outside that directory are kept.
            try:
                save_dir = Path(self.WORKFLOW_SAVE_DIR).resolve()
                if old_path and old_path != Path(new_saved_path).resolve() and old_path.parent == save_dir and old_path.is_file():
                    old_path.unlink()
            except OSError as exc:
                self._log(f"Renamed workflow saved, but the old file could not be removed: {exc}", "warning")

            self._wf_title_label.config(text=new_name)
            self._populate_workflow_list()
            self._update_ui_state()
            self._save_settings()
            self._log(f"Workflow renamed from '{old_name}' to '{new_name}'.", "success")
            if is_builtin:
                self._log(f"Original built-in '{old_name}' is hidden; the renamed copy is saved in workflows/.", "info")
            dialog.destroy()

        buttons = tk.Frame(dialog, bg=COLORS["bg_card"])
        buttons.pack(fill=tk.X, padx=20, pady=18)
        tk.Button(
            buttons, text="Cancel", font=("Segoe UI", 9),
            bg=COLORS["bg_input"], fg=COLORS["text_dim"],
            activebackground=COLORS["bg_hover"], relief="flat", bd=0,
            padx=14, pady=5, command=dialog.destroy,
        ).pack(side=tk.RIGHT)
        tk.Button(
            buttons, text="Rename", font=("Segoe UI", 9, "bold"),
            bg=COLORS["accent"], fg="#ffffff",
            activebackground=COLORS["accent_hover"], relief="flat", bd=0,
            padx=14, pady=5, command=rename,
        ).pack(side=tk.RIGHT, padx=(0, 8))
        dialog.bind("<Return>", lambda _event: rename())

    def _new_workflow(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("New Workflow")
        dialog.geometry("400x200")
        dialog.configure(bg=COLORS["bg_card"])
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="Workflow Name:", font=("Segoe UI", 10),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(padx=20, pady=(20, 4), anchor="w")
        name_var = tk.StringVar()
        name_entry = tk.Entry(dialog, textvariable=name_var, font=("Segoe UI", 11),
                               bg=COLORS["bg_input"], fg=COLORS["text"],
                               insertbackground=COLORS["text"], relief="flat")
        name_entry.pack(fill=tk.X, padx=20, ipady=4)
        name_entry.focus()

        tk.Label(dialog, text="Description:", font=("Segoe UI", 10),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(padx=20, pady=(12, 4), anchor="w")
        desc_var = tk.StringVar()
        desc_entry = tk.Entry(dialog, textvariable=desc_var, font=("Segoe UI", 10),
                               bg=COLORS["bg_input"], fg=COLORS["text"],
                               insertbackground=COLORS["text"], relief="flat")
        desc_entry.pack(fill=tk.X, padx=20, ipady=4)

        def create():
            name = name_var.get().strip()
            if not name:
                return
            wf = Workflow(name=name, description=desc_var.get().strip())
            self._all_workflows[name] = wf
            self._select_workflow(name)
            dialog.destroy()

        tk.Button(dialog, text="Create", font=("Segoe UI", 10, "bold"),
                   bg=COLORS["accent"], fg="#ffffff",
                   activebackground=COLORS["accent_hover"],
                   relief="flat", bd=0, padx=20, pady=6,
                   command=create).pack(pady=16)

        dialog.bind("<Return>", lambda e: create())

    def _apply_global_delay(self):
        """Bulk apply the global override to all individual steps of the active workflow"""
        if not self._active_workflow:
            return
        
        global_delay_str = self._global_delay_var.get().strip()
        if not global_delay_str:
            messagebox.showinfo("Info", "Enter a delay value first.")
            return

        try:
            g_delay = float(global_delay_str)
            for step in self._active_workflow.steps:
                step.delay_after = g_delay
            self._log(f"⚡ Applied global delay {g_delay}s to all steps in '{self._active_workflow.name}'.", "info")
            self._render_steps()
        except ValueError:
            messagebox.showerror("Error", "Invalid delay value.")

    def _save_current_workflow(self):
        if not self._active_workflow:
            return

        try:
            path = self.engine.save_workflow(self._active_workflow, self.WORKFLOW_SAVE_DIR)
            self._active_workflow.filepath = path
            self._log(f"Workflow saved to {path}", "success")
            return path
        except Exception as e:
            self._log(f"Failed to save workflow: {e}", "error")
            return None

    def _delete_workflow(self):
        if not self._active_workflow:
            return
        
        wf = self._active_workflow
        name = wf.name
        
        if not messagebox.askyesno("Delete Workflow", f"Delete '{name}'?"):
            return

        # Check if it's a builtin
        if name in self.engine.builtin_workflows:
            # If it's a builtin, we can't delete it from the app logic, 
            # but we can try to delete any user-saved version of it.
            fpath = wf.filepath
            if fpath and os.path.isfile(fpath):
                try:
                    os.remove(fpath)
                    self._log(f"Saved version of built-in workflow deleted: {fpath}", "info")
                except Exception:
                    pass
            
            if messagebox.askyesno("Hide Workflow", 
                                 f"'{name}' is a built-in workflow and cannot be deleted permanently.\n\nWould you like to hide it from the sidebar instead?"):
                self.hidden_workflows.append(name)
                self._active_workflow = None
                self._populate_workflow_list()
                self._save_settings()
            
            self._render_steps()
            return

        del self._all_workflows[name]
        self._active_workflow = None

        # Remove saved file
        fpath = wf.filepath
        if not fpath:
            # Fallback to generated name if not explicitly set
            safe_name = name.lower().replace(" ", "_").replace("/", "_")
            fpath = os.path.join(self.WORKFLOW_SAVE_DIR, f"workflow_{safe_name}.json")
            
        if fpath and os.path.isfile(fpath):
            try:
                os.remove(fpath)
                self._log(f"Workflow file deleted: {fpath}", "success")
            except Exception as e:
                self._log(f"Failed to delete file: {e}", "error")

        if self._all_workflows:
            first_name = list(self._all_workflows.keys())[0]
            self._select_workflow(first_name)
        else:
            self._wf_title_label.config(text="No workflows")
            self._wf_desc_label.config(text="")
            self._render_steps()

        self._populate_workflow_list()

    # ═══════════════════════════════════════════════════
    # VARIABLES EDITOR
    # ═══════════════════════════════════════════════════
    def _edit_variables(self):
        if not self._active_workflow:
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Workflow Variables")
        dialog.geometry("500x400")
        dialog.configure(bg=COLORS["bg_card"])
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="Template Variables", font=("Segoe UI", 12, "bold"),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(padx=20, pady=(16, 4), anchor="w")
        tk.Label(dialog, text="Use {variable_name} in your prompts. Set values below:",
                 font=("Segoe UI", 9), bg=COLORS["bg_card"], fg=COLORS["text_dim"]
                 ).pack(padx=20, pady=(0, 12), anchor="w")

        # Common variables
        common_vars = [
            ("project_path", self._project_var.get()),
            ("feature_name", ""),
            ("file_path", ""),
            ("bug_description", ""),
        ]

        entries = {}
        for var_name, default in common_vars:
            current = self._active_workflow.variables.get(var_name, default)
            row = tk.Frame(dialog, bg=COLORS["bg_card"])
            row.pack(fill=tk.X, padx=20, pady=3)
            tk.Label(row, text=f"{{{var_name}}}:", font=("Cascadia Code", 9),
                     bg=COLORS["bg_card"], fg=COLORS["cyan"], width=18, anchor="w"
                     ).pack(side=tk.LEFT)
            var = tk.StringVar(value=current)
            tk.Entry(row, textvariable=var, font=("Segoe UI", 9),
                     bg=COLORS["bg_input"], fg=COLORS["text"],
                     insertbackground=COLORS["text"], relief="flat"
                     ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
            entries[var_name] = var

        def save():
            for var_name, var in entries.items():
                val = var.get().strip()
                if val:
                    self._active_workflow.variables[var_name] = val
            dialog.destroy()
            self._log("Variables updated", "info")

        tk.Button(dialog, text="Save Variables", font=("Segoe UI", 10, "bold"),
                   bg=COLORS["accent"], fg="#ffffff",
                   activebackground=COLORS["accent_hover"],
                   relief="flat", bd=0, padx=20, pady=6,
                   command=save).pack(pady=20)

    # ═══════════════════════════════════════════════════
    # EXECUTION
    # ═══════════════════════════════════════════════════

    def _workflow_checkpoint_path(self) -> Path:
        return Path(self.WORKFLOW_SAVE_DIR) / "workflow_checkpoints.json"

    def _recover_media_manifest_checkpoint(self, engine, workflow, wf_name: str):
        """Recover a media step from the last manifest created by an older runner build.

        Media generation can legitimately run for many minutes.  The manifest is
        already written before each Gemini prompt, so it is a safe source of the
        unfinished step when the application was closed before the new sidecar
        checkpoint feature had a chance to run.
        """
        target = self._workflow_target_settings.get(wf_name, {})
        output = str(target.get("media_output") or "").strip()
        root = Path(output).expanduser() if output else default_output(wf_name)
        pointer = root / "latest.json"
        try:
            if not pointer.exists():
                return
            pointer_data = json.loads(pointer.read_text(encoding="utf-8"))
            run_name = pointer_data.get("run")
            if not isinstance(run_name, str) or Path(run_name).name != run_name:
                return
            manifest_path = root / run_name / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            pending = manifest.get("pending") or {}
            state = manifest.get("auto_step") or {}
            prompt = str(pending.get("prompt") or state.get("prompt") or "").strip()
            if not prompt:
                return
            matches = [
                index for index, step in enumerate(workflow.steps)
                if step.enabled and step.prompt.strip() == prompt
            ]
            if not matches:
                return
            # Several media workflows intentionally repeat an image prompt.
            # The number of response snapshots is the completed-prompt count,
            # so prefer that exact boundary instead of always choosing the
            # first duplicate (which would replay an already finished scene).
            response_count = len(manifest.get("responses") or [])
            index = next((candidate for candidate in matches if candidate == response_count), matches[-1])
            step = workflow.steps[index]
            if engine.save_resume_checkpoint(workflow, index, "manifest-recovered"):
                self._log(
                    f"Recovered media checkpoint from the last manifest: Step {index + 1} ({step.name}).",
                    "warning",
                )
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.debug("Media checkpoint recovery skipped for %s: %s", wf_name, exc)

    def _media_checkpoint_matches_step(self, workflow, wf_name: str, step_index: int) -> bool:
        """Ensure a restored workflow checkpoint belongs to the media run it will resume.

        ``latest.json`` is a convenience pointer and can be replaced by another
        media session while the workflow sidecar still points at an older step.
        Resuming that mismatched pair replays the wrong prompt forever and can
        never reach the final upload.  A pending/auto-step prompt is the strong
        identity check; manifests without one are accepted for backward
        compatibility because their last completed response is a valid boundary.
        """
        if not (0 <= step_index < len(workflow.steps)):
            return False
        target = self._workflow_target_settings.get(wf_name, {})
        output = str(target.get("media_output") or "").strip()
        root = Path(output).expanduser() if output else default_output(wf_name)
        pointer = root / "latest.json"
        try:
            if not pointer.is_file():
                return False
            pointer_data = json.loads(pointer.read_text(encoding="utf-8"))
            run_name = pointer_data.get("run")
            if not isinstance(run_name, str) or Path(run_name).name != run_name:
                return False
            manifest_path = root / run_name / "manifest.json"
            if not manifest_path.is_file():
                return False
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            state = manifest.get("pending") or manifest.get("auto_step") or {}
            prompt = str(state.get("prompt") or "").strip()
            step_prompt = workflow.steps[step_index].prompt.strip()
            if manifest.get("upload_saved"):
                # A crash can occur after Studio has saved the public video
                # but before the workflow engine records Step 26 complete.
                # Resume that upload step as an idempotent confirmation; do
                # not discard the checkpoint and adopt a different package.
                # Final export prompts are classified as video-generation by
                # infer_media_step, even though MediaWorkflow performs upload
                # as their terminal action. The saved manifest and exact prompt
                # signature are the authoritative evidence here.
                enabled_indexes = [
                    index for index, step in enumerate(workflow.steps) if step.enabled
                ]
                if not enabled_indexes or step_index != enabled_indexes[-1]:
                    return False
                return not prompt or prompt == step_prompt
            if not prompt:
                return True
            return prompt == step_prompt
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False

    def _get_engine(self, wf_name=None):
        if wf_name is None:
            if not self._active_workflow: return self.engine
            wf_name = self._active_workflow.name
        if wf_name not in self.engines:
            e = __import__("workflow_engine").WorkflowEngine()
            workflow = self._all_workflows.get(wf_name)
            restored = e.set_checkpoint_path(self._workflow_checkpoint_path(), workflow)
            if restored is None and workflow is not None:
                editor_key = self._normalize_editor_key(
                    self._workflow_target_settings.get(wf_name, {}).get("editor", "")
                )
                if editor_key in MEDIA_EDITORS:
                    self._recover_media_manifest_checkpoint(e, workflow, wf_name)
            e.on_step_start = lambda i, s, w=wf_name: self._on_step_start(i, s, w)
            e.on_step_complete = lambda i, s, r, w=wf_name: self._on_step_complete(i, s, r, w)
            e.on_error = lambda i, s, err, w=wf_name: self._on_step_error(i, s, err, w)
            e.on_progress = lambda i, tot, pct, w=wf_name: self._on_progress(i, tot, pct, w)
            e.on_workflow_done = lambda wf, status, w=wf_name: self._on_workflow_done(wf, status, w)
            e.on_loop_wait = lambda remaining, w=wf_name: self._on_loop_wait(remaining, w)
            e.on_step_retry = lambda i, s, rc, rl, res, w=wf_name: self._on_step_retry(i, s, rc, rl, res, w)
            e.on_step_failure_recovery = lambda i, s, res, w=wf_name: self._on_step_failure_recovery(i, s, res, w)
            e.on_auto_pause = lambda completed, w=wf_name: self._on_engine_auto_pause(completed, w)
            
            b = self._get_bridge(wf_name)
            e.send_prompt_fn = b.send_prompt
            self.engines[wf_name] = e
        return self.engines[wf_name]

    def _get_bridge(self, wf_name=None):
        if wf_name is None:
            if not self._active_workflow: return self.bridge
            wf_name = self._active_workflow.name
        if wf_name not in self.bridges:
            target = self._workflow_target_settings.get(wf_name, {})
            editor_key = self._normalize_editor_key(target.get("editor", self._default_editor_key))
            project_path = target.get("project_path", self._default_project_path)
            b = EditorBridge(
                project_path=project_path,
                editor=editor_key,
                browser_session_id=f"workflow:{wf_name}",
            )
            b.mode = self._normalize_mode(target.get("mode", self._default_mode))
            b.on_status_change = lambda status, detail, name=wf_name: self._on_workflow_bridge_status(name, status, detail)
            browser_url = self._studio_url_for_workflow(wf_name)
            b.configured_browser_url = browser_url if browser_url != STUDIO_HOME or target.get("browser_url") else ""
            self.bridges[wf_name] = b
        return self.bridges[wf_name]


    def _run_workflow(self):
        try:
            self._start_selected_workflow()
        except Exception as e:
            logger.exception("Workflow could not be started")
            self._log(f"❌ Workflow start failed: {type(e).__name__}: {e}", "error")
            self._status_var.set("Could not start workflow")
            if self._active_workflow:
                self._destroy_workflow_overlay(self._active_workflow.name)
            self._update_ui_state()
            messagebox.showerror("Workflow error", f"The workflow could not start:\n\n{e}")

    @staticmethod
    def _bind_workflow_project_target(bridge, workflow, editor_key, project_path):
        """Bind the selected workflow bridge and prompt variables to one target."""
        if editor_key == "google_ai_studio" or editor_key in MEDIA_EDITORS:
            bridge.project_path = Path.cwd()
            bridge.use_autopilot_context = False
            workflow.variables["project_path"] = "this workspace"
            return

        if project_path is None:
            raise ValueError("A local project folder is required for this editor.")
        resolved = Path(project_path).expanduser().resolve()
        bridge.project_path = resolved
        bridge_path = Path(bridge.project_path).expanduser().resolve()
        if bridge_path != resolved:
            raise RuntimeError(
                f"Workflow target mismatch: selected {resolved}, but its editor bridge is bound to {bridge_path}."
            )
        workflow.variables["project_path"] = str(resolved)

    def _configure_workflow_context(self, bridge, editor_key):
        """Keep each workflow submission limited to its authored step prompt."""
        bridge.use_autopilot_context = False
        if editor_key == "antigravity" and self._context_agent_var.get():
            self._context_agent_var.set(False)
            self._log(
                "Context Agent turned off for Antigravity workflow: each authored step will be sent by itself and awaited before the next step.",
                "warning",
            )

    def _start_selected_workflow(self):
        if not self._active_workflow:
            messagebox.showinfo("Info", "No workflow selected.")
            return

        if self._git_operation_active:
            self._log("Wait for the Git operation to finish before starting the workflow.", "warning")
            return

        if self._get_engine().is_running:
            messagebox.showinfo("Info", "A workflow is already running.")
            return

        wf_name = self._active_workflow.name
        engine = self._get_engine(wf_name)
        resume_step_index = engine.resume_step_index
        editor_key = self._get_selected_editor_key()
        bridge = self._get_bridge(wf_name)
        bridge.editor = editor_key
        if editor_key in MEDIA_EDITORS:
            if self._save_media_settings() is None:
                return
            if (editor_key == "gemini"
                    and any(s.enabled and infer_media_step(s.prompt) == "video" for s in self._active_workflow.steps)
                    and self._media_audience_var.get() not in ("made for kids", "not made for kids")):
                messagebox.showwarning("YouTube audience", "Set the audience once for this workflow before creating and uploading the video.")
                return
            try:
                self._configure_media_bridge(bridge, wf_name)
            except ValueError as exc:
                messagebox.showerror("Media settings", str(exc))
                return
            if resume_step_index is not None and not self._media_checkpoint_matches_step(
                self._active_workflow, wf_name, resume_step_index
            ):
                self._log(
                    "Media checkpoint does not match the latest media run; starting a fresh run "
                    "instead of replaying another cycle's unfinished prompt.",
                    "warning",
                )
                engine.reset_steps(self._active_workflow)
                resume_step_index = None
            self._mode_var.set("auto_interact")
        if editor_key == "google_ai_studio" and self._studio_target_busy(wf_name):
            return

        # AI Studio automation must have a verified DOM attachment before Run.
        # Do not silently open a second browser or start steps that cannot be sent.
        if editor_key == "google_ai_studio" and self._mode_var.get() == "auto_interact":
            issue = self._studio_unsaved_url_issue(wf_name)
            if not issue:
                try:
                    if not get_playwright_manager:
                        raise RuntimeError(f"The browser engine could not load. {_studio_import_error}")
                    pw = get_playwright_manager(bridge.browser_session_id)
                    if not pw.is_connected():
                        if not pw.connect_cdp(create_if_missing=False, url=bridge.configured_browser_url or None):
                            connection_error = pw.get_connection_error()
                            if connection_error:
                                raise RuntimeError(connection_error)
                    state = self._studio_chat_status(pw, bridge.configured_browser_url)
                    if state.get("wrong_target"):
                        issue = "Click Connect / Open Studio to open the URL saved for this workflow."
                    elif state.get("requires_login"):
                        issue = "Sign in to Google AI Studio in the connected browser, then try Run again."
                    elif not state.get("is_ai_studio"):
                        issue = "Click Connect / Open Studio to connect to this workflow's Studio URL."
                    elif not state.get("chat_ready"):
                        issue = self._studio_chat_readiness_issue(state)
                except Exception as exc:
                    issue = str(exc)

            if issue:
                self._log(f"Cannot start AI Studio workflow: {issue}", "error")
                self._status_var.set("AI Studio browser is not ready")
                messagebox.showwarning("AI Studio is not ready", issue)
                return

        selected_project_path = None
        if editor_key != "google_ai_studio" and editor_key not in MEDIA_EDITORS:
            try:
                configured_project_path = self._project_var.get().strip()
                if not configured_project_path:
                    raise ValueError("Choose a project folder for this workflow before starting it.")
                selected_project_path = Path(configured_project_path).expanduser().resolve()
                if not selected_project_path.is_dir():
                    raise ValueError(f"Project folder does not exist: {selected_project_path}")
            except (OSError, ValueError) as exc:
                self._log(f"Cannot start workflow: {exc}", "error")
                messagebox.showerror("Project folder is invalid", str(exc))
                return
            self._project_var.set(str(selected_project_path))

        # A workflow owns its own EditorBridge. Always bind the exact path and
        # mode selected in this workflow's controls before any prompt is sent.
        bridge.mode = self._normalize_mode(self._mode_var.get())
        self._bind_workflow_project_target(bridge, self._active_workflow, editor_key, selected_project_path)

        # Create Overlay (if enabled)
        old_overlay = self._overlays.pop(wf_name, None)
        if old_overlay is not None:
            old_overlay.destroy()
        self._overlay = None
        if self._enable_overlay_var.get():
            overlay = StepOverlay(self.root, lambda name=wf_name: self._stop_workflow(name))
            self._overlays[wf_name] = overlay
            self._overlay = overlay

        # Update bridge settings
        bridge.editor = editor_key
        self._refresh_step_var.set(False)
        bridge.refresh_before_step = False
        bridge.auto_rotate_model = self._auto_rotate_var.get()
        bridge.auto_republish_test = self._auto_republish_var.get()
        bridge.use_ocr_click = bool(self._use_ocr_var.get()) and self._ocr_click_supported()
        # Multi-step workflows submit the authored step verbatim and wait for
        # its response before advancing. Do not prepend README/Git context.
        self._configure_workflow_context(bridge, editor_key)
        engine.auto_retry_failed_steps = editor_key not in ("google_ai_studio", "antigravity", *MEDIA_EDITORS)
        engine.retry_failed_step_fn = None
        engine.retry_delay_fn = None
        last_media_step = next((s for s in reversed(self._active_workflow.steps) if s.enabled), None)
        if editor_key in MEDIA_EDITORS:
            def media_retry_policy(_index, _step, error):
                """Keep media production alive through provider/browser transients.

                Gemini image/video generations can take longer than a browser
                wait and can expose a stale quota banner while the fallback is
                switching.  Those are safe to retry against the same pending
                manifest.  Stop only for an explicit cancellation, a mismatched
                pending prompt, or a confirmed upload (which must never duplicate).
                """
                text = str(error or "").casefold()
                terminal = (
                    "workflow cancelled",
                    "media workflow cancelled",
                    "previous media step is unresolved",
                    "previous gemini prompt is unresolved",
                    "gemini chat collision",
                    "different media urls",
                    "upload already started and was saved",
                    "one-time channel verification",
                    "custom thumbnail",
                    "verify your channel",
                    "enter a full https://",
                    "choose the video's audience",
                )
                if any(marker in text for marker in terminal):
                    return False
                # Quota banners and Playwright transport stalls are expected
                # to last minutes, not three seconds.  Keep the exact step
                # pending and check the live page again rather than stopping
                # the workflow.  Media upload itself is idempotent, so this
                # cannot create a duplicate after a confirmed save.
                persistent = (
                    "quota",
                    "resource exhausted",
                    "rate limit",
                    "usage limit",
                    "limit reached",
                    "helium",
                    "playwright browser operation did not return",
                    "worker queue stayed busy",
                    "browser operation",
                    "timed out",
                    "no gemini response",
                )
                if any(marker in text for marker in persistent):
                    return True
                return _step.retry_count < 3

            engine.retry_failed_step_fn = media_retry_policy

            def media_retry_delay(_index, _step, error):
                text = str(error or "").casefold()
                if any(marker in text for marker in (
                    "quota", "resource exhausted", "rate limit", "usage limit",
                    "limit reached", "helium", "worker queue stayed busy",
                )):
                    return 180.0
                if "playwright" in text or "browser operation" in text or "timed out" in text:
                    return 30.0
                return 5.0

            engine.retry_delay_fn = media_retry_delay

            def execute_media_step_once(step, prompt, *, _bridge=bridge):
                """Execute one media step and preserve the user's repeat choice.

                ``WorkflowEngine`` resets the step history and calls the media
                bridge's ``begin(resume=False)`` before the next cycle.  The
                previous wrapper disabled ``loop_mode`` as soon as Step 26
                uploaded, so a checked Repeat workflow could never start the
                next production run.
                """
                return _bridge.execute_media_step(step, prompt, final=step is last_media_step)

            engine.step_execute_fn = execute_media_step_once
        else:
            engine.step_execute_fn = None
        engine.on_repeat_start = bridge._media_workflow.begin if editor_key in MEDIA_EDITORS else None
        if editor_key == "google_ai_studio":
            self._log("AI Studio uses DOM-only input and completion checks; page errors stop the step without OCR or blind retries.", "info")
        elif editor_key == "antigravity":
            self._log("Antigravity is focused and the iCampus_Website project/chat is verified before each prompt. Each step waits for its reply; failed steps are not auto-retried.", "info")
            self._log("Antigravity completion uses the live stop control and response state; Auto OCR Click is not used.", "info")

        if editor_key == "google_ai_studio":
            # Google AI Studio is cloud/browser-based; never scan local project files.
            bridge.use_autopilot_context = False

        self._capture_workflow_target(wf_name)

        if resume_step_index is not None:
            self._log(
                f"▶ Resuming workflow at Step {resume_step_index + 1}: {self._active_workflow.steps[resume_step_index].name}",
                "warning",
            )
        else:
            self._log(f"▶ Starting workflow: {self._active_workflow.name}", "info")
        self._log(f"  Editor: {bridge.editor_display_name}  |  Mode: {bridge.mode}", "dim")

        # Wire up the correct send function based on mode
        if editor_key in MEDIA_EDITORS:
            engine.send_and_wait_fn = None
            engine.send_prompt_fn = None
            self._log("Media workflow waits for each action. Uploads are saved publicly.", "info")
        elif bridge.mode == "auto_interact":
            if bridge.editor == "clipboard":
                # Special Case: Clipboard target + Auto-Interaction = Internal AI
                if not self.chatbot.is_ready:
                    messagebox.showerror("Error", "The AI assistant is not ready. Check the selected provider and its API key in Settings.")
                    self._destroy_workflow_overlay(wf_name)
                    self._status_var.set("Ready")
                    self._update_ui_state()
                    return
                
                engine.send_and_wait_fn = self.chatbot.send_message_blocking
                engine.send_prompt_fn = None
                self._log("  🤖 Smart Routing: sending prompt directly to Internal AI (Pollinations)", "info")
                if not self._chat_panel_visible:
                    self._toggle_chat_panel()
            else:
                # Standard Case: External Editor + Auto-Interaction
                if editor_key == "google_ai_studio" and get_playwright_manager:
                    self._log("  🟢 Playwright DOM Engine Active: connected AI Studio chat verified before Run", "success")

                engine.send_and_wait_fn = lambda p, c="", wf=self._active_workflow.name: self._send_external_with_logging(p, c, wf_name=wf)
                engine.send_prompt_fn = None
                self._log(f"  🤖 Smart Routing: will type into {bridge.editor_display_name} + wait for completion", "info")
        else:
            engine.send_and_wait_fn = None
            engine.send_prompt_fn = bridge.send_prompt
            

        # Keep Run available so another workflow can start while this one is active.
        self._update_ui_state()
        self._status_var.set(f"Running: {self._active_workflow.name}")
        global_delay = None
        if self._global_delay_var.get().strip():
            try:
                global_delay = float(self._global_delay_var.get().strip())
            except ValueError:
                pass

        if bridge.mode == "auto_interact" and global_delay is not None and global_delay > 10.0:
            self._log(f"⚡ Smart Auto-Interact: AI completion is detected from the editor state. Bypassing the {global_delay}s blind delay.", "info")
            global_delay = 0.0
            self._global_delay_var.set("0")
            self._save_settings()

        # Set global delay override in engine instead of mutating steps
        engine.global_delay_override = global_delay
        
        self._render_steps()

        # Update loop and stop settings
        engine.loop_mode = self._loop_var.get()
        engine._steps_since_last_stop = 0
        try:
            mins = float(self._loop_interval_var.get())
            engine.loop_interval = max(0.1, mins * 60.0)
        except ValueError:
            engine.loop_interval = 120.0

        try:
            stop_val = int(self._stop_every_x_var.get().strip())
            engine.stop_every_x = max(0, stop_val)
        except ValueError:
            engine.stop_every_x = 0
            self._stop_every_x_var.set("0")
            self._log("Invalid checkpoint value; automatic pause is disabled (use 0 or a positive whole number).", "warning")

        if engine.loop_mode:
            self._log(
                "Timed repeat is separate from Auto-Interact: every step still waits for its response; "
                "the interval starts only after the full workflow succeeds.",
                "info",
            )
        if editor_key == "antigravity" and engine.stop_every_x > 0:
            self._log(
                f"Checkpoint enabled: pause after {engine.stop_every_x} successful steps; "
                "Resume continues at the next step.",
                "info",
            )

        # Start!
        bridge.reset_cancel_wait()
        if hasattr(bridge, "begin_workflow"):
            bridge.begin_workflow(resume=resume_step_index is not None)
        self._workflow_started_at[wf_name] = time.monotonic()
        engine.start(self._active_workflow)
        self._capture_workflow_target(self._active_workflow.name)
        self._save_settings()
        self._update_ui_state()
        self._populate_workflow_list()

    def _pause_resume(self):
        if self._get_engine().is_paused:
            self._get_engine().resume()
            self._pause_btn.config(text="⏸ Pause")
            self._status_var.set("Running...")
            self._log("▶ Resumed", "info")
        else:
            self._get_engine().pause()
            self._pause_btn.config(text="▶ Resume")
            self._status_var.set("Paused")
            self._log("⏸ Paused", "warning")

    def _stop_workflow(self, wf_name=None):
        if wf_name is None:
            wf_name = self._active_workflow.name if self._active_workflow else None
        if not wf_name:
            return
        engine = self._get_engine(wf_name)
        if not engine.is_running:
            return
        engine.cancel()
        self._get_bridge(wf_name).cancel_wait()
        if wf_name == (self._active_workflow.name if self._active_workflow else None):
            self._stop_btn.config(text="⏹ Stopping…", state="disabled")
        self._log(f"⏹ Cancelling workflow '{wf_name}'...", "warning")

    def _destroy_workflow_overlay(self, wf_name):
        overlay = self._overlays.pop(wf_name, None)
        if overlay is not None:
            try:
                overlay.destroy()
            except Exception:
                pass
        if self._active_workflow and self._active_workflow.name == wf_name:
            self._overlay = None

    # ═══════════════════════════════════════════════════
    # ENGINE CALLBACKS (called from background thread)
    # ═══════════════════════════════════════════════════
    def _send_external_with_logging(self, prompt: str, context: str = "", wf_name: str = None) -> str:
        """Helper to send prompt to external editor AND log it in internal chatbot history"""
        # Log to chatbot so the UI panel stays in sync as a 'summary' of conversation
        display_prompt = prompt
        if context:
            display_prompt = f"[Context: {context}]\n\n{prompt}"
        
        self.chatbot.add_history("user", prompt) # Keep it simple in history
        self.root.after(0, self._append_chat, f"↗ Sending to {self._get_bridge(wf_name).editor_display_name}: {prompt}\n", "system")
        
        # Do the actual interaction
        result = self._get_bridge(wf_name).send_and_wait(prompt)
        
        # Log the completion too
        self.chatbot.add_history("assistant", f"[Prompt executed in {self._get_bridge(wf_name).editor_display_name}]")
        return result

    def _on_workflow_done(self, workflow, status, wf_name=None):
        """Called when a workflow run completes"""
        is_active = not wf_name or (self._active_workflow and self._active_workflow.name == wf_name)
        display_name = wf_name or workflow.name
        started = self._workflow_started_at.get(display_name)
        elapsed = max(0.0, time.monotonic() - started) if started is not None else None
        elapsed_text = f" in {self._format_elapsed(elapsed)}" if elapsed is not None else ""
        if status == "looping":
            if is_active:
                self.root.after(0, self._render_steps)
                self.root.after(0, self._update_ui_state)
            self.root.after(0, self._populate_workflow_list)
            self.root.after(0, self._log, f"Workflow '{display_name}' cycle completed{elapsed_text}; waiting for its next loop.", "info")
            self._workflow_started_at[display_name] = time.monotonic()
            return

        self._workflow_started_at.pop(display_name, None)

        if is_active:
            self.root.after(0, self._render_steps)
            self.root.after(100, self._update_ui_state)
        if wf_name:
            self.root.after(0, self._destroy_workflow_overlay, wf_name)
        self.root.after(0, self._populate_workflow_list)
        log_status = "success" if status == "completed" else ("error" if status == "failed" or status.startswith("error") else "warning")
        self.root.after(0, self._log, f"Workflow '{display_name}' {status}{elapsed_text}.", log_status)
        
        if status == "completed":
            self.root.after(0, lambda: self._append_chat(f"🏁 Workflow '{workflow.name}' completed successfully!\n\n", "system"))
            bridge = self._get_bridge(wf_name)
            if bridge.editor == "google_ai_studio" and bridge.auto_republish_test:
                self.root.after(1000, lambda name=wf_name: self._on_manual_republish(name))
            # Continuous Auto-Pilot Logic
            if is_active and self._auto_pilot_var.get():
                self.root.after(1500, self._on_autopilot_next)
        elif status == "cancelled":
            self.root.after(0, lambda: self._append_chat(f"⏹️ Workflow '{workflow.name}' was cancelled.\n\n", "system"))
        elif status == "failed" or status.startswith("error"):
            self.root.after(0, lambda: self._append_chat(f"❌ Workflow '{workflow.name}' failed: {status}\n\n", "error"))

    def _on_autopilot_next(self):
        """Auto-Pilot: Suggest and execute next step"""
        self._append_chat("🔄 Auto-Pilot: Thinking about the next step...\n", "system")
        # Ask AI for next step
        self._ai_generate_workflow("Suggest the next logical development step based on my project context. RETURN STEPS ONLY.")

    def _on_step_start(self, index, step, wf_name=None):
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name):
            self.root.after(0, self._log, f"[{wf_name}] ⏳ Step {index + 1}: {step.name}", "step")
            return
        self.root.after(0, self._ui_step_start, index, step.name)

    def _ui_step_start(self, index: int, name: str):
        self._log(f"⏳ Step {index + 1}: {name}", "step")
        wf_name = self._active_workflow.name if self._active_workflow else None
        self._overlay = self._overlays.get(wf_name)
        if self._overlay is not None:
            steps_count = len(self._active_workflow.steps)
            self._overlay.update_status(f"Step {index + 1}/{steps_count}: {name}")
        self._render_steps()

    def _on_editor_change(self, event=None):
        editor_key = self._get_selected_editor_key()
        previous_editor = self.bridge.editor
        if event is not None and previous_editor != editor_key and hasattr(self, "_studio_url_var"):
            target = self._workflow_target_settings.get(
                self._active_workflow.name, {}
            ) if self._active_workflow else {}
            if editor_key in MEDIA_EDITORS:
                # Keep each workflow's saved media targets when the editor
                # dropdown changes.  The old code replaced them with the
                # service home page, silently discarding the Gemini chat ID
                # and YouTube channel ID on the next settings save.
                if editor_key == "gemini":
                    candidate = str(target.get("browser_url") or "").strip()
                    try:
                        candidate = media_url(candidate, "gemini")
                    except (ValueError, TypeError):
                        candidate = GEMINI_HOME
                    self._studio_url_var.set(candidate)
                    youtube = str(target.get("youtube_url") or YOUTUBE_HOME).strip()
                    try:
                        youtube = media_url(youtube, "youtube")
                    except (ValueError, TypeError):
                        youtube = YOUTUBE_HOME
                    self._media_youtube_var.set(youtube)
                else:
                    candidate = str(target.get("youtube_url") or "").strip()
                    try:
                        candidate = media_url(candidate, "youtube")
                    except (ValueError, TypeError):
                        candidate = YOUTUBE_HOME
                    self._studio_url_var.set(candidate)
                    self._media_youtube_var.set(candidate)
            elif editor_key == "google_ai_studio":
                try:
                    normalize_ai_studio_url(self._studio_url_var.get())
                except (ValueError, TypeError):
                    self._studio_url_var.set(STUDIO_HOME)
        self.bridge.editor = editor_key
        # Keep the workflow-scoped bridge used by the browser monitor and engine
        # in sync with the visible editor selection. The legacy bridge alone is
        # not the instance that Google AI Studio workflows use.
        if self._active_workflow:
            wf_name = self._active_workflow.name
            engine = self.engines.get(wf_name)
            if not (engine and engine.is_running):
                active_bridge = self._get_bridge(wf_name)
                active_bridge.editor = editor_key
                active_bridge.mode = self._mode_var.get()
        display_name = self.bridge.editor_display_name
        
        # Update Status Bar
        icon = EditorBridge.EDITORS.get(editor_key, {}).get("icon", "⚡")
        self._editor_status.config(text=f"{icon} {display_name}")
        self._status_var.set(f"Editor: {display_name} | Mode: {self.bridge.mode}")
        self._log(f"Editor switched to {display_name}", "info")
        
        # Update Project UI Labels and Mode
        self._update_project_ui_labels()
        
        # If AI Studio is selected, default mode should be auto_interact (or terminal/browser)
        if editor_key == "google_ai_studio" or editor_key in MEDIA_EDITORS:
            if self._mode_var.get() != "auto_interact":
                self._mode_var.set("auto_interact")
                self._on_mode_change()
        self._update_workflow_option_availability()
        self._update_ui_state()
        self._save_settings()
        if event is not None:
            self._render_steps()

    def _on_refresh_step_toggle(self):
        # Keep legacy settings compatible, but never reload the Studio chat
        # between prompts. Refreshing loses UI state and does not fix page errors.
        self.bridge.refresh_before_step = False
        self._log("AI Studio refresh between workflow steps is disabled.", "info")
        self._save_settings()

    def _on_auto_rotate_toggle(self):
        enabled = self._auto_rotate_var.get()
        self.bridge.auto_rotate_model = enabled
        self._log(f"Auto-rotate model on quota: {'enabled' if enabled else 'disabled'}", "info")
        self._save_settings()

    def _on_auto_republish_toggle(self):
        enabled = self._auto_republish_var.get()
        self.bridge.auto_republish_test = enabled
        self._log(f"Auto-publish on workflow completion: {'enabled' if enabled else 'disabled'}", "info")
        self._save_settings()

    def _on_manual_republish(self, wf_name=None):
        """Publish or republish the selected Google AI Studio app."""
        manual = wf_name is None
        wf_name = wf_name or (self._active_workflow.name if self._active_workflow else "")
        if not wf_name or self._studio_target_busy(wf_name):
            return
        bridge = self._get_bridge(wf_name)
        if bridge.editor != "google_ai_studio":
            self._log("Select a Google AI Studio workflow before publishing.", "warning")
            return
        if manual:
            issue = self._studio_unsaved_url_issue(wf_name)
            if issue:
                messagebox.showwarning("Studio URL changed", issue)
                return

        self._studio_publishing.add(wf_name)
        self._update_studio_target_controls()
        self._log(f"[{wf_name}] Publishing or republishing the Google AI Studio app...", "info")

        def finish(success):
            self._studio_publishing.discard(wf_name)
            self._update_studio_target_controls()
            if success:
                self._log(f"[{wf_name}] Publish/republish completed.", "success")
            else:
                self._log(f"[{wf_name}] Publish/republish did not confirm deployment.", "warning")

        def _task():
            success = False
            try:
                success = bridge.republish_and_test_ai_studio()
            finally:
                self.root.after(0, finish, success)

        threading.Thread(target=_task, daemon=True).start()

    def _studio_target_busy(self, wf_name: str) -> bool:
        engine = self.engines.get(wf_name)
        return (
            wf_name in self._studio_connecting
            or wf_name in self._studio_publishing
            or bool(engine and engine.is_running)
        )

    def _studio_unsaved_url_issue(self, wf_name: str) -> str:
        if self._studio_url_var.get().strip() != self._studio_url_for_workflow(wf_name):
            return "Click Connect / Open Studio to save and open the edited URL first."
        return ""

    def _update_studio_target_controls(self):
        wf_name = self._active_workflow.name if self._active_workflow else ""
        state = "disabled" if not wf_name or self._studio_target_busy(wf_name) else "normal"
        for widget in (self._studio_url_entry, self._save_studio_url_btn, self._open_url_btn, self._republish_btn):
            widget.config(state=state)
        self._run_btn.config(state=state)

    def _update_project_ui_labels(self):
        """Update the Project Path / Cloud Target controls based on editor type"""
        editor_key = self._get_selected_editor_key()
        
        self._media_frame.pack_forget()
        self._studio_url_label.config(text="Studio URL")
        if editor_key in MEDIA_EDITORS:
            for widget in (self._project_label, self._project_entry, self._browse_btn,
                           self._github_row, self._republish_btn, self._browser_usage_label,
                           self._refresh_step_cb, self._auto_rotate_cb, self._auto_republish_cb):
                widget.pack_forget()
            self._stop_connection_monitor()
            self._studio_url_label.config(text="Gemini URL" if editor_key == "gemini" else "YouTube Studio URL")
            self._studio_url_row.pack(fill=tk.X, padx=10, pady=(4, 1), before=self._editor_options_row)
            self._media_frame.pack(fill=tk.X, padx=10, pady=3, before=self._editor_options_row)
            if editor_key == "gemini":
                self._media_youtube_row.pack(fill=tk.X, before=self._media_options_row)
                self._media_model_frame.pack_forget()
            else:
                self._media_youtube_row.pack_forget()
                self._media_model_frame.pack_forget()
            # Media workflows connect themselves on the worker immediately
            # before each step; no separate action button is required.
            self._open_url_btn.pack_forget()
            self._use_ocr_cb.pack_forget()
        elif editor_key == "google_ai_studio":
            # For Google AI Studio: Cloud-based web editor, NO local folder input needed or checked
            if hasattr(self, "_project_label"):
                self._project_label.pack_forget()
            if hasattr(self, "_project_entry"):
                self._project_entry.pack_forget()
            if hasattr(self, "_browse_btn"):
                self._browse_btn.pack_forget()
            if hasattr(self, "_github_row"):
                self._github_row.pack_forget()
            
            self._studio_url_row.pack(fill=tk.X, padx=10, pady=(4, 1), before=self._editor_options_row)
            if hasattr(self, "_open_url_btn"):
                self._open_url_btn.config(text="🌐 Connect / Open Studio", fg=COLORS["cyan"])
                self._open_url_btn.pack(side=tk.LEFT, padx=(0, 6))
            if hasattr(self, "_republish_btn"):
                self._republish_btn.pack(side=tk.LEFT, padx=(0, 6))
            if hasattr(self, "_browser_usage_label"):
                self._browser_usage_label.pack(side=tk.RIGHT, padx=(6, 8), fill=tk.X, expand=True)
            
            # Model fallback and optional auto-publish controls are relevant to Studio.
            if hasattr(self, "_refresh_step_cb"):
                self._refresh_step_cb.pack_forget()
            if hasattr(self, "_auto_rotate_cb"):
                self._auto_rotate_cb.pack(side=tk.LEFT, padx=(0, 8))
            if hasattr(self, "_auto_republish_cb"):
                self._auto_republish_cb.pack(side=tk.LEFT, padx=(0, 8))
            if hasattr(self, "_use_ocr_cb"):
                self._use_ocr_cb.pack_forget()

            self._update_studio_target_controls()
            self._start_connection_monitor()
        else:
            self._stop_connection_monitor()
            self._studio_url_row.pack_forget()
            if hasattr(self, "_open_url_btn"):
                self._open_url_btn.pack_forget()
            if hasattr(self, "_republish_btn"):
                self._republish_btn.pack_forget()
            if hasattr(self, "_browser_usage_label"):
                self._browser_usage_label.pack_forget()
            if hasattr(self, "_refresh_step_cb"):
                self._refresh_step_cb.pack_forget()
            if hasattr(self, "_auto_rotate_cb"):
                self._auto_rotate_cb.pack_forget()
            if hasattr(self, "_auto_republish_cb"):
                self._auto_republish_cb.pack_forget()
            if hasattr(self, "_use_ocr_cb"):
                self._use_ocr_cb.pack(side=tk.RIGHT, padx=(4, 0))
            
            # Re-pack local folder controls inside target frame
            if hasattr(self, "_project_label"):
                self._project_label.config(text="📁 Project:")
                self._project_label.pack(side=tk.LEFT, padx=(0, 4))
            if hasattr(self, "_project_entry"):
                self._project_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6), ipady=3)
            if hasattr(self, "_browse_btn"):
                self._browse_btn.pack(side=tk.LEFT, padx=(0, 4))
            if hasattr(self, "_github_row"):
                self._github_row.pack(fill=tk.X, padx=12, pady=(0, 4), before=self._progress_frame)
                self._refresh_github_remote_url()

        self._update_git_controls()

    def _update_git_controls(self):
        if not hasattr(self, "_git_pull_btn"):
            return
        wf_name = self._active_workflow.name if self._active_workflow else ""
        engine = self.engines.get(wf_name)
        project_path = Path(self._project_var.get().strip()).expanduser()
        project_exists = project_path.is_dir()
        unavailable = (
            not wf_name
            or self._get_selected_editor_key() in ("google_ai_studio", *MEDIA_EDITORS)
            or self._git_operation_active
            or bool(engine and engine.is_running)
            or not project_exists
        )
        state = "disabled" if unavailable else "normal"
        self._git_pull_btn.config(state=state)
        self._git_push_btn.config(state=state)
        self._github_url_entry.config(state="disabled" if self._git_operation_active else "normal")

    def _start_connection_monitor(self):
        """Start polling the bridge's connection state."""
        self._stop_connection_monitor()
        self._connection_monitor_active = True
        self._check_connection_loop()

    def _stop_connection_monitor(self):
        """Stop polling the bridge's connection state."""
        self._connection_monitor_active = False
        self._connection_monitor_generation += 1
        if hasattr(self, "_connection_monitor_id") and self._connection_monitor_id:
            self.root.after_cancel(self._connection_monitor_id)
            self._connection_monitor_id = None

    def _schedule_next_connection_check(self):
        if self._connection_monitor_active and not self._connection_monitor_id:
            engine = self._get_engine()
            interval_ms = 12000 if engine and engine.is_running else 3000
            self._connection_monitor_id = self.root.after(interval_ms, self._check_connection_loop)

    def _check_connection_loop(self):
        """Check if target browser is connected, using a background thread to avoid freezing the GUI."""
        if not self._connection_monitor_active:
            return
        self._connection_monitor_id = None
        bridge = self._get_bridge()
        workflow_name = self._active_workflow.name if self._active_workflow else ""
        editor_key = self._get_selected_editor_key()
        if workflow_name in self._studio_connecting:
            self._schedule_next_connection_check()
            return
        target_url = bridge.configured_browser_url
        generation = self._connection_monitor_generation

        def finish(connected, state):
            if generation != self._connection_monitor_generation:
                return
            self._update_connection_status(connected, state, workflow_name, editor_key)
            self._schedule_next_connection_check()

        def _bg_check():
            state = {"connected": False}
            dom_attached = False
            try:
                if editor_key == "google_ai_studio" and get_playwright_manager:
                    pw = get_playwright_manager(bridge.browser_session_id)
                    dom_attached = pw.is_connected()
                    if not dom_attached:
                        # Adopt an already-open AI Studio tab from a CDP-enabled
                        # browser. Passive detection must not open another window.
                        dom_attached = pw.connect_cdp(create_if_missing=False, url=target_url or None)
                    if dom_attached:
                        state = self._studio_chat_status(pw, target_url)
            except Exception as exc:
                logger.debug("Studio connection monitor failed: %s", exc)
            self.root.after(0, finish, dom_attached, state)
        
        thread = threading.Thread(target=_bg_check, daemon=True)
        thread.start()

    @staticmethod
    def _studio_chat_status(pw, target_url):
        state = pw.get_chat_status()
        state["wrong_target"] = bool(
            target_url and state.get("is_ai_studio") and not state.get("requires_login")
            and not pw.matches_target(target_url, state.get("url", ""))
        )
        return state

    @staticmethod
    def _studio_chat_readiness_issue(state):
        """Explain why a detected Studio composer cannot accept a workflow prompt."""
        state = state or {}
        if state.get("composer_present"):
            if state.get("composer_blocker") == "environment_variables":
                return (
                    "Google AI Studio Build chat is open, but its prompt box is disabled by the "
                    "environment-variable dialog. Close or complete that dialog, then try Run again."
                )
            return (
                "Google AI Studio Build chat is open, but its prompt box is disabled. "
                "Resolve the blocking Studio dialog, then try Run again."
            )
        return "Open the Build chat in the connected Studio tab and wait for the prompt box, then try Run again."

    def _update_connection_status(self, is_connected: bool, browser_state=None, workflow_name=None, editor_key=None):
        """Update the connection button text/color on the main thread."""
        # A slow check for a previously selected workflow must not overwrite the
        # status for the workflow currently shown in the editor.
        selected_name = self._active_workflow.name if self._active_workflow else ""
        if workflow_name is not None and selected_name != workflow_name:
            return
        if editor_key is not None and self._get_selected_editor_key() != editor_key:
            return
        if self._get_selected_editor_key() == "google_ai_studio":
            state = browser_state or {}
            if selected_name in self._studio_connecting:
                return
            bridge = self._get_bridge()
            if not is_connected:
                self._open_url_btn.config(fg=COLORS["cyan"])
                self._browser_usage_var.set("Studio disconnected · see Execution Log for connection errors")
                return

            if not state.get("connected"):
                self._open_url_btn.config(fg=COLORS["yellow"])
                self._browser_usage_var.set("Browser attached · checking Studio")
                return

            if state.get("requires_login"):
                self._open_url_btn.config(fg=COLORS["yellow"])
                self._browser_usage_var.set("Sign in to Google AI Studio in the connected browser")
                return
            if state.get("wrong_target") or not state.get("is_ai_studio"):
                self._open_url_btn.config(fg=COLORS["red"])
                self._browser_usage_var.set("Click Connect / Open Studio to open the saved URL")
                return
            if not state.get("chat_ready"):
                self._open_url_btn.config(fg=COLORS["yellow"])
                if state.get("composer_present"):
                    if state.get("composer_blocker") == "environment_variables":
                        self._browser_usage_var.set("Studio Build chat blocked by environment-variable dialog")
                    else:
                        self._browser_usage_var.set("Studio Build chat open · prompt box disabled")
                else:
                    self._browser_usage_var.set("AI Studio connected · waiting for Build chat")
                return

            self._open_url_btn.config(fg=COLORS["green"])
            model = state.get("model") or bridge._ai_studio_current_model or "unknown"
            usage = state.get("usage_text") or "This Studio view does not expose a live quota counter"
            if state.get("usage_remaining") is not None:
                usage = f"Visible requests remaining: {state['usage_remaining']} · {usage}"
            submitted = max(state.get("submitted", 0), bridge._ai_studio_prompt_count)
            switches = max(state.get("quota_switches", 0), bridge._ai_studio_quota_switch_count)
            counts = f"steps {submitted} · switches {switches}"
            self._browser_usage_var.set(f"Model: {model} | {counts} | {usage}")

    def _open_project_url(self):
        """Save the visible URL and open it in this workflow's browser session."""
        if self._get_selected_editor_key() in MEDIA_EDITORS:
            self._open_media("gemini" if self._get_selected_editor_key() == "gemini" else "youtube")
            return
        url = self._save_studio_url(for_connect=True)
        if url is None:
            return

        wf_name = self._active_workflow.name
        session_id = self._get_bridge(wf_name).browser_session_id
        self._studio_connecting.add(wf_name)
        self._update_studio_target_controls()
        self._browser_usage_var.set("Connecting to Studio…")
        self._log(f"[{wf_name}] Opening Studio at {url}", "info")
        self._start_connection_monitor()

        def finish(state, error):
            self._studio_connecting.discard(wf_name)
            self._update_studio_target_controls()
            if error:
                self._log_studio_connection_failure(wf_name, error)
                self._update_connection_status(False, None, wf_name, "google_ai_studio")
                return
            if state.get("sign_in_opened"):
                self._stop_connection_monitor()
                self._update_connection_status(False, None, wf_name, "google_ai_studio")
                self._browser_usage_var.set("Sign in once in the persistent Chrome profile, then click Connect / Open Studio")
                self._log(
                    f"[{wf_name}] Google sign-in opened in the persistent Auto-Prompt Chrome profile. Sign in once, "
                    "then click Connect / Open Studio again; future runs will reuse this saved session.",
                    "info",
                )
                return
            self._update_connection_status(True, state, wf_name, "google_ai_studio")
            if state.get("requires_login"):
                self._log(f"[{wf_name}] Browser connected. Sign in to Google AI Studio in that window.", "info")
            elif state.get("wrong_target"):
                self._log(f"[{wf_name}] Studio opened a different URL. Check the saved URL and Google account.", "warning")
            elif state.get("chat_ready") and not state.get("wrong_target"):
                self._log(f"[{wf_name}] Connected to the Studio chat at {state.get('url') or url}", "success")
            else:
                self._log(
                    f"[{wf_name}] {self._studio_chat_readiness_issue(state)}",
                    "warning" if state.get("composer_present") else "info",
                )

        def _bg_launch():
            state = {}
            error = ""
            try:
                pw = get_playwright_manager(session_id)
                if pw.launch_ai_studio_browser(url):
                    state = self._studio_chat_status(pw, url)
                    if state.get("requires_login"):
                        pw.open_studio_sign_in_browser(url)
                        state["sign_in_opened"] = True
                else:
                    error = pw.get_connection_error() or "The browser did not open the saved Studio URL."
            except Exception as exc:
                logger.exception("Studio connection failed for %s", wf_name)
                error = f"{type(exc).__name__}: {exc}"
            self.root.after(0, finish, state, error)

        threading.Thread(target=_bg_launch, daemon=True).start()

    def _log_studio_connection_failure(self, wf_name: str, detail: str):
        self._log(f"[{wf_name}] AI Studio connection failed. {detail}", "error")
        if (
            self._active_workflow and self._active_workflow.name == wf_name
            and self._get_selected_editor_key() == "google_ai_studio"
        ):
            self._status_var.set("AI Studio connection failed")


    def _on_step_complete(self, index, step, result, wf_name=None):
        elapsed = self._step_elapsed_seconds(step)
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name):
            self.root.after(
                0, self._log,
                f"[{wf_name}] ✅ Step {index + 1} complete: {step.name} in {self._format_elapsed(elapsed)}",
                "success",
            )
            return
        self.root.after(0, self._ui_step_complete, index, step.name, result, elapsed)

    def _on_engine_auto_pause(self, completed_steps, wf_name=None):
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name):
            self.root.after(
                0, self._log,
                f"[{wf_name}] Paused after {completed_steps} successfully completed steps.",
                "warning",
            )
            return
        self.root.after(0, self._ui_engine_auto_pause, completed_steps, wf_name)

    def _ui_engine_auto_pause(self, completed_steps, wf_name=None):
        self._log(
            f"⏸ Paused after {completed_steps} successfully completed steps. "
            "Resume to continue; no next prompt has been sent.",
            "warning",
        )
        if wf_name and self._active_workflow and self._active_workflow.name == wf_name:
            self._pause_btn.config(text="▶ Resume")
            self._status_var.set(f"Paused: {wf_name}")
            self._update_ui_state()

    @staticmethod
    def _step_elapsed_seconds(step) -> float:
        started = getattr(step, "started_at", None)
        if started is None:
            return 0.0
        completed = getattr(step, "completed_at", None)
        if completed is None or completed < started:
            completed = datetime.now()
        try:
            return max(0.0, (completed - started).total_seconds())
        except Exception:
            return 0.0

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        seconds = max(0.0, float(seconds or 0.0))
        whole = int(seconds)
        hours, remainder = divmod(whole, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours}h {minutes}m {secs}s"
        if minutes:
            return f"{minutes}m {secs}s"
        if whole < 10:
            return f"{seconds:.1f}s"
        return f"{secs}s"

    def _ui_step_complete(self, index: int, name: str, result: str, elapsed: float = 0.0):
        self._log(f"✅ Step {index + 1} complete: {name} · {self._format_elapsed(elapsed)}", "success")
        if result:
            # Show first 200 chars of result
            preview = result[:200].replace("\n", " ")
            self._log(f"   → {preview}", "dim")
        self._render_steps()

    def _on_step_error(self, index, step, error, wf_name=None):
        elapsed = self._step_elapsed_seconds(step)
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name):
            self.root.after(0, self._log, f"❌ [{wf_name}] Step {index + 1} failed in {self._format_elapsed(elapsed)}: {step.name} — {error}", "error")
            return
        self.root.after(0, self._ui_step_error, index, step.name, error, elapsed)

    def _ui_step_error(self, index: int, name: str, error: str, elapsed: float = 0.0):
        self._log(f"❌ Step {index + 1} failed in {self._format_elapsed(elapsed)}: {name} — {error}", "error")
        self._render_steps()

    def _on_step_retry(self, index, step, attempt, max_retries, error, wf_name=None):
        elapsed = self._step_elapsed_seconds(step)
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name):
            self.root.after(0, self._log, f"[{wf_name}] Step {index + 1} failed in {self._format_elapsed(elapsed)}; retry {attempt}/{max_retries}.", "warning")
            return
        self.root.after(0, self._ui_step_retry, index, step.name, attempt, max_retries, error, elapsed)

    def _ui_step_retry(self, index: int, name: str, attempt: int, max_retries: int, error: str, elapsed: float = 0.0):
        preview = error[:80].replace("\n", " ") if error else "Execution error"
        self._log(f"⚠️ Step {index + 1} ({name}) failed in {self._format_elapsed(elapsed)}: {preview}", "warning")
        retry_text = f"Attempt {attempt} (automatic)" if not max_retries else f"Attempt {attempt}/{max_retries}"
        self._log(f"   🔄 Auto-Rerunning Step {index + 1} ({retry_text}) before proceeding...", "warning")
        self._status_var.set(f"Rerunning Step {index + 1} ({attempt}/{max_retries})...")
        if self._overlay is not None:
            self._overlay.update_status(f"Step {index + 1} Retry {attempt}/{max_retries}: {name}")
        self._render_steps()

    def _on_step_failure_recovery(self, index, step, error, wf_name=None):
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name): return
        """Recovery hook called before retrying a failed step"""
        bridge = self._get_bridge(wf_name)
        if bridge.editor == "google_ai_studio":
            err_lower = error.lower()
            if any(k in err_lower for k in ["quota", "exhausted", "rate limit", "overloaded", "resource has been exhausted", "try again later"]):
                self._log("🔀 Quota exhaustion detected during recovery! Switching to another available model...", "warning")
                try:
                    bridge.rotate_google_ai_studio_model()
                except Exception as e:
                    self._log(f"Recovery model switch failed: {e}", "error")
            elif any(k in err_lower for k in ["unexpected error", "reload", "finish what you", "disconnected", "timed out"]):
                self._log("⚠️ AI Studio did not finish cleanly. Keeping the current page in place for the retry.", "warning")

    def _update_ui_state(self):
        """Show controls for the selected workflow while leaving other runs independent."""
        wf_name = self._active_workflow.name if self._active_workflow else None
        engine = self._get_engine(wf_name)
        running = engine.is_running
        resume_step = engine.resume_step_index
        self._pause_btn.config(state="normal" if running else "disabled", text="▶ Resume" if engine.is_paused else "⏸ Pause")
        self._stop_btn.config(state="normal" if running else "disabled")
        self._stop_btn.config(text="⏹ Stop")
        self._reset_steps_btn.config(state="disabled" if running or not wf_name else "normal")
        self._update_studio_target_controls()
        self._update_git_controls()
        editor_key = self._get_selected_editor_key()
        local_editor = editor_key != "google_ai_studio"
        selected_path = Path(self._project_var.get().strip()).expanduser()
        missing_project = local_editor and not selected_path.is_dir()
        studio_busy = editor_key == "google_ai_studio" and bool(wf_name) and self._studio_target_busy(wf_name)
        run_label = "⏳  Running" if running else ("▶  Resume" if resume_step is not None else "▶  Run")
        self._run_btn.config(
            text=run_label,
            state="disabled" if running or not wf_name or self._git_operation_active or missing_project or studio_busy else "normal",
        )
        if running:
            self._status_var.set(f"{'Paused' if engine.is_paused else 'Running'}: {wf_name}")
            if self._active_workflow and self._active_workflow.steps:
                current = max(0, engine.current_step_index)
                self._progress_var.set((current / len(self._active_workflow.steps)) * 100)
        else:
            if missing_project:
                self._status_var.set("Choose a valid local project folder")
            elif resume_step is not None:
                total = len(self._active_workflow.steps) if self._active_workflow else 0
                self._progress_var.set((resume_step / total) * 100 if total else 0)
                if engine.resume_status == "failed":
                    self._status_var.set(
                        f"Failed at Step {resume_step + 1} · Resume retries from this step"
                    )
                else:
                    self._status_var.set(
                        f"Resume available from Step {resume_step + 1} · click Resume to continue"
                    )
            else:
                self._progress_var.set(0)
                self._status_var.set("Ready")
            self._ai_status_var.set("")

    def _reset_steps(self):
        """Forget this workflow's previous run counters and resume checkpoint."""
        workflow = self._active_workflow
        if workflow is None:
            return
        engine = self._get_engine(workflow.name)
        if engine.is_running:
            messagebox.showinfo(
                "Workflow Running",
                "Stop or finish this workflow before resetting its steps.",
            )
            return
        if not messagebox.askyesno(
            "Reset steps",
            f"Reset all step statuses and counters for '{workflow.name}'?\n\n"
            "This removes its Resume checkpoint and starts the next Run at Step 1.",
        ):
            return
        if not engine.reset_steps(workflow):
            self._log("Could not reset steps while the workflow is active.", "warning")
            return
        self._render_steps()
        self._update_ui_state()
        self._save_current_workflow()
        self._log(f"Reset all steps for '{workflow.name}'. Previous cycle counts were cleared.", "success")
        
    def _on_workflow_bridge_status(self, wf_name: str, status: str, detail: str):
        self.root.after(0, self._ui_workflow_bridge_status, wf_name, status, detail)

    def _ui_workflow_bridge_status(self, wf_name: str, status: str, detail: str):
        is_active = self._active_workflow and self._active_workflow.name == wf_name
        if is_active:
            self._ui_bridge_status(status, detail)
            overlay = self._overlays.get(wf_name)
            if overlay is not None:
                try:
                    overlay.update_status(detail[:90])
                except Exception:
                    # A workflow can finish and destroy its overlay while a
                    # background Playwright status callback is already queued.
                    pass
        if status in ("error", "warning"):
            self._log(f"[{wf_name}] {detail}", status)
        elif status == "waiting" and detail.startswith((
            "Google AI Studio is still processing",
            "Publish step ",
            "Google AI Studio is deploying",
            "Google AI Studio publish flow is on",
            "Checking that Visit",
            "Google AI Studio publish flow started",
        )):
            self._log(f"[{wf_name}] {detail}", "info")

    def _on_progress(self, current, total, percent, wf_name=None):
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name): return
        self.root.after(0, self._progress_var.set, percent)

    def _on_bridge_status(self, status: str, detail: str):
        """Called from bridge (background thread) when AI status changes"""
        self.root.after(0, self._ui_bridge_status, status, detail)

    def _ui_bridge_status(self, status: str, detail: str):
        """Update the live AI status indicator"""
        status_colors = {
            "typing": COLORS["yellow"],
            "waiting": COLORS["cyan"],
            "cooldown": COLORS["green"],
            "done": COLORS["green"],
        }
        color = status_colors.get(status, COLORS["text_dim"])
        self._ai_status_label.config(fg=color)
        self._ai_status_var.set(detail)
        self._status_var.set(detail)

    def _on_loop_wait(self, countdown, wf_name=None):
        if wf_name and (not self._active_workflow or self._active_workflow.name != wf_name): return
        self.root.after(0, self._ui_loop_wait, countdown)

    def _ui_loop_wait(self, countdown: float):
        detail = f"🔄 Next run in: {int(countdown)}s"
        self._ai_status_label.config(fg=COLORS["yellow"])
        self._ai_status_var.set(detail)
        self._status_var.set(detail)

    # ═══════════════════════════════════════════════════
    # LOG
    # ═══════════════════════════════════════════════════
    def _log(self, message: str, tag: str = ""):
        timestamp = datetime.now().strftime("%H:%M:%S")
        self._log_text.insert("end", f"[{timestamp}] ", "timestamp")
        self._log_text.insert("end", f"{message}\n", tag if tag else "")
        self._log_text.see("end")

    def _clear_log(self):
        self._log_text.delete("1.0", "end")

    # ═══════════════════════════════════════════════════
    # SETTINGS
    # ═══════════════════════════════════════════════════
    def _show_settings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Settings")
        dialog.geometry("460x420")
        dialog.configure(bg=COLORS["bg_card"])
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="⚙ Settings", font=("Segoe UI", 14, "bold"),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(padx=20, pady=(16, 12), anchor="w")

        # ── AI Chatbot Settings ──
        api_frame = tk.LabelFrame(
            dialog, text="🤖 AI Assistant Settings",
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
            font=("Segoe UI", 9, "bold"), bd=1,
            relief="groove", padx=12, pady=8,
        )
        api_frame.pack(fill=tk.X, padx=20, pady=(0, 8))

        # Provider Selection
        tk.Label(api_frame, text="AI Provider:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(anchor="w")
        
        provider_combo = ttk.Combobox(
            api_frame, textvariable=self._chat_provider_var,
            values=self.chatbot.PROVIDERS,
            state="readonly", font=("Segoe UI", 9)
        )
        provider_combo.pack(fill=tk.X, pady=(2, 6))

        # Model Selection
        tk.Label(api_frame, text="Model:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(anchor="w")
        
        model_combo = ttk.Combobox(
            api_frame, textvariable=self._chat_model_var,
            state="readonly", font=("Segoe UI", 9)
        )
        model_combo.pack(fill=tk.X, pady=(2, 8))

        api_key_var = tk.StringVar(value=self.chatbot.get_api_key())
        api_key_label = tk.Label(api_frame, text="Provider API Key:", font=("Segoe UI", 9),
                                 bg=COLORS["bg_card"], fg=COLORS["text"])
        api_key_label.pack(anchor="w")

        api_entry = tk.Entry(
            api_frame, textvariable=api_key_var, show="•",
            font=("Cascadia Code", 10), bg=COLORS["bg_input"],
            fg=COLORS["text"], insertbackground=COLORS["text"],
            relief="flat", bd=0,
        )
        api_entry.pack(fill=tk.X, pady=(4, 4), ipady=3)

        def update_models(*args):
            provider = self.chatbot._normalize_provider(self._chat_provider_var.get())
            self.chatbot.set_provider(provider)
            models = self.chatbot.MODELS.get(provider, [])
            model_combo["values"] = models
            if self._chat_model_var.get() not in models:
                self._chat_model_var.set(self.chatbot.model)
            provider_name = "Groq" if self.chatbot._is_groq(provider) else "Pollinations"
            api_key_label.config(text=f"{provider_name} API Key (saved encrypted on this PC after verification):")
            api_key_var.set(self.chatbot.get_api_key(provider))

        self._chat_provider_var.trace_add("write", update_models)
        update_models()  # Initial population

        api_btn_frame = tk.Frame(api_frame, bg=COLORS["bg_card"])
        api_btn_frame.pack(fill=tk.X, pady=(4, 0))

        api_status_label = tk.Label(
            api_btn_frame, text=self.chatbot.status_text, font=("Segoe UI", 8),
            bg=COLORS["bg_card"], fg=COLORS["text_dim"],
        )
        api_status_label.pack(side=tk.LEFT)

        def save_api_key():
            provider = self.chatbot._normalize_provider(self._chat_provider_var.get())
            key = api_key_var.get().strip()
            provider_name = "Groq" if self.chatbot._is_groq(provider) else "Pollinations"
            if not key:
                messagebox.showwarning(provider_name, f"Please enter a {provider_name} API key.")
                return

            self.chatbot.set_provider(provider)
            self.chatbot.set_api_key(key, provider)
            self.chatbot.set_model(self._chat_model_var.get())
            api_status_label.config(text=f"Checking {provider_name}…")
            self._append_chat(
                f"🔍 Checking {provider_name} credentials and loading current models (no test completion is sent).\n",
                "system",
            )

            def check_provider():
                try:
                    result = self.chatbot.verify_connection(provider, key)
                    persisted = self.chatbot.persist_api_key(provider)
                    models = list(self.chatbot.MODELS.get(provider, []))
                    if not persisted:
                        result += " Key works for this session but secure credential storage was unavailable."
                    self.root.after(
                        0,
                        lambda: finish_provider_check(
                            True, provider, provider_name, result, models
                        ),
                    )
                except Exception as exc:
                    self.root.after(
                        0,
                        lambda error=str(exc): finish_provider_check(
                            False, provider, provider_name, error, []
                        ),
                    )

            def finish_provider_check(success, checked_provider, name, message, models):
                if not dialog.winfo_exists():
                    return
                if success:
                    model_combo["values"] = models
                    if self._chat_model_var.get() not in models and models:
                        self._chat_model_var.set(models[0])
                    self.chatbot.set_model(self._chat_model_var.get())
                    api_status_label.config(text=f"{name} connected")
                    self._append_chat(f"✅ {message}\n")
                    self._save_settings()
                else:
                    api_status_label.config(text=f"{name} connection failed")
                    self._append_chat(f"❌ {message}\n", "error")
                    messagebox.showerror(f"{name} connection failed", message, parent=dialog)
                status = self.chatbot.status_text
                if hasattr(self, "_chat_status_var"):
                    self._chat_status_var.set(status)
                if hasattr(self, "_chatbot_status_label"):
                    self._chatbot_status_label.config(text=status)

            threading.Thread(target=check_provider, daemon=True).start()

        tk.Button(
            api_btn_frame, text="Save & Connect", font=("Segoe UI", 8, "bold"),
            bg=COLORS["green_dim"], fg=COLORS["green"],
            activebackground=COLORS["green"],
            relief="flat", bd=0, padx=12, pady=3,
            command=save_api_key,
        ).pack(side=tk.RIGHT)

        # Import workflow from file
        import_frame = tk.Frame(dialog, bg=COLORS["bg_card"])
        import_frame.pack(fill=tk.X, padx=20, pady=4)
        tk.Label(import_frame, text="Import Workflow:", font=("Segoe UI", 10),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(side=tk.LEFT)
        tk.Button(import_frame, text="Import JSON", font=("Segoe UI", 9),
                   bg=COLORS["bg_input"], fg=COLORS["text_dim"],
                   activebackground=COLORS["bg_hover"],
                   relief="flat", bd=0, padx=10, pady=3,
                   command=lambda: self._import_workflow(dialog)
                   ).pack(side=tk.RIGHT)

        # Export workflow
        export_frame = tk.Frame(dialog, bg=COLORS["bg_card"])
        export_frame.pack(fill=tk.X, padx=20, pady=4)
        tk.Label(export_frame, text="Export Current:", font=("Segoe UI", 10),
                 bg=COLORS["bg_card"], fg=COLORS["text"]).pack(side=tk.LEFT)
        tk.Button(export_frame, text="Export JSON", font=("Segoe UI", 9),
                   bg=COLORS["bg_input"], fg=COLORS["text_dim"],
                   activebackground=COLORS["bg_hover"],
                   relief="flat", bd=0, padx=10, pady=3,
                   command=lambda: self._export_workflow(dialog)
                   ).pack(side=tk.RIGHT)

        # Auto-focus toggle
        focus_frame = tk.Frame(dialog, bg=COLORS["bg_card"])
        focus_frame.pack(fill=tk.X, padx=20, pady=12)
        auto_focus_var = tk.BooleanVar(value=self.bridge._auto_focus)
        tk.Checkbutton(
            focus_frame, text="Auto-focus editor window after sending prompt",
            variable=auto_focus_var, bg=COLORS["bg_card"], fg=COLORS["text"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_card"],
            font=("Segoe UI", 10),
            command=lambda: [setattr(self.bridge, "_auto_focus", auto_focus_var.get()), self._save_settings()],
        ).pack(anchor="w")

        # Workflow save directory
        dir_frame = tk.Frame(dialog, bg=COLORS["bg_card"])
        dir_frame.pack(fill=tk.X, padx=20, pady=4)
        tk.Label(dir_frame, text="Save directory:", font=("Segoe UI", 9),
                 bg=COLORS["bg_card"], fg=COLORS["text_dim"]).pack(anchor="w")
        tk.Label(dir_frame, text=self.WORKFLOW_SAVE_DIR, font=("Cascadia Code", 8),
                 bg=COLORS["bg_card"], fg=COLORS["text_muted"]).pack(anchor="w")
        
        # Enable Overlay
        overlay_frame = tk.Frame(dialog, bg=COLORS["bg_card"])
        overlay_frame.pack(fill=tk.X, padx=20, pady=8)
        tk.Checkbutton(
            overlay_frame, text="Show Floating Step Overlay",
            variable=self._enable_overlay_var, bg=COLORS["bg_card"], fg=COLORS["accent"],
            selectcolor=COLORS["bg_dark"], activebackground=COLORS["bg_card"],
            font=("Segoe UI", 10, "bold")
        ).pack(anchor="w")

        tk.Button(dialog, text="Close", font=("Segoe UI", 10),
                   bg=COLORS["bg_input"], fg=COLORS["text"],
                   activebackground=COLORS["bg_hover"],
                   relief="flat", bd=0, padx=20, pady=6,
                   command=dialog.destroy).pack(pady=16)

    def _import_workflow(self, parent):
        path = filedialog.askopenfilename(
            parent=parent, filetypes=[("JSON files", "*.json")],
            title="Import Workflow",
        )
        if path:
            try:
                wf = self.engine.load_workflow(path)
                self._all_workflows[wf.name] = wf
                self._select_workflow(wf.name)
                self._log(f"Imported workflow: {wf.name}", "success")
            except Exception as e:
                messagebox.showerror("Error", f"Failed to import: {e}")

    def _export_workflow(self, parent):
        if not self._active_workflow:
            return
        path = filedialog.asksaveasfilename(
            parent=parent,
            filetypes=[("JSON files", "*.json")],
            defaultextension=".json",
            initialfile=f"workflow_{self._active_workflow.name.lower().replace(' ', '_')}.json",
            title="Export Workflow",
        )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(self._active_workflow.to_dict(), f, indent=2, ensure_ascii=False)
                self._log(f"Exported workflow to {path}", "success")
            except Exception as e:
                messagebox.showerror("Error", f"Failed to export: {e}")

    # ═══════════════════════════════════════════════════
    # MISC
    # ═══════════════════════════════════════════════════
    def _browse_project(self):
        initial_dir = Path(self._project_var.get().strip()).expanduser()
        if not initial_dir.is_dir():
            initial_dir = Path(self._default_project_path).expanduser()
        if not initial_dir.is_dir():
            initial_dir = Path.cwd()
        path = filedialog.askdirectory(initialdir=str(initial_dir))
        if path:
            resolved = str(Path(path).expanduser().resolve())
            self._project_var.set(resolved)
            if self._active_workflow:
                wf_name = self._active_workflow.name
                self._workflow_target_settings.setdefault(wf_name, {})["project_path"] = resolved
                self._active_workflow.variables["project_path"] = resolved
                bridge = self._get_bridge(wf_name)
                if not self._get_engine(wf_name).is_running:
                    bridge.project_path = Path(resolved)
            else:
                self._default_project_path = resolved
            self.bridge.project_path = Path(resolved)
            self._refresh_github_remote_url()
            self._save_settings()

    def _on_project_path_change(self, *_args):
        """Keep the selected workflow, its bridge, and Git remote lookup on one folder."""
        project_path = self._project_var.get().strip()
        workflow = self._active_workflow
        if workflow:
            wf_name = workflow.name
            target = self._workflow_target_settings.setdefault(wf_name, {})
            target["project_path"] = project_path
            engine = self.engines.get(wf_name)
            is_running = bool(engine and engine.is_running)
            if not is_running and self._get_selected_editor_key() != "google_ai_studio":
                # Update the active bridge as the entry changes. Saving only the
                # JSON mapping left prompt injection/context scans on its old path.
                try:
                    resolved_path = Path(project_path).expanduser().resolve() if project_path else Path.cwd()
                    workflow.variables["project_path"] = project_path
                    self._get_bridge(wf_name).project_path = resolved_path
                    self.bridge.project_path = resolved_path
                except (OSError, RuntimeError):
                    # Keep the invalid text visible; Run and Git stay guarded by
                    # the directory checks until the user chooses a valid folder.
                    pass

        self._save_settings()
        if hasattr(self, "_github_url_var"):
            self._github_lookup_generation += 1
            self._github_url_var.set("")
            self._update_ui_state()
            self._refresh_github_remote_url()

    def _refresh_github_remote_url(self):
        """Load origin for the selected folder without blocking the Tk event loop."""
        if not hasattr(self, "_github_url_var") or self._get_selected_editor_key() == "google_ai_studio":
            return
        project_path = self._project_var.get().strip()
        if not project_path or not Path(project_path).expanduser().is_dir():
            self._github_url_var.set("")
            self._update_git_controls()
            return
        self._github_lookup_generation += 1
        generation = self._github_lookup_generation

        def _lookup():
            remote_url = ""
            try:
                remote_url = inspect_git_project(project_path).get("remote_url", "")
            except GitSyncError:
                pass
            display_url = safe_remote_display(remote_url)
            try:
                self.root.after(0, self._apply_github_remote_url, generation, project_path, display_url)
            except Exception:
                pass

        threading.Thread(target=_lookup, daemon=True, name="git-remote-inspect").start()

    def _apply_github_remote_url(self, generation: int, project_path: str, remote_url: str):
        if generation != self._github_lookup_generation:
            return
        if os.path.normcase(os.path.abspath(self._project_var.get().strip())) != os.path.normcase(os.path.abspath(project_path)):
            return
        try:
            if self.root.focus_get() == self._github_url_entry:
                return
        except Exception:
            pass
        self._github_url_var.set(remote_url)
        self._update_git_controls()

    def _start_git_sync(self, action: str):
        """Run a repository pull/push in the background and report all output in the log."""
        if self._git_operation_active:
            self._log("A Git operation is already running.", "warning")
            return
        if self._get_selected_editor_key() == "google_ai_studio":
            self._log("Git Pull/Push requires a local project editor and folder.", "warning")
            return
        if not self._active_workflow:
            self._log("Select a workflow and its local project folder before using GitHub.", "warning")
            return

        wf_name = self._active_workflow.name
        if self._get_engine(wf_name).is_running:
            self._log(f"[{wf_name}] Stop or finish the workflow before running Git Pull/Push.", "warning")
            return
        try:
            project_path = Path(self._project_var.get().strip()).expanduser().resolve()
            if not project_path.is_dir():
                raise GitSyncError(f"Project folder does not exist: {project_path}")
        except (OSError, GitSyncError) as exc:
            self._log(f"[{wf_name}] Git {action} was not started: {exc}", "error")
            return

        url = self._github_url_var.get().strip()
        self._git_operation_active = True
        self._git_pull_btn.config(state="disabled")
        self._git_push_btn.config(state="disabled")
        self._log(f"[{wf_name}] Git {action} started for project {project_path}", "info")
        if url:
            self._log(f"[{wf_name}] GitHub remote: {safe_remote_display(url) or '(invalid URL)'}", "dim")
        else:
            self._log(f"[{wf_name}] No URL entered; using this project's configured origin.", "dim")

        def _worker():
            result = None
            error = ""
            try:
                result = sync_git_project(project_path, url, action)
            except Exception as exc:
                error = str(exc)
            try:
                self.root.after(0, self._finish_git_sync, wf_name, project_path, action, result, error)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name=f"git-{action}-{wf_name}").start()

    def _finish_git_sync(self, wf_name, project_path, action, result, error):
        self._git_operation_active = False
        self._update_project_ui_labels()
        if error:
            self._log(f"[{wf_name}] Git {action} failed: {error}", "error")
            return
        if not result:
            self._log(f"[{wf_name}] Git {action} ended without a result.", "warning")
            return

        self._log(
            f"[{wf_name}] Git repo root: {result['repo_root']} | branch: {result['branch']}",
            "dim",
        )
        self._log(f"[{wf_name}] Git {action} completed.", "success")
        if result.get("output"):
            for line in result["output"].splitlines()[-20:]:
                self._log(f"   {line}", "dim")
        if action == "push" and result.get("dirty"):
            self._log("Uncommitted files remain locally; Git push sends commits only.", "warning")

        if (
            self._active_workflow and self._active_workflow.name == wf_name
            and Path(self._project_var.get()).expanduser().resolve() == Path(project_path)
        ):
            self._github_url_var.set(safe_remote_display(result.get("remote_url", "")))

    def _get_selected_editor_key(self) -> str:
        display = self._editor_display_var.get()
        if display in self._editor_key_by_display:
            return self._editor_key_by_display[display]
        return self._normalize_editor_key(display)

    @staticmethod
    def _normalize_editor_key(value: str) -> str:
        """Map legacy editor names and current display labels to stable keys."""
        raw = str(value or "").strip().casefold()
        if raw in EditorBridge.EDITORS:
            return raw
        for key, config in EditorBridge.EDITORS.items():
            if raw == str(config.get("display", "")).casefold():
                return key
        candidates = sorted(
            EditorBridge.EDITORS.items(),
            key=lambda item: max(len(item[0]), len(str(item[1].get("display", "")))),
            reverse=True,
        )
        for key, config in candidates:
            aliases = (key.casefold(), str(config.get("display", "")).casefold())
            if any(alias and alias in raw for alias in aliases):
                return key
        return "antigravity"

    @staticmethod
    def _normalize_mode(value: str) -> str:
        """Map legacy mode names onto modes the bridge actually supports."""
        raw = str(value or "").strip().casefold()
        if raw == "ai_chat":
            # The old GUI exposed this value, but the bridge never implemented
            # it. Internal AI chat is clipboard + auto_interact.
            return "auto_interact"
        if raw in {"clipboard", "file_drop", "terminal", "auto_interact"}:
            return raw
        return "clipboard"

    def _on_provider_change(self):
        self.chatbot.set_provider(self._chat_provider_var.get())
        # Model might have been reset by set_provider default
        self._chat_model_var.set(self.chatbot.model)
        
        status = self.chatbot.status_text
        if hasattr(self, "_chat_status_var"):
            self._chat_status_var.set(status)
        if hasattr(self, "_chatbot_status_label"):
            self._chatbot_status_label.config(text=status)
        self._log(f"AI Provider switched to {self._chat_provider_var.get()}", "info")
        self._save_settings()

    def _on_model_change(self, *args):
        self.chatbot.set_model(self._chat_model_var.get())
        self._log(f"AI Model switched to {self._chat_model_var.get()}", "info")
        self._save_settings()

    def _on_mode_change(self, event=None):
        mode = self._normalize_mode(self._mode_var.get())
        if mode != self._mode_var.get():
            self._mode_var.set(mode)
        self.bridge.mode = mode
        if self._active_workflow:
            wf_name = self._active_workflow.name
            engine = self.engines.get(wf_name)
            if not (engine and engine.is_running):
                self._get_bridge(wf_name).mode = mode
        self._log(f"Send mode: {mode}", "info")
        self._update_workflow_option_availability()
        self._save_settings()

    def _on_loop_toggle(self, event=None):
        """Apply the repeat toggle to the active run as well as future runs."""
        enabled = bool(self._loop_var.get())
        wf_name = self._active_workflow.name if self._active_workflow else None
        engine = self.engines.get(wf_name) if wf_name else None
        if engine and engine.is_running:
            engine.loop_mode = enabled
            if enabled:
                detail = "Repeat enabled: this run will finish, then the full workflow repeats after the interval."
            else:
                detail = "Repeat disabled: the current full workflow pass will finish, then stop."
        else:
            detail = (
                "Repeat enabled for the next run: after every successful full pass, "
                "the workflow waits for the interval and starts again at Step 1."
                if enabled else "Repeat disabled for the next run."
            )
        self._log(detail, "info")
        self._save_settings()

    def _ocr_click_supported(self):
        editor_key = self._get_selected_editor_key()
        return (
            self._normalize_mode(self._mode_var.get()) == "auto_interact"
            and editor_key not in ("antigravity", "google_ai_studio", "clipboard", *MEDIA_EDITORS)
        )

    def _update_workflow_option_availability(self):
        """Keep OCR controls honest about the selected editor and send mode."""
        checkbox = getattr(self, "_use_ocr_cb", None)
        if checkbox is None:
            return
        supported = self._ocr_click_supported()
        editor_key = self._get_selected_editor_key()
        if editor_key == "antigravity":
            label = "Auto OCR Click (not used by Antigravity)"
        elif editor_key == "google_ai_studio":
            label = "Auto OCR Click (AI Studio uses DOM)"
        elif self._normalize_mode(self._mode_var.get()) != "auto_interact":
            label = "Auto OCR Click (auto-interact only)"
        elif editor_key == "clipboard":
            label = "Auto OCR Click (internal chat)"
        else:
            label = "Auto OCR Click"
        # A disabled-but-checked box still looks enabled to users. OCR clicking
        # is not part of Antigravity/Studio automation, so clear and persist the
        # stale preference whenever the selected mode cannot use it.
        if not supported and self._use_ocr_var.get():
            self._use_ocr_var.set(False)
        checkbox.configure(
            text=label,
            state=tk.NORMAL if supported else tk.DISABLED,
        )

    def _on_context_agent_toggle(self, event=None):
        # Kept as a compatibility hook for older settings/UI callbacks.
        # Workflow steps must stay verbatim; no context is prepended.
        self._context_agent_var.set(False)
        self.bridge.use_autopilot_context = False
        self._log("Context Agent is not applied to workflow steps; prompts are sent exactly as authored.", "info")
        self._save_settings()

    def _on_ocr_toggle(self, event=None):
        enabled = bool(self._use_ocr_var.get()) and self._ocr_click_supported()
        self.bridge.use_ocr_click = enabled
        if self._active_workflow:
            active_bridge = self._get_bridge(self._active_workflow.name)
            if not self.engines.get(self._active_workflow.name, None) or not self.engines[self._active_workflow.name].is_running:
                active_bridge.use_ocr_click = enabled
        self._save_settings()

    def _load_project_path(self):
        """Try to load project path and API keys from .env (Legacy/Fallback)"""
        for env_name in [".env", ".env.example"]:
            env_file = Path(os.path.dirname(os.path.abspath(__file__))) / env_name
            if env_file.exists():
                try:
                    with open(env_file) as f:
                        for line in f:
                            line = line.strip()
                            if line.startswith("PROJECT_PATH="):
                                path = line.split("=", 1)[1].strip()
                                if path and not self._project_var.get():
                                    self._project_var.set(path)
                            elif line.startswith("POLLINATIONS_API_KEY="):
                                key = line.split("=", 1)[1].strip()
                                if key and not key.startswith("your_") and not self.chatbot.get_api_key(
                                    self.chatbot.PROVIDER_POLLINATIONS
                                ):
                                    self.chatbot.set_api_key(
                                        key, self.chatbot.PROVIDER_POLLINATIONS
                                    )
                                    self._chat_status_var.set(self.chatbot.status_text)
                                    self._chatbot_status_label.config(text=self.chatbot.status_text)
                except Exception:
                    pass

    def _get_settings_path(self) -> Path:
        return Path(os.path.dirname(os.path.abspath(__file__))) / "gui_settings.json"

    def _save_settings(self) -> bool:
        """Save GUI presets to JSON file"""
        try:
            if self._active_workflow:
                self._capture_workflow_target(self._active_workflow.name)
            settings = {
                "project_path": self._project_var.get(),
                "default_project_path": self._default_project_path,
                "editor": self._get_selected_editor_key(),
                "default_editor": self._default_editor_key,
                "mode": self._mode_var.get(),
                "default_mode": self._default_mode,
                "global_delay": self._global_delay_var.get(),
                "loop": self._loop_var.get(),
                "loop_interval": self._loop_interval_var.get(),
                "stop_every_x": self._stop_every_x_var.get(),
                "auto_focus": self.bridge._auto_focus,
                "provider": self._chat_provider_var.get(),
                "model": self._chat_model_var.get(),
                "enable_overlay": self._enable_overlay_var.get(),
                "use_ocr_click": self._use_ocr_var.get(),
                "context_agent": self._context_agent_var.get(),
                "settings_version": 5,
                "refresh_before_step": False,
                "auto_rotate_model": self._auto_rotate_var.get(),
                "auto_republish_test": self._auto_republish_var.get(),
                "hidden_workflows": self.hidden_workflows,
                "pinned_workflows": getattr(self, "pinned_workflows", ["iPortfolio"]),
                "workflow_targets": self._workflow_target_settings,
                "active_workflow": getattr(
                    self,
                    "_last_workflow_name",
                    self._active_workflow.name if self._active_workflow else "",
                ),
            }
            path = self._get_settings_path()
            pending = path.with_suffix(".tmp")
            with pending.open("w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2, ensure_ascii=False)
            pending.replace(path)
            return True
        except Exception as e:
            self._log(f"Could not save settings. {e}", "error")
            return False

    def _load_settings(self):
        """Load GUI presets from JSON file"""
        # 1. Try JSON settings first (Preferred)
        spath = self._get_settings_path()
        if spath.exists():
            try:
                with open(spath, "r", encoding="utf-8") as f:
                    settings = json.load(f)
                default_project_path = str(
                    settings.get("default_project_path") or settings.get("project_path") or self._default_project_path
                )
                self._default_project_path = (
                    str(Path.cwd()) if default_project_path.startswith(STUDIO_HOME) else default_project_path
                )
                self._default_mode = self._normalize_mode(
                    settings.get("default_mode") or settings.get("mode") or self._default_mode
                )
                self._default_editor_key = self._normalize_editor_key(
                    settings.get("default_editor") or settings.get("editor") or self._default_editor_key
                )
                targets = settings.get("workflow_targets", {})
                if isinstance(targets, dict):
                    self._workflow_target_settings = {
                        str(name): value for name, value in targets.items() if isinstance(value, dict)
                    }
                
                if "project_path" in settings:
                    self._project_var.set(settings["project_path"])
                self._last_workflow_name = str(settings.get("active_workflow") or "").strip()
                if "editor" in settings:
                    raw_editor = settings["editor"]
                    matched_key = self._normalize_editor_key(raw_editor)
                    display = self._editor_display_by_key.get(matched_key, self._editor_display_by_key.get("antigravity", "Antigravity IDE"))
                    self._editor_display_var.set(display)
                if "mode" in settings:
                    self._mode_var.set(self._normalize_mode(settings["mode"]))
                if "global_delay" in settings:
                    self._global_delay_var.set(settings["global_delay"])
                if "loop" in settings:
                    self._loop_var.set(settings["loop"])
                if "loop_interval" in settings:
                    self._loop_interval_var.set(settings["loop_interval"])
                if "stop_every_x" in settings:
                    self._stop_every_x_var.set(settings["stop_every_x"])
                if "auto_focus" in settings:
                    self.bridge._auto_focus = settings["auto_focus"]
                if "enable_overlay" in settings:
                    self._enable_overlay_var.set(settings["enable_overlay"])
                if "use_ocr_click" in settings:
                    self._use_ocr_var.set(settings["use_ocr_click"])
                settings_version = int(settings.get("settings_version", 1) or 1)
                # Per-step refresh is disabled for Google AI Studio so the chat
                # session and generation state remain intact.
                self._refresh_step_var.set(False)
                self.bridge.refresh_before_step = False
                auto_republish = bool(settings.get("auto_republish_test", False)) if settings_version >= 3 else False
                self._auto_republish_var.set(auto_republish)
                self.bridge.auto_republish_test = auto_republish
                if "auto_rotate_model" in settings:
                    self._auto_rotate_var.set(settings["auto_rotate_model"])
                    self.bridge.auto_rotate_model = settings["auto_rotate_model"]
                if "context_agent" in settings:
                    # Legacy setting retained in the config for compatibility,
                    # but workflow steps are never context-wrapped.
                    self._context_agent_var.set(False)
                    self.bridge.use_autopilot_context = False
                if "provider" in settings:
                    self.chatbot.set_provider(settings["provider"])
                    self._chat_provider_var.set(self.chatbot.provider)
                if "model" in settings:
                    self._chat_model_var.set(settings["model"])
                    self.chatbot.set_model(settings["model"])
                if "api_key" in settings:
                    # Old versions wrote provider secrets in plaintext here.
                    # Never reload that compromised value; remove it on disk.
                    settings.pop("api_key", None)
                    with open(spath, "w", encoding="utf-8") as sanitized:
                        json.dump(settings, sanitized, indent=2, ensure_ascii=False)
                if "hidden_workflows" in settings:
                    self.hidden_workflows = settings["hidden_workflows"]
                if "pinned_workflows" in settings and isinstance(settings["pinned_workflows"], list):
                    self.pinned_workflows = settings["pinned_workflows"]
                
                status = self.chatbot.status_text
                if hasattr(self, "_chat_status_var"): self._chat_status_var.set(status)
                if hasattr(self, "_chatbot_status_label"): self._chatbot_status_label.config(text=status)
            except Exception as e:
                print(f"Error loading settings: {e}")

        # 2. Fallback to .env for legacy support
        self._load_project_path()

    def _on_closing(self):
        """Persist active workflow checkpoints and settings before closing."""
        self._stop_connection_monitor()
        for engine in list(self.engines.values()):
            try:
                engine.checkpoint_before_shutdown()
                if engine.is_running:
                    # Do not let a daemon worker finish in the background and
                    # clear the checkpoint after the window has closed.
                    engine.cancel()
            except Exception as exc:
                logger.warning("Could not checkpoint workflow during shutdown: %s", exc)
        self._save_settings()
        self.root.destroy()

    # ═══════════════════════════════════════════════════
    # AI CHATBOT
    # ═══════════════════════════════════════════════════
    def _toggle_chat_panel(self):
        """Show/hide the AI chat panel"""
        if self._chat_panel_visible:
            self._chat_panel.pack_forget()
            self._chat_panel_visible = False
            self._chat_toggle_btn.config(bg=COLORS["purple"])
        else:
            self._chat_panel.pack(side=tk.RIGHT, fill=tk.Y, before=self.root.winfo_children()[1])
            self._chat_panel_visible = True
            self._chat_toggle_btn.config(bg=COLORS["green"])
            if not self.chatbot.is_ready:
                self._append_chat("AI assistant is ready. Choose Groq or Pollinations and configure its own API key in Settings.\n\n", "system")

    def _send_chat_message(self):
        """Send the current input to the chatbot"""
        message = self._chat_input.get("1.0", "end-1c").strip()
        if not message:
            return

        self._chat_input.delete("1.0", tk.END)
        self._append_chat(f"You: {message}\n", "user")

        # Build workflow context
        context = ""
        if self._active_workflow:
            steps_info = [f"  {i+1}. {s.name}: {s.prompt[:80]}..."
                          for i, s in enumerate(self._active_workflow.steps)]
            context = f"Workflow: {self._active_workflow.name}\nSteps:\n" + "\n".join(steps_info)

        self.chatbot.send_message(message, context=context)

    def _on_chat_enter(self, event):
        """Handle Enter key in chat input (Shift+Enter for newline)"""
        if not event.state & 0x1:  # Shift not held
            self._send_chat_message()
            return "break"  # Prevent newline

    def _on_chat_response(self, response: str):
        """Called from background thread when chatbot responds"""
        self._last_chat_response = str(response or "")
        self.root.after(0, self._append_chat, f"🤖 {response}\n\n", "bot")
        
        steps = self._extract_steps_from_text(response)
        if steps:
            self.root.after(100, lambda s=json.dumps(steps): self._show_apply_steps_button(s))

    @staticmethod
    def _coerce_step_list(candidate) -> List[object]:
        """Return a validated list of prompt strings/objects from JSON data."""
        if isinstance(candidate, dict):
            for key in ("steps", "workflow_steps", "prompts", "tasks"):
                if key in candidate:
                    return AutoPromptGUI._coerce_step_list(candidate[key])

            if any(
                isinstance(candidate.get(key), str) and candidate[key].strip()
                for key in ("prompt", "text", "instruction", "content")
            ):
                return [candidate]

            for value in candidate.values():
                if isinstance(value, list):
                    steps = AutoPromptGUI._coerce_step_list(value)
                    if steps:
                        return steps
            return []

        if not isinstance(candidate, list) or not candidate:
            return []

        steps = []
        for item in candidate:
            if isinstance(item, str) and item.strip():
                steps.append(item.strip())
            elif isinstance(item, dict) and any(
                isinstance(item.get(key), str) and item[key].strip()
                for key in ("prompt", "text", "instruction", "content")
            ):
                steps.append(item)
            else:
                return []
        return steps

    def _extract_steps_from_text(self, text: str) -> List[object]:
        """Extract complete workflow prompts from JSON or a numbered list."""
        if not isinstance(text, str) or not text.strip():
            return []

        normalized = (
            text.replace("“", "\"")
            .replace("”", "\"")
            .replace("‘", "'")
            .replace("’", "'")
        )
        decoder = json.JSONDecoder()

        # Prefer fenced JSON so brackets in surrounding prose cannot corrupt it.
        fence = chr(96) * 3
        blocks = re.findall(fence + r"(?:json)?\s*([\s\S]*?)" + fence, normalized, re.IGNORECASE)
        for block in blocks:
            try:
                steps = self._coerce_step_list(json.loads(block.strip()))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if steps:
                return steps

        try:
            steps = self._coerce_step_list(json.loads(normalized.strip()))
        except (json.JSONDecodeError, TypeError, ValueError):
            steps = []
        if steps:
            return steps

        # Parse a JSON value at each possible start instead of greedily taking
        # the first '[' through the last ']' in the whole response.
        for match in re.finditer(r"[\[{]", normalized):
            try:
                value, _end = decoder.raw_decode(normalized, match.start())
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            steps = self._coerce_step_list(value)
            if steps:
                return steps

        # Preserve multiline prompt bodies. Only top-level numbering starts a
        # new step; indented numbered examples remain part of the current prompt.
        header_pattern = re.compile(
            r"^(?:[-*•]\s*)?(?:Step\s+(?P<step_number>\d+)\s*[:.)-]?|"
            r"(?P<number>\d+)[.)])\s*(?P<body>.*)$",
            re.IGNORECASE,
        )
        items = []
        current = None

        def finish_item():
            nonlocal current
            if current is None:
                return
            prompt = "\n".join(current["lines"]).strip()
            if prompt:
                items.append({"name": f"Step {current['number']}", "prompt": prompt})
            current = None

        for line in normalized.splitlines():
            indent = len(line) - len(line.lstrip(" "))
            match = header_pattern.match(line.strip()) if indent <= 1 else None
            if match:
                finish_item()
                number = match.group("step_number") or match.group("number")
                current = {"number": number, "lines": [match.group("body").strip()]}
            elif current is not None:
                current["lines"].append(line.strip())

        finish_item()
        return items

    def _on_chat_error(self, error: str):
        """Called from background thread on chatbot error"""
        self.root.after(0, self._append_chat, f"❌ {error}\n\n", "error")

    def _on_chat_status(self, status: str):
        """Called from background thread for status updates"""
        self.root.after(0, self._chat_status_var.set, status)

    def _apply_steps_from_chat(self, json_data: str, auto_start: bool = False):
        """Validate and append extracted prompts to the selected workflow."""
        try:
            steps = self._coerce_step_list(json.loads(json_data))
            if not steps:
                raise ValueError("No valid prompt steps were found")

            wf = self._active_workflow
            if not wf:
                self._append_chat(
                    "❌ Select a workflow before loading steps. No workflow was created.\n\n",
                    "error",
                )
                return

            if wf.steps and not messagebox.askyesno(
                "Load Steps", f"Add {len(steps)} steps to '{wf.name}'?", parent=self.root
            ):
                self._append_chat(
                    "ℹ️ Load cancelled; the selected workflow was left unchanged.\n\n",
                    "system",
                )
                return

            new_steps = []
            next_index = len(wf.steps) + 1
            for item in steps:
                if isinstance(item, str):
                    prompt_val = item.strip()
                    name_val = f"Step {next_index + len(new_steps)}"
                else:
                    prompt_val = next(
                        (
                            item.get(key).strip()
                            for key in ("prompt", "text", "instruction", "content")
                            if isinstance(item.get(key), str) and item.get(key).strip()
                        ),
                        "",
                    )
                    name_val = str(
                        item.get("name")
                        or item.get("title")
                        or f"Step {next_index + len(new_steps)}"
                    ).strip()
                if prompt_val:
                    new_steps.append(WorkflowStep(name=name_val[:50], prompt=prompt_val))

            if not new_steps:
                raise ValueError("The detected entries did not contain any non-empty prompts")

            for step in new_steps:
                wf.add_step(step)
            self._render_steps()
            saved_path = self._save_current_workflow()
            if saved_path:
                self._append_chat(
                    f"✅ Loaded and saved {len(new_steps)} steps into '{wf.name}'.\n\n",
                    "system",
                )
            else:
                self._append_chat(
                    f"⚠️ Loaded {len(new_steps)} steps into '{wf.name}', but saving failed. Use Save to persist them.\n\n",
                    "error",
                )

            self._last_chat_response = ""
            if auto_start:
                self.root.after(1000, self._run_workflow)

        except Exception as e:
            self._append_chat(f"❌ Failed to apply steps: {e}\n\n", "error")

    def _show_apply_steps_button(self, json_data: str):
        """Show a button in the chat display to apply the detected steps"""
        self._chat_display.config(state="normal")
        # Auto-pilot awareness
        auto_start = self._auto_pilot_var.get()
        apply_state = {"started": False}

        def apply_once():
            if apply_state["started"]:
                return
            apply_state["started"] = True
            self._apply_steps_from_chat(json_data, auto_start=auto_start)

        btn = tk.Button(
            self._chat_display, text="📋 Load these steps" + (" & Run" if auto_start else ""),
            font=("Segoe UI", 9, "bold"),
            bg=COLORS["green"] if auto_start else COLORS["accent"], fg="#ffffff",
            activebackground=COLORS["green_dim"] if auto_start else COLORS["accent_hover"], 
            activeforeground="#ffffff",
            relief="flat", bd=0, padx=10, pady=4,
            command=apply_once
        )
        self._chat_display.window_create(tk.END, window=btn)
        self._chat_display.insert(tk.END, "\n\n")
        self._chat_display.see(tk.END)
        self._chat_display.config(state="disabled")

        if auto_start:
            # Use the same one-shot callback so a manual click cannot load twice.
            self.root.after(2000, apply_once)

    def _on_manual_load_steps(self):
        """Load steps only from the most recent assistant reply."""
        response = str(getattr(self, "_last_chat_response", "") or "").strip()
        if not response:
            messagebox.showinfo("Load Steps", "There is no recent assistant reply to load steps from.")
            return

        steps = self._extract_steps_from_text(response)
        
        if steps:
            self._apply_steps_from_chat(json.dumps(steps), auto_start=False)
        else:
            messagebox.showinfo(
                "Load Steps",
                "No steps were found in the latest assistant reply. Ask it for a numbered list or a JSON list of prompts.",
            )

    def _append_chat(self, text: str, tag: str = ""):
        """Append text to the chat display"""
        self._chat_display.config(state="normal")
        if tag:
            self._chat_display.insert(tk.END, text, tag)
        else:
            self._chat_display.insert(tk.END, text)
        self._chat_display.see(tk.END)
        self._chat_display.config(state="disabled")

    def _clear_chat(self):
        """Clear chat history and display"""
        self.chatbot.clear_history()
        self._last_chat_response = ""
        self._chat_display.config(state="normal")
        self._chat_display.delete("1.0", tk.END)
        self._chat_display.config(state="disabled")
        self._append_chat("Chat cleared. Ready for new conversation.\n\n", "system")

    def _ai_generate_workflow(self, task_override: str = None):
        """Send task to AI and process response into steps"""
        if not self.chatbot.is_ready:
            self._append_chat("⚠️ AI Chatbot not ready.\n\n", "error")
            return

        task = task_override
        if not task:
            task = self._chat_input.get("1.0", tk.END).strip()
            
        # Fallback to last message if empty
        if not task:
            history = self.chatbot.get_history()
            user_msgs = [m["content"] for m in history if m["role"] == "user"]
            if user_msgs:
                task = user_msgs[-1]
        
        if not task:
            self._append_chat("⚠️ Please describe the workflow in the chat first.\n\n", "error")
            if not self._chat_panel_visible: self._toggle_chat_panel()
            return

        self._chat_input.delete("1.0", tk.END)
        self._append_chat(f"You: Generate workflow for: {task}\n", "user")
        self._chat_status_var.set("🤔 Generating...")

        def handle_generate(reply: str):
            try:
                steps_data = self._extract_steps_from_text(reply)
                
                if not steps_data:
                    return

                # Check if we should use existing workflow or create new
                target_wf = None
                is_new = False
                
                if (self._active_workflow and (not self._active_workflow.steps or 
                    messagebox.askyesno("Update Workflow", f"Add generated steps to '{self._active_workflow.name}'? (No will create a new workflow)"))):
                    target_wf = self._active_workflow
                else:
                    target_wf = Workflow(name=f"Gen: {task[:15]}", description=task)
                    self._all_workflows[target_wf.name] = target_wf
                    is_new = True

                for step_data in steps_data:
                    prompt_val = ""
                    name_val = "Step"
                    
                    if isinstance(step_data, str):
                        # Try to extract name from "1. Name: Prompt" or "Name: Prompt"
                        cleaned_step = step_data.strip()
                        if ":" in cleaned_step:
                            parts = cleaned_step.split(":", 1)
                            name_part = parts[0].strip()
                            prompt_val = parts[1].strip()
                            
                            # Strip "1. " or "Step 1: " from name
                            if "." in name_part:
                                name_part = name_part.split(".", 1)[1].strip()
                            if name_part.lower().startswith("step"):
                                # If it's literally just "Step 1", keep it simple
                                pass
                            name_val = name_part[:30]
                        else:
                            prompt_val = cleaned_step
                    elif isinstance(step_data, dict):
                        prompt_val = step_data.get("prompt", step_data.get("text", ""))
                        name_val = step_data.get("name", "Step")
                    
                    if prompt_val:
                        target_wf.add_step(WorkflowStep(name=name_val, prompt=prompt_val))
                
                def update_ui():
                    if not target_wf.steps:
                        return # The Chat Load button will be there as backup

                    self._select_workflow(target_wf.name)
                    # We don't append a message here anymore because 
                    # _on_chat_response (on_response) now always runs first
                    # and adds the bot's reply and the "Load" button.
                    self._chat_status_var.set("🟢 Ready")
                
                self.root.after(0, update_ui)
                
            except Exception as e:
                self.root.after(0, self._append_chat, f"❌ Failed to parse generated steps: {e}\n  Response preview: {reply[:100]}...\n\n", "error")
                self.root.after(0, self._chat_status_var.set, "🟢 Ready")

        self.chatbot.generate_workflow_prompts(task, callback=handle_generate)

    def _on_sync_project(self):
        """Scan project for README, TODO, CHANGELOG and sync to AI"""
        if self._get_selected_editor_key() == "google_ai_studio":
            messagebox.showinfo("Cloud Target", "Google AI Studio is a cloud web workspace. Local project directory sync is not applicable.")
            return
        project_path = self._project_var.get().strip()
        if not project_path or not os.path.isdir(project_path):
            messagebox.showwarning("Sync Project", "Please select a valid project directory first.")
            return
            
        self._append_chat("🔍 Scanning project for context (README, TODO, CHANGELOG)...\n", "system")
        
        context_parts = []
        target_files = [
            "README.md", "TODO.md", "CHANGELOG.md", 
            "decisions.md", "plan.md", "roadmap.md",
            "readme.md", "todo.md", "changelog.md"
        ]
        
        found_any = False
        for filename in target_files:
            file_path = os.path.join(project_path, filename)
            if os.path.isfile(file_path):
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        content = f.read().strip()
                        if content:
                            context_parts.append(f"--- FILE: {filename} ---\n{content}\n")
                            found_any = True
                except Exception as e:
                    self._append_chat(f"⚠️ Error reading {filename}: {e}\n", "error")
        
        if found_any:
            full_context = "\n".join(context_parts)
            self.chatbot.set_project_context(full_context)
            self._append_chat("✅ Project context synced! AI now knows your README, TODO, and CHANGELOG.\n\n", "system")
            self._chat_status_var.set("🟢 Project Synced")
        else:
            self._append_chat("❓ No README, TODO, or CHANGELOG files found in project root.\n\n", "system")

    def _ai_refine_prompt(self, index: int = 0):
        """Ask AI to refine a specific step's prompt"""
        if not self.chatbot.is_ready:
            self._append_chat("⚠️ AI Chatbot not ready.\n\n", "error")
            return

        if not self._active_workflow or not (0 <= index < len(self._active_workflow.steps)):
            self._append_chat("⚠️ Invalid step selected for refinement.\n\n", "error")
            return

        step = self._active_workflow.steps[index]
        self._append_chat(f"You: Refine Step {index+1}: \"{step.name}\"\n", "user")
        
        if not self._chat_panel_visible:
            self._toggle_chat_panel()

        def handle_refine(reply: str):
            def update_ui():
                self._active_workflow.steps[index].prompt = reply.strip()
                self._render_steps()
                self._append_chat(f"🤖 I've updated Step {index+1} in the workflow editor! ✨\n\n", "bot")
                self._chat_status_var.set("🟢 Ready")
            self.root.after(0, update_ui)

        self.chatbot.refine_prompt(step.prompt, callback=handle_refine)


def main():
    root = tk.Tk()

    # Set icon if available
    try:
        root.iconbitmap(default="")
    except Exception:
        pass

    app = AutoPromptGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
