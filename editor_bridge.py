#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Editor Bridge -- Sends prompts to AI coding editors.
Supports clipboard paste, task-file drop, auto-interact, and process launching.
"""

import os
import json
import subprocess
import time
import shutil
import threading
import uuid
import re
import unicodedata
from pathlib import Path
from typing import Optional, List, Dict, Callable, Tuple, Any
from datetime import datetime
import logging

# OCR / Visual / Context modules — imported lazily or encapsulated to avoid hangs on Windows
_cv2 = None
_np = None
_AntigravityVisualDetector = None
_ContextAnalyzer = None

def get_cv2():
    global _cv2
    if _cv2 is None:
        try:
            import cv2
            _cv2 = cv2
        except ImportError:
            pass
    return _cv2

def get_np():
    global _np
    if _np is None:
        try:
            import numpy as np
            _np = np
        except ImportError:
            pass
    return _np

def get_visual_detector_class():
    global _AntigravityVisualDetector
    if _AntigravityVisualDetector is None:
        try:
            from visual_detector import AntigravityVisualDetector
            _AntigravityVisualDetector = AntigravityVisualDetector
        except ImportError:
            class StubDetector:
                _last_state = "unknown"
                def is_generating(self, hwnd=None): return False
            _AntigravityVisualDetector = StubDetector
    return _AntigravityVisualDetector

def get_context_analyzer_class():
    global _ContextAnalyzer
    if _ContextAnalyzer is None:
        try:
            from context_analyzer import ContextAnalyzer
            _ContextAnalyzer = ContextAnalyzer
        except ImportError:
            class StubAnalyzer:
                def __init__(self, path=None): self.project_path = path
                def enhance_prompt(self, prompt): return prompt
            _ContextAnalyzer = StubAnalyzer
    return _ContextAnalyzer

logger = logging.getLogger(__name__)

try:
    from playwright_browser_manager import get_playwright_manager, is_google_ai_studio_quota_error
except ImportError:
    get_playwright_manager = None
    is_google_ai_studio_quota_error = lambda _message: False


class EditorBridge:
    """Bridge to interact with AI coding editors"""

    _window_assignment_lock = threading.RLock()
    _window_assignments: Dict[str, int] = {}
    _window_assignment_paths: Dict[str, str] = {}
    _interaction_locks: Dict[Any, threading.RLock] = {}

    EDITORS = {
        "antigravity": {
            "display": "Antigravity IDE",
            "process_names": ["antigravity", "antigravity.exe", "Antigravity.exe"],
            "task_dir": ".gemini",
            "task_file": "task.md",
            "icon": "⚡",
            "chat_hotkey": "",
            "thinking_keywords": ["thinking", "generating", "loading", "processing", "researching", "waiting", "input"],
        },
        "windsurf": {
            "display": "Windsurf",
            "process_names": ["windsurf", "Windsurf.exe", "Code.exe"],
            "task_dir": ".windsurf/tasks",
            "task_file": "auto_prompt_task.md",
            "icon": "🌊",
            "chat_hotkey": "ctrl+l",  # open Cascade chat
            "chat_command": "",
            "command_palette_hotkey": "",
            "thinking_keywords": ["thinking", "generating", "writing", "cascade"],
        },
        "windsurf_next": {
            "display": "Windsurf Next",
            "process_names": ["WindsurfNext.exe", "windsurf-next.exe", "Windsurf.exe", "Code.exe"],
            "task_dir": ".windsurf/tasks",
            "task_file": "auto_prompt_task.md",
            "icon": "🌊",
            "chat_hotkey": "ctrl+l",
            "thinking_keywords": ["thinking", "generating", "writing", "cascade"],
        },
        "cursor": {
            "display": "Cursor",
            "process_names": ["cursor", "Cursor.exe"],
            "task_dir": ".cursor",
            "task_file": "task.md",
            "icon": "🔮",
            "chat_hotkey": "ctrl+l",  # open chat
            "chat_command": "",
            "command_palette_hotkey": "",
            "thinking_keywords": ["thinking", "generating", "loading"],
        },
        "vscode": {
            "display": "VS Code",
            "process_names": ["Code.exe", "code.exe", "Visual Studio Code"],
            # VS Code doesn't watch a task folder by default; fall back to clipboard/file drop
            "task_dir": "",
            "task_file": "",
            "icon": "⌨️",
            # Chat shortcut on Windows (user can remap in VS Code)
            "chat_hotkey": "ctrl+alt+i",
            # Optional: use Command Palette to open the right panel
            "chat_command": "",
            "command_palette_hotkey": "ctrl+shift+p",
            "thinking_keywords": ["processing", "generating", "working"],
        },
        "codex": {
            "display": "Codex",
            "process_names": ["Codex.exe", "codex.exe", "codex", "OpenAI Codex.exe", "OpenAI.Codex.exe", "ChatGPT.exe"],
            "task_dir": "",
            "task_file": "",
            "icon": "C",
            "chat_hotkey": "ctrl+l",
            "chat_command": "",
            "command_palette_hotkey": "ctrl+shift+p",
            "thinking_keywords": ["processing", "generating", "working", "thinking", "busy"],
        },
        "clipboard": {
            "display": "Clipboard Only",
            "process_names": [],
            "task_dir": "",
            "task_file": "",
            "icon": "📋",
            "chat_hotkey": "",
            "thinking_keywords": [],
        },
        "groq": {
            "display": "Groq AI (API Only)",
            "process_names": [],
            "task_dir": "",
            "task_file": "",
            "icon": "⚡",
            "chat_hotkey": "",
            "thinking_keywords": ["thinking", "generating"],
        },
        "google_ai_studio": {
            "display": "Google AI Studio",
            "process_names": ["chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"],
            "task_dir": "",
            "task_file": "",
            "icon": "G",
            "chat_hotkey": "", # Browser-based, usually just focus and type
            "thinking_keywords": ["thinking", "generating", "working"],
            "url": "https://aistudio.google.com/"
        },
        "gemini": {
            "display": "Gemini",
            "process_names": [],
            "task_dir": "",
            "task_file": "",
            "icon": "G",
            "chat_hotkey": "",
            "thinking_keywords": [],
            "url": "https://gemini.google.com/app",
        },
        "youtube_studio": {
            "display": "YouTube Studio",
            "process_names": [],
            "task_dir": "",
            "task_file": "",
            "icon": "▶",
            "chat_hotkey": "",
            "thinking_keywords": [],
            "url": "https://studio.youtube.com/",
        },
    }

    def __init__(self, project_path: str = None, editor: str = "antigravity", browser_session_id: str = None):
        self._project_path = Path(project_path).resolve() if project_path else Path.cwd().resolve()
        self._editor = editor if editor in self.EDITORS else "antigravity"
        self.browser_session_id = browser_session_id or f"editor-{uuid.uuid4().hex}"
        self._mode = "clipboard"  # clipboard | file_drop | terminal | auto_interact
        self._auto_focus = True
        self.use_ocr_click = True
        self.refresh_before_step = False  # Keep the AI Studio chat session alive between workflow steps
        self.auto_rotate_model = True    # Auto-switch to another available model if quota is exceeded
        self.auto_republish_test = False  # Publishing is manual unless explicitly enabled in settings
        self.configured_browser_url = ""
        self._media_workflow = None
        self.detected_browser_url = ""   # Stores last detected browser URL
        self.last_ai_studio_error = None # Stores last detected Google AI Studio error
        self._model_rotation_count = 0
        self._ai_studio_prompt_count = 0
        self._ai_studio_quota_switch_count = 0
        self._ai_studio_current_model = ""
        self._pre_prompt_errors = set()
        self._log_history: List[Dict] = []
        self._antigravity_new_conversation_required = True
        self._antigravity_project_id = ""
        self._antigravity_conversation_id = ""
        self._antigravity_message_input = None
        self._antigravity_expected_user_message_count = None
        self._antigravity_wait_baseline = None
        self._antigravity_resume_mode = False
        self._antigravity_last_submitted_prompt = None
        self._antigravity_target_lock = threading.RLock()

        # Auto-interact settings
        self._completion_timeout = 2700  # Allow long AI Studio builds up to 45 minutes
        self._poll_interval = 2.0  # seconds between completion checks
        self._post_completion_delay = 2.0  # cooldown after AI finishes
        self._cancel_wait = threading.Event()  # to cancel waiting early
        self._last_allow_time = 0.0  # limit frequency of check_and_allow

        # Status callback for GUI live updates
        self.on_status_change: Optional[Callable[[str, str], None]] = None  # (status, detail)

        # CodeX Smart Prompt Detection State
        self._codex_last_title = ""
        self._codex_stable_start = 0.0
        self._codex_last_pulse = 0.0

        # Autopilot Enhancements (lazy instantiated during send/wait)
        self._visual_detector = None
        self._context_analyzer = None
        self.use_autopilot_context = False

    def begin_workflow(self, *, resume: bool = False) -> None:
        """Reset the Antigravity chat target for a new run, preserving it on resume."""
        if self._editor in ("gemini", "youtube_studio"):
            if self._media_workflow is None:
                raise RuntimeError("Configure the media workflow before starting.")
            self._media_workflow.begin(resume=resume)
            return
        if self._editor != "antigravity":
            return
        with self._antigravity_target_lock:
            self._antigravity_new_conversation_required = not resume
            self._antigravity_resume_mode = bool(resume)
            if not resume:
                self._antigravity_project_id = ""
                self._antigravity_conversation_id = ""
                self._antigravity_message_input = None
                self._antigravity_expected_user_message_count = None
                self._antigravity_wait_baseline = None
                self._antigravity_last_submitted_prompt = None

    def configure_media(self, *, gemini, youtube, output, model, audience,
                        browser="Chrome", visibility="public", target_changed=None):
        from media_workflow import MediaWorkflow
        self._media_workflow = MediaWorkflow(
            self.browser_session_id, gemini=gemini, youtube=youtube, output=output,
            model=model, audience=audience, browser=browser, visibility=visibility,
            status=self._emit_status, cancel=self._cancel_wait,
            target_changed=target_changed,
        )
        return self._media_workflow

    def execute_media_step(self, step, prompt, *, final=False):
        if self._media_workflow is None:
            raise RuntimeError("Configure the media workflow before starting.")
        # Media workflows are self-starting.  Connect in the engine worker
        # immediately before the authored step instead of requiring a separate
        # GUI button click (or allowing Step 1 to race ahead disconnected).
        from media_workflow import infer_media_step
        media_kind = infer_media_step(prompt)
        service = "youtube" if self._editor == "youtube_studio" or media_kind == "upload" else "gemini"
        already_saved = media_kind == "upload" and bool(self._media_workflow.manifest.get("upload_saved"))
        if not already_saved and (service == "gemini" or media_kind == "upload" or final):
            self._emit_status("connecting", f"Opening {service} in the managed browser before this step.")
            self._media_workflow.connect(service)
        return self._media_workflow.execute_auto(
            prompt, final=final, service=service
        )

    @property
    def visual_detector(self):
        if self._visual_detector is None:
            v_class = get_visual_detector_class()
            self._visual_detector = v_class()
        return self._visual_detector

    @property
    def context_analyzer(self):
        if self._context_analyzer is None:
            c_class = get_context_analyzer_class()
            self._context_analyzer = c_class(self._project_path)
        return self._context_analyzer

    @property
    def project_path(self) -> Path:
        return self._project_path

    @project_path.setter
    def project_path(self, value):
        previous_path = str(self._project_path.resolve()) if getattr(self, "_project_path", None) else ""
        if value:
            try:
                self._project_path = Path(value).resolve()
            except Exception:
                self._project_path = Path.cwd().resolve()
        else:
            self._project_path = Path.cwd().resolve()
        new_path = str(self._project_path)
        if previous_path and os.path.normcase(previous_path) != os.path.normcase(new_path):
            if hasattr(self, "_antigravity_target_lock"):
                with self._antigravity_target_lock:
                    with self._window_assignment_lock:
                        self._window_assignments.pop(self.browser_session_id, None)
                        self._window_assignment_paths.pop(self.browser_session_id, None)
                    self._antigravity_new_conversation_required = True
                    self._antigravity_project_id = ""
                    self._antigravity_conversation_id = ""
                    self._antigravity_message_input = None
                    self._antigravity_expected_user_message_count = None
                    self._antigravity_wait_baseline = None
                    self._antigravity_resume_mode = False
                    self._antigravity_last_submitted_prompt = None
            else:
                with self._window_assignment_lock:
                    self._window_assignments.pop(self.browser_session_id, None)
                    self._window_assignment_paths.pop(self.browser_session_id, None)
        # Update context analyzer path if it was already instantiated
        if self._context_analyzer is not None:
            self._context_analyzer.project_path = self._project_path

    @property
    def editor(self) -> str:
        return self._editor

    @editor.setter
    def editor(self, value: str):
        if value in self.EDITORS:
            self._editor = value

    @property
    def supported_editors(self) -> List[str]:
        return list(self.EDITORS.keys())

    @property
    def editor_display_name(self) -> str:
        return self.EDITORS[self._editor]["display"]

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_connected(self) -> bool:
        """Report a real automation connection, not merely a matching window."""
        # If not a web browser or specialized target, fallback to generic running check
        if self._editor not in ["google_ai_studio"]:
            return self.is_editor_running()

        if get_playwright_manager:
            try:
                pw = get_playwright_manager(self.browser_session_id)
                state = pw.get_chat_status()
                if state.get("connected") and state.get("is_ai_studio"):
                    self.detected_browser_url = state.get("url", "")
                    return True
            except Exception:
                pass
        return False

    @mode.setter
    def mode(self, value: str):
        if value in ("clipboard", "file_drop", "terminal", "auto_interact"):
            self._mode = value

    def _log(self, message: str, status: str = "info"):
        """Internal logging with history and callback"""
        timestamp = datetime.now().isoformat()
        entry = {"timestamp": timestamp, "status": status, "message": message}
        self._log_history.append(entry)
        logger.info(f"[{status.upper()}] {message}")
        if self.on_status_change:
            self.on_status_change(status, message)

    def send_prompt(self, prompt: str) -> str:
        """Send a prompt to the selected editor using the configured mode"""
        timestamp = datetime.now().isoformat()

        try:
            # Codex — use CLI if mode is 'terminal', otherwise standard GUI paths
            if self._editor == "codex" and self._mode == "terminal":
                result = self._send_via_codex_cli(prompt)
            elif self._mode == "clipboard":
                result = self._send_via_clipboard(prompt)
            elif self._mode == "file_drop":
                result = self._send_via_file_drop(prompt)
            elif self._mode == "terminal":
                result = self._send_via_terminal(prompt)
            elif self._mode == "auto_interact":
                result = self._send_via_auto_interact(prompt)
            else:
                result = self._send_via_clipboard(prompt)

            self._log_history.append({
                "timestamp": timestamp,
                "editor": self._editor,
                "mode": self._mode,
                "prompt_preview": prompt[:100],
                "status": "sent",
                "result": result,
            })

            return result

        except Exception as e:
            error_msg = f"Failed to send prompt: {e}"
            self._log_history.append({
                "timestamp": timestamp,
                "editor": self._editor,
                "mode": self._mode,
                "prompt_preview": prompt[:100],
                "status": "error",
                "result": error_msg,
            })
            raise RuntimeError(error_msg)

    def send_and_wait(self, prompt: str) -> str:
        """Run one complete interaction without interleaving prompts in a shared editor window."""
        if self._editor == "google_ai_studio":
            # Studio automation is DOM-only. Never fall through to OS window
            # detection when CDP is unavailable; report the real connection error.
            return self._send_and_wait_locked(prompt)
        hwnd = self._find_editor_window()
        with self._interaction_lock(hwnd):
            return self._send_and_wait_locked(prompt)

    @staticmethod
    def _normalize_antigravity_prompt(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", str(text or ""))
        normalized = re.sub(r"[^\w]+", " ", normalized, flags=re.UNICODE)
        return re.sub(r"\s+", " ", normalized).strip().casefold()

    def _resume_matching_antigravity_turn(self, prompt: str):
        """Attach to a submitted matching turn on Resume instead of sending it twice."""
        if self._editor != "antigravity" or not getattr(self, "_antigravity_resume_mode", False):
            return None

        wanted = self._normalize_antigravity_prompt(prompt)
        if not wanted:
            return None

        previous_expected_count = getattr(
            self, "_antigravity_expected_user_message_count", None
        )
        self._antigravity_expected_user_message_count = None
        try:
            # Resume must be allowed to reconnect to the current chat even
            # when the submitted pending turn incremented its message count.
            hwnd = self._ensure_antigravity_workflow_target()
        except Exception:
            self._antigravity_expected_user_message_count = previous_expected_count
            raise
        snapshot = self._antigravity_conversation_snapshot(hwnd)
        if snapshot is None:
            raise RuntimeError(
                "Could not inspect Antigravity's current chat while resuming. "
                "The prompt was not resent to avoid duplicating an in-progress step."
            )

        latest_user_text = self._normalize_antigravity_prompt(
            snapshot.get("latest_user_text", "")
        )
        if latest_user_text != wanted:
            return None

        baseline = getattr(self, "_antigravity_wait_baseline", None)
        try:
            current_user_count = int(snapshot.get("user_count", 0))
        except (TypeError, ValueError):
            current_user_count = 0
        try:
            baseline_user_count = int(baseline.get("user_count", -1)) if isinstance(baseline, dict) else -1
        except (TypeError, ValueError):
            baseline_user_count = -1
        try:
            action_count = int(snapshot.get("response_action_count", 0))
        except (TypeError, ValueError):
            action_count = 0
        if not isinstance(baseline, dict) or baseline_user_count >= current_user_count:
            baseline = {
                "user_count": max(0, current_user_count - 1),
                "response_action_count": max(0, action_count - 3),
                "background_task_count": snapshot.get("background_task_count"),
            }
        self._antigravity_wait_baseline = baseline
        self._antigravity_expected_user_message_count = current_user_count
        self._antigravity_last_submitted_prompt = prompt
        self._log(
            "Resume matched the pending step to the latest Antigravity message; "
            "continuing its completion check without resending.",
            "info",
        )
        self._emit_status(
            "waiting",
            "Found this step already submitted in Antigravity; checking its existing response without resending.",
        )
        return (
            "♻️ Existing Antigravity prompt found; resumed its response without resending",
            self._wait_for_completion(),
        )

    def _send_and_wait_locked(self, prompt: str) -> str:
        """
        Convenience method for auto_interact: send and block until done.
        Returns only after the conversation is confirmed done.
        """
        # Workflow steps must remain exactly as authored. In particular, do
        # not prepend README/Git context here: that creates an extra, repeated
        # <project_context> message in Antigravity and can desynchronize step
        # boundaries. Context collection remains available to explicit UI
        # features, but never alters a submitted workflow prompt.
        old_mode = self.mode
        self.mode = "auto_interact"
        if self._cancel_wait.is_set():
            return "Workflow cancelled before the next prompt was sent."

        # Codex — use CLI if mode is 'terminal', otherwise standard GUI paths
        if self._editor == "codex" and self._mode == "terminal":
            self._emit_status("typing", "Running Codex CLI with prompt...")
            result = self._send_via_codex_cli(prompt)
            self._emit_status("done", "Codex CLI finished")
            return result

        # Keep browser steps sequential. Query the live DOM and wait for the current
        # response; do not run UIA/OCR before sending to Google AI Studio.
        if self._editor == "google_ai_studio" and get_playwright_manager:
            try:
                pw = get_playwright_manager(self.browser_session_id)
                if pw.is_connected():
                    gen_check = pw.get_chat_status()
                    self._verify_studio_target(pw, gen_check)
                    if gen_check.get("is_generating"):
                        running = gen_check.get("status_text") or "active generation"
                        detail = f"Previous AI Studio response is still running ({running}). Waiting before the next step."
                        self._log(detail, "info")
                        self._emit_status("waiting", detail)
                        wait_res = pw.wait_for_completion(
                            timeout_s=max(getattr(self, "_completion_timeout", 2700), 2700),
                            status_callback=self._emit_status,
                            cancel_event=self._cancel_wait,
                            auto_rotate=getattr(self, "auto_rotate_model", True),
                        )
                        if wait_res == "cancelled":
                            return "Wait cancelled"
                        if wait_res == "retry_with_new_model":
                            chat = pw.get_chat_status()
                            model = chat.get("last_model") or chat.get("model") or "a lower model"
                            return (
                                f"error: The previous AI Studio response hit quota and switched to {model}. "
                                "This workflow stopped before sending the next step so it cannot skip unfinished work."
                            )
                        if wait_res == "timeout":
                            return "error: The previous AI Studio response did not finish before the timeout."
                        if wait_res.startswith("error:"):
                            return wait_res
                    elif pw.continue_pending_plan(status_callback=self._emit_status):
                        detail = "AI Studio has a pending App Builder plan. Proceeding before sending the next workflow step."
                        self._log(detail, "info")
                        wait_res = pw.wait_for_completion(
                            timeout_s=max(getattr(self, "_completion_timeout", 2700), 2700),
                            status_callback=self._emit_status,
                            cancel_event=self._cancel_wait,
                            auto_rotate=getattr(self, "auto_rotate_model", True),
                        )
                        if wait_res == "cancelled":
                            return "Wait cancelled"
                        if wait_res == "retry_with_new_model":
                            chat = pw.get_chat_status()
                            model = chat.get("last_model") or chat.get("model") or "a lower model"
                            return (
                                f"error: The pending AI Studio plan hit quota and switched to {model}. "
                                "This workflow stopped before sending the next step."
                            )
                        if wait_res == "timeout":
                            return "error: The pending AI Studio plan did not finish before the timeout."
                        if wait_res.startswith("error:"):
                            return wait_res
            except Exception as exc:
                message = f"Could not confirm the previous AI Studio conversation state: {exc}"
                self._emit_status("error", message)
                return f"error: {message}"

        # AI Studio refresh is opt-in and disabled by the Portfolio settings.

        self._emit_status("typing", "Typing prompt into editor...")

        # Send the prompt into editor chat (with automated model rotation retry support)
        max_model_retries = 12  # hard safety cap; model rotation itself never wraps upward
        retry_count = 0
        send_result = ""
        done = ""
        resumed_result = None

        if self._editor == "antigravity" and getattr(self, "_antigravity_resume_mode", False):
            try:
                resumed_result = self._resume_matching_antigravity_turn(prompt)
            except Exception as exc:
                self._antigravity_resume_mode = False
                message = f"Could not safely resume the existing Antigravity step: {exc}"
                self._log(message, "error")
                return f"error: {message}"
            self._antigravity_resume_mode = False
            if resumed_result is not None:
                send_result, done = resumed_result

        if resumed_result is None:
            while retry_count <= max_model_retries:
                if self._cancel_wait.is_set():
                    return "⏹ Wait cancelled"

                send_result = self._send_via_auto_interact(prompt, retrying_after_quota=retry_count > 0)
                if self._cancel_wait.is_set():
                    return f"{send_result} → Workflow cancelled by user."
                if self._editor == "google_ai_studio":
                    self._ai_studio_prompt_count += 1

                self._emit_status("waiting", "Waiting for AI to finish...")
                done = self._wait_for_completion()

                if done == "retry_with_new_model":
                    retry_count += 1
                    self._emit_status("typing", f"🔄 Model rotated. Retrying prompt (attempt {retry_count}/{max_model_retries})...")
                    self._log(f"Quota exceeded: Auto-rotated model, retrying prompt ({retry_count}/{max_model_retries})...", "warning")
                    if self._cancel_wait.wait(timeout=1.5):
                        return f"{send_result} → Workflow cancelled by user."
                    continue

                break

        if done == "cancelled":
            return f"{send_result} → ⏹ Wait cancelled"
        elif done == "timeout":
            return f"{send_result} → ⚠️ Timed out after {self._completion_timeout}s"
        elif done == "retry_with_new_model":
            return f"{send_result} → ❌ Quota exceeded on all available models"
        elif done and done.startswith("error:"):
            return f"{send_result} → ❌ {done}"

        if done == "done" and self._editor == "antigravity":
            self._antigravity_last_submitted_prompt = None

        # Step 3: Post-completion cooldown
        self._emit_status("cooldown", f"AI done. Cooling down {self._post_completion_delay}s...")
        if self._cancel_wait.wait(timeout=self._post_completion_delay):
            return f"{send_result} → Workflow cancelled by user."

        self._emit_status("done", "Step complete")
        return f"{send_result} → ✅ AI conversation completed"

    def cancel_wait(self):
        """Cancel the current workflow wait and stop an active Studio response."""
        self._cancel_wait.set()
        if self._editor == "google_ai_studio" and get_playwright_manager:
            def _stop_studio_generation():
                try:
                    pw = get_playwright_manager(self.browser_session_id)
                    if pw.is_connected():
                        pw.stop_generation()
                except Exception as exc:
                    logger.debug("Could not stop the active AI Studio response: %s", exc)

            threading.Thread(target=_stop_studio_generation, daemon=True).start()

    def reset_cancel_wait(self):
        """Clear cancellation only when a new workflow is explicitly started."""
        self._cancel_wait.clear()

    def _emit_status(self, status: str, detail: str):
        """Notify the GUI of status changes"""
        if self.on_status_change:
            try:
                self.on_status_change(status, detail)
            except Exception:
                pass

    @staticmethod
    def _format_ai_studio_usage(state: Dict[str, Any]) -> str:
        parts = [f"AI Studio · {state.get('model') or 'model unknown'}"]
        parts.append(f"steps sent: {state.get('submitted', 0)}")
        parts.append(f"quota switches: {state.get('quota_switches', 0)}")
        if state.get("usage_text"):
            parts.append(state["usage_text"])
        return " | ".join(parts)

    def _send_with_playwright(self, pw, prompt: str, state=None, *, retrying_after_quota=False) -> str:
        state = state or pw.get_chat_status()
        remaining = state.get("usage_remaining")
        # The previous model's quota message can remain in the transcript after a
        # verified switch. Give the new model this retry before rotating again.
        if self.auto_rotate_model and not retrying_after_quota and remaining is not None and remaining <= 1:
            self._emit_status("typing", f"Only {remaining} AI Studio request(s) remain on this model. Switching before send...")
            if pw.rotate_model():
                self._ai_studio_quota_switch_count += 1
                try:
                    state = pw.get_chat_status()
                    self._ai_studio_current_model = state.get("last_model") or state.get("model", "")
                    if self._ai_studio_current_model:
                        state["model"] = self._ai_studio_current_model
                except Exception:
                    pass
                self._emit_status("waiting", self._format_ai_studio_usage(state))
        return pw.send_prompt(prompt, cancel_event=self._cancel_wait, state=state)

    def _verify_studio_target(self, pw, state: Dict[str, Any]) -> None:
        if self.configured_browser_url and not pw.matches_target(self.configured_browser_url, state.get("url", "")):
            raise RuntimeError("Click Connect / Open Studio to open the URL saved for this workflow.")
        if self.configured_browser_url and state.get("requires_login"):
            raise RuntimeError("Sign in to Google AI Studio in the connected browser and try again.")

    def _send_via_clipboard(self, prompt: str) -> str:
        """Copy prompt to clipboard and optionally focus editor"""
        try:
            # Use a cross-platform clipboard approach
            # On Windows, use subprocess with clip
            process = subprocess.Popen(
                ["clip"],
                stdin=subprocess.PIPE,
                shell=True,
            )
            process.communicate(input=prompt.encode("utf-16le"))

            result = f"✅ Prompt copied to clipboard ({len(prompt)} chars)"

            # Try to focus the editor window
            if self._auto_focus:
                self._try_focus_editor()

            return result

        except Exception as e:
            # Fallback: try tkinter clipboard
            try:
                import tkinter as tk
                temp_root = tk.Tk()
                temp_root.withdraw()
                temp_root.clipboard_clear()
                temp_root.clipboard_append(prompt)
                temp_root.update()
                temp_root.destroy()
                return f"✅ Prompt copied to clipboard ({len(prompt)} chars)"
            except Exception:
                return f"⚠️ Clipboard copy failed: {e}. Prompt saved to file instead."

    def _send_via_file_drop(self, prompt: str) -> str:
        """Write prompt to a task file that the editor can pick up"""
        editor_config = self.EDITORS[self._editor]
        task_dir = editor_config.get("task_dir", "")

        if not task_dir:
            return self._send_via_clipboard(prompt)

        full_task_dir = self.project_path / task_dir
        full_task_dir.mkdir(parents=True, exist_ok=True)

        task_file = full_task_dir / editor_config["task_file"]
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        content = f"""# Auto-Prompt Task
> Generated: {timestamp}
> Editor: {editor_config['display']}

## Task

{prompt}

---
*Auto-generated by MyCircle Auto-Prompt Workflow Engine*
"""

        task_file.write_text(content, encoding="utf-8")

        # Also create a trigger file that some editors watch
        trigger_file = full_task_dir / ".auto_prompt_trigger"
        trigger_file.write_text(timestamp, encoding="utf-8")

        return f"✅ Task written to {task_file.relative_to(self.project_path)}"

    def _send_via_terminal(self, prompt: str) -> str:
        """Send prompt via terminal / stdin pipe (for CLI-based editors)"""
        # Write to a temp prompt file
        prompt_file = self._project_path / ".auto_prompt_current.txt"
        prompt_file.write_text(prompt, encoding="utf-8")

        return f"✅ Prompt saved to {prompt_file.name} for terminal ingestion"

    def _try_focus_editor(self):
        """Try to focus the editor window using Windows APIs"""
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32

            editor_config = self.EDITORS[self._editor]
            process_names = editor_config.get("process_names", [])

            found_hwnd = self._find_editor_window()

            if found_hwnd:
                user32.SetForegroundWindow(found_hwnd)
                logger.info(f"Focused editor window: {self._editor}")

        except Exception as e:
            logger.debug(f"Could not auto-focus editor: {e}")

    def is_editor_running(self) -> bool:
        """Check if the selected editor process is running"""
        process_names = self._get_process_names()

        if not process_names:
            return True  # clipboard mode always available

        try:
            output = subprocess.check_output(
                ["tasklist", "/FI", "STATUS eq RUNNING"],
                shell=True, text=True, stderr=subprocess.DEVNULL
            )
            for pname in process_names:
                if pname.lower() in output.lower():
                    return True
        except Exception:
            pass

        return False

    def launch_editor(self, workspace_path: str = None) -> bool:
        """Attempt to launch the selected editor"""
        target = workspace_path or str(self._project_path)

        accessibility_flag = "--force-renderer-accessibility"
        launch_commands = {
            "antigravity": ["antigravity", "--new-window", accessibility_flag, target],
            "windsurf": ["windsurf", accessibility_flag, target],
            "windsurf_next": ["windsurf-next", accessibility_flag, target],
            "cursor": ["cursor", accessibility_flag, target],
            "vscode": ["code", accessibility_flag, target],
            "codex": ["codex", "--cd", target],
            "google_ai_studio": None,
        }

        cmd = launch_commands.get(self._editor)
        if not cmd and self._editor != "google_ai_studio":
            return False

        try:
            # Handle Web/URL based editors
            if self._editor == "google_ai_studio":
                if not get_playwright_manager:
                    raise RuntimeError("Google AI Studio requires the Playwright browser engine.")
                pw = get_playwright_manager(self.browser_session_id)
                url = workspace_path or self.configured_browser_url or "https://aistudio.google.com/"
                if not pw.launch_ai_studio_browser(url):
                    raise RuntimeError(pw.get_connection_error() or "The saved Studio URL could not be opened.")
                return True

            if self._editor == "codex":
                existing_hwnd = self._find_editor_window()
                if existing_hwnd:
                    self._try_focus_editor()
                    return True
                
                # Try to launch the GUI app via AppID (UWP)
                try:
                    # Try to launch OpenAI Codex UWP app
                    appid = "OpenAI.Codex_2p2nqsd0c76g0!App"
                    self._log(f"Attempting to launch CodeX via AppID: {appid}", "info")
                    subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{appid}"], shell=False)
                    return True
                except Exception:
                    pass

                codex_env_path = os.getenv("CODEX_APP_PATH") or os.getenv("CODEX_PATH")
                if codex_env_path and os.path.isfile(codex_env_path):
                    subprocess.Popen(
                        [codex_env_path, "--cd", target],
                        shell=False,
                        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                    )
                    return True

            # Try to find the editor executable
            exe_path = shutil.which(cmd[0])
            if exe_path:
                if self._editor == "codex":
                    subprocess.Popen(
                        [exe_path, "--cd", target],
                        shell=False,
                        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                    )
                    return True
                else:
                    launch_args = cmd.copy()
                    launch_args[0] = exe_path
                    subprocess.Popen(launch_args, shell=False)
                    return True

            # Fallback: try common install paths on Windows
            common_paths = {
                "antigravity": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\antigravity\antigravity.exe"),
                ],
                "windsurf": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Windsurf\Windsurf.exe"),
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\windsurf\windsurf.exe"),
                ],
                "windsurf_next": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Windsurf Next\Windsurf Next.exe"),
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\windsurf-next\windsurf-next.exe"),
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Windsurf\Windsurf.exe"),
                ],
                "cursor": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\cursor\Cursor.exe"),
                ],
                "vscode": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"),
                ],
                "codex": [
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Codex\Codex.exe"),
                    os.path.expandvars(r"%LOCALAPPDATA%\Programs\OpenAI\Codex.exe"),
                    os.path.expandvars(r"%ProgramFiles%\Codex\Codex.exe"),
                    os.path.expandvars(r"%ProgramFiles%\OpenAI\Codex.exe"),
                    os.path.expandvars(r"%ProgramFiles(x86)%\Codex\Codex.exe"),
                    os.path.expandvars(r"%ProgramFiles(x86)%\OpenAI\Codex.exe"),
                ],
            }

            for path in common_paths.get(self._editor, []):
                if os.path.isfile(path):
                    if self._editor == "codex":
                        subprocess.Popen(
                            [path, "--cd", target],
                            shell=False,
                            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                        )
                    else:
                        launch_args = cmd.copy()
                        launch_args[0] = path
                        subprocess.Popen(launch_args, shell=False)
                    return True

            logger.warning(f"Could not find {self._editor} executable")
            return False

        except Exception as e:
            logger.error(f"Failed to launch editor: {e}")
            return False

    def _send_via_codex_cli(self, prompt: str) -> str:
        """Send prompt to the OpenAI Codex CLI (@openai/codex npm package).
        The CLI runs in the current project directory and streams output to stdout.
        """
        import shutil

        codex_exe = (
            os.getenv("CODEX_APP_PATH")
            or os.getenv("CODEX_PATH")
            or shutil.which("codex")
            or shutil.which("codex.cmd")
            # Force search in npm global bin for Windows
            or (r"C:\Users\xxixw\AppData\Roaming\npm\codex.cmd" if os.path.exists(r"C:\Users\xxixw\AppData\Roaming\npm\codex.cmd") else None)
        )

        if not codex_exe:
            logger.warning("Codex CLI not found on PATH. Falling back to clipboard.")
            return self._send_via_clipboard(prompt)

        self._emit_status("typing", "Sending prompt to Codex CLI…")

        try:
            # Codex CLI 'exec' command runs non-interactively.
            # Use --skip-git-repo-check to avoid errors if the project isn't a git repo.
            # Use --dangerously-bypass-approvals-and-sandbox is the correct flag name.
            result = subprocess.run(
                [codex_exe, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", prompt],
                cwd=str(self._project_path),
                capture_output=True,
                text=True,
                timeout=120,
            )

            output = (result.stdout or "").strip()
            errors = (result.stderr or "").strip()

            if result.returncode != 0:
                logger.warning(f"Codex CLI exited with code {result.returncode}: {errors}")
                summary = errors[:300] if errors else f"Exit code {result.returncode}"
                return f"⚠️ Codex CLI error: {summary}"

            summary = output[:500] if output else "(no output)"
            logger.info(f"Codex CLI finished: {len(output)} chars")
            return f"✅ Codex CLI completed. Response: {summary}"

        except subprocess.TimeoutExpired:
            logger.warning("Codex CLI timed out after 120s")
            return "⚠️ Codex CLI timed out (120 s)"
        except Exception as e:
            logger.error(f"Codex CLI error: {e}")
            return self._send_via_clipboard(prompt)

    def get_history(self) -> List[Dict]:
        """Return the send history"""
        return self._log_history.copy()

    def clear_history(self):
        """Clear the send history"""
        self._log_history.clear()

    @staticmethod
    def _uia_value(control) -> str:
        """Read a UIA value with a legacy accessibility fallback.

        Electron/Chromium documents can briefly expose an empty ValuePattern
        while their accessibility tree is refreshing. The legacy pattern often
        still carries the current URL during that interval.
        """
        for pattern_name in ("GetValuePattern", "GetLegacyIAccessiblePattern"):
            try:
                pattern = getattr(control, pattern_name)()
                value = str(getattr(pattern, "Value", "") or "").strip() if pattern else ""
                if value:
                    return value
            except Exception:
                continue
        return ""

    @staticmethod
    def _uia_attr(control, name: str, default=None):
        """Read a UIA property defensively; Electron providers can throw COM errors mid-refresh."""
        try:
            return getattr(control, name)
        except Exception as exc:
            logger.debug("Transient UIA property read failed (%s): %s", name, exc)
            return default

    @classmethod
    def _uia_descendants(cls, root, *, max_depth: int = 45, max_nodes: int = 8000):
        """Yield a bounded UI Automation subtree in visual tree order."""
        from collections import deque

        queue = deque([(root, 0)])
        visited = 0
        while queue and visited < max_nodes:
            control, depth = queue.popleft()
            visited += 1
            yield control
            if depth >= max_depth:
                continue
            try:
                queue.extend((child, depth + 1) for child in control.GetChildren())
            except Exception:
                continue

    def _antigravity_document(self, hwnd):
        """Find Antigravity's active web document through its accessibility tree."""
        import uiautomation as auto

        root = auto.ControlFromHandle(hwnd)
        if not root or not root.Exists(0.5, 0.1):
            raise RuntimeError("Antigravity's accessibility tree is unavailable.")
        documents = []
        for control in self._uia_descendants(root):
            control_type = self._uia_attr(control, "ControlTypeName", "")
            name = str(self._uia_attr(control, "Name", "") or "")
            automation_id = str(self._uia_attr(control, "AutomationId", "") or "")
            if control_type == "DocumentControl" and (
                automation_id == "RootWebArea" or name == "Antigravity"
            ):
                documents.append(control)
        for document in documents:
            url = self._uia_value(document)
            if url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:"):
                return document
        for document in documents:
            if self._uia_attr(document, "Name", "") == "Antigravity":
                return document
        raise RuntimeError("Could not inspect the Antigravity chat screen. The prompt was not sent.")

    def _antigravity_project_matches(self, hwnd, project_name: str) -> bool:
        """Match a window to the selected Antigravity project using its live UI."""
        try:
            document = self._antigravity_document(hwnd)
            controls = list(self._uia_descendants(document))
            expected = project_name.strip().casefold()
            for control in controls:
                control_type = self._uia_attr(control, "ControlTypeName", "")
                if control_type not in ("ButtonControl", "HyperlinkControl"):
                    continue
                name = str(self._uia_attr(control, "Name", "") or "").strip()
                if name.casefold() == f"select project, current: {expected}".casefold():
                    return True
                if name.casefold() == f"project: {expected}".casefold():
                    return True
            return False
        except Exception:
            return False

    @classmethod
    def _find_antigravity_new_conversation_control(cls, document):
        """Find one unambiguous global new-chat action in the current project view."""
        accepted_names = {
            "new conversation",
            "start new conversation",
            "new conversation in project",
            "new chat",
            "start new chat",
        }
        matches = []
        for control in cls._uia_descendants(document):
            control_type = cls._uia_attr(control, "ControlTypeName", "")
            if control_type not in ("ButtonControl", "HyperlinkControl"):
                continue
            name = re.sub(
                r"[\W_]+", " ",
                str(cls._uia_attr(control, "Name", "") or "").casefold(),
            ).strip()
            if name in accepted_names:
                matches.append(control)

        if len(matches) != 1:
            raise RuntimeError(
                "Antigravity did not expose exactly one New Conversation control "
                f"in the verified project view (found {len(matches)})."
            )
        return matches[0]

    @classmethod
    def _find_antigravity_conversation_control(cls, document, conversation_id: str):
        """Find the exact saved conversation route, never by a fuzzy title match."""
        from urllib.parse import urlsplit

        expected_path = f"/c/{str(conversation_id or '').strip()}"
        if expected_path == "/c/":
            raise RuntimeError("No verified Antigravity conversation ID is available.")
        matches = []
        for control in cls._uia_descendants(document):
            if cls._uia_attr(control, "ControlTypeName", "") != "HyperlinkControl":
                continue
            url = cls._uia_value(control)
            try:
                if urlsplit(url).path.rstrip("/") == expected_path:
                    matches.append(control)
            except Exception:
                continue
        if len(matches) != 1:
            raise RuntimeError(
                "Could not find one exact link for the workflow's saved Antigravity chat "
                f"(found {len(matches)}). No prompt was sent."
            )
        return matches[0]

    def _find_antigravity_project_link(
        self, document, project_name: str, *, selected_project: str = ""
    ):
        """Find the new-chat route for the selected project in Antigravity's live UIA tree."""
        from collections import deque
        from urllib.parse import parse_qs, urlsplit

        expected = project_name.strip().casefold()
        # Preserve parent relationships: Antigravity can expose several
        # project-chat links in its UIA document, while each project's title
        # and link share a nearer pane/container. Filtering on GroupControl
        # alone misses layouts where those containers are PaneControl or
        # CustomControl.
        nodes = []
        queue = deque([(document, None, 0)])
        while queue and len(nodes) < 10000:
            control, parent_index, depth = queue.popleft()
            index = len(nodes)
            nodes.append((control, parent_index, depth))
            if depth >= 45:
                continue
            try:
                queue.extend((child, index, depth + 1) for child in control.GetChildren())
            except Exception:
                continue

        headings = set()
        routes = []
        for index, (control, _parent, _depth) in enumerate(nodes):
            control_type = self._uia_attr(control, "ControlTypeName", "")
            name = str(self._uia_attr(control, "Name", "") or "").strip()
            if (
                name.casefold() == expected
                and control_type in ("TextControl", "ButtonControl", "HyperlinkControl")
            ):
                headings.add(index)
            if (
                control_type == "HyperlinkControl"
                and name == "New Conversation in Project"
            ):
                href = self._uia_value(control)
                project_id = parse_qs(urlsplit(href).query).get("project", [""])[0]
                if project_id:
                    routes.append((index, project_id, control))

        def ancestry(index):
            result = []
            while index is not None:
                result.append(index)
                index = nodes[index][1]
            return result

        heading_paths = [set(ancestry(index)) for index in headings]
        route_scores = {}
        route_controls = {}
        for route_index, project_id, control in routes:
            route_path = ancestry(route_index)
            shared_depths = [
                nodes[ancestor][2]
                for ancestor in route_path
                if any(ancestor in heading_path for heading_path in heading_paths)
            ]
            if not shared_depths:
                continue
            score = max(shared_depths)
            if score > route_scores.get(project_id, -1):
                route_scores[project_id] = score
                route_controls[project_id] = control

        if route_scores:
            best_score = max(route_scores.values())
            best_ids = [project_id for project_id, score in route_scores.items() if score == best_score]
            confirmed_selection = str(selected_project or "").strip().casefold() == expected
            # A sole route that is only associated with the document root is
            # safe only when Antigravity explicitly confirms the active project.
            if len(best_ids) == 1 and (best_score > 0 or confirmed_selection):
                project_id = best_ids[0]
                return route_controls[project_id], project_id

        # A flat layout may expose one route without a useful container. Use
        # it only when the active project selector confirms the requested
        # project. Multiple unrelated routes are never guessed between.
        confirmed_project = str(selected_project or "").strip().casefold() == expected
        global_links = {}
        if confirmed_project:
            for index, (control, _parent, _depth) in enumerate(nodes):
                if (
                    self._uia_attr(control, "ControlTypeName", "") != "HyperlinkControl"
                    or str(self._uia_attr(control, "Name", "") or "").strip()
                    != "New Conversation in Project"
                ):
                    continue
                href = self._uia_value(control)
                project_id = parse_qs(urlsplit(href).query).get("project", [""])[0]
                if project_id:
                    global_links.setdefault(project_id, (index, control))
        if confirmed_project and len(global_links) == 1:
            project_id, (_index, link) = next(iter(global_links.items()))
            return link, project_id

        raise RuntimeError(
            f"Antigravity's project picker could not resolve exactly one new-chat route for "
            f"'{project_name}' (found {len(routes)} routes; "
            f"best project-container match: {max(route_scores.values(), default=-1)}; "
            f"{len(global_links)} routes for the confirmed selection). "
            "No prompt was sent."
        )

    def _antigravity_page_state(self, hwnd) -> Dict[str, Any]:
        last_error = None
        for attempt in range(3):
            try:
                return self._antigravity_page_state_once(hwnd)
            except Exception as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.12)
        raise RuntimeError(
            f"Antigravity accessibility read was temporarily unavailable: {last_error}"
        ) from last_error

    def _antigravity_page_state_once(self, hwnd) -> Dict[str, Any]:
        from urllib.parse import parse_qs, urlsplit

        document = self._antigravity_document(hwnd)
        url = self._uia_value(document)
        parsed = urlsplit(url)
        controls = list(self._uia_descendants(document))
        message_input = None
        conversation_button = None
        selected_project = ""
        user_message_count = 0
        project_breadcrumb = ""
        for control in controls:
            control_type = self._uia_attr(control, "ControlTypeName", "")
            name = str(self._uia_attr(control, "Name", "") or "").strip()
            if (
                message_input is None
                and control_type in ("ComboBoxControl", "EditControl", "DocumentControl")
                and name.casefold() == "message input"
            ):
                message_input = control
            if conversation_button is None and control_type == "ButtonControl" and name.startswith("Conversation:"):
                conversation_button = control
            if not selected_project and control_type == "ButtonControl" and name.startswith("Select project, current:"):
                selected_project = name.split("Select project, current:", 1)[-1].strip()
            if name.casefold() == "you said":
                user_message_count += 1
            if not project_breadcrumb and control_type == "HyperlinkControl" and name.startswith("Project:"):
                project_breadcrumb = name.split("Project:", 1)[-1].strip()
        conversation_match = re.search(r"/c/([^/?#]+)", parsed.path)
        conversation_id = conversation_match.group(1) if conversation_match else ""
        return {
            "url": url,
            "project_id": parse_qs(parsed.query).get("project", [""])[0],
            "conversation_id": conversation_id,
            "message_input": message_input,
            "conversation_button": conversation_button,
            "selected_project": selected_project,
            "project_breadcrumb": project_breadcrumb,
            "user_message_count": user_message_count,
            # A new conversation can still expose a stale Conversation button
            # while Antigravity refreshes its navigation tree. The local route
            # is authoritative: the project home route has no /c/<id> segment.
            "is_home": parsed.path in ("", "/") and not conversation_id,
        }

    def _antigravity_state_matches_project(self, hwnd, state, project_id: str) -> bool:
        """Verify a project by route when available, or its explicit UI selection otherwise."""
        live_project_id = (state or {}).get("project_id", "")
        if live_project_id:
            return live_project_id == project_id
        # Recent Antigravity builds sometimes omit the local URL from UIA even
        # though the selected project control remains accessible. Accept that
        # layout only when the project is explicitly selected in this window.
        return bool(
            project_id
            and (state or {}).get("message_input") is not None
            and self._antigravity_project_matches(hwnd, self._project_path.name)
        )

    @staticmethod
    def _antigravity_same_verified_chat(state, project_name: str, conversation_id: str) -> bool:
        """Allow route-ID churn only when both the exact project and chat remain visible."""
        if not state or not conversation_id:
            return False
        visible_project = (
            state.get("selected_project") or state.get("project_breadcrumb") or ""
        ).strip().casefold()
        return bool(
            visible_project == str(project_name or "").strip().casefold()
            and state.get("conversation_id") == conversation_id
        )

    @staticmethod
    def _antigravity_route_is_fresh(state, previous_conversation_id: str = "") -> bool:
        """Accept either the project home or a newly-created empty chat route."""
        conversation_id = state.get("conversation_id", "")
        if (
            state.get("is_home")
            and not conversation_id
            and state.get("user_message_count", 0) == 0
        ):
            return True
        return bool(
            conversation_id
            and conversation_id != previous_conversation_id
            and state.get("user_message_count", 0) == 0
        )

    @classmethod
    def _uia_descendants_in_order(cls, root, *, max_depth: int = 45, max_nodes: int = 10000):
        """Yield UIA controls in document order for transcript parsing."""
        stack = [(root, 0)]
        visited = 0
        while stack and visited < max_nodes:
            control, depth = stack.pop()
            visited += 1
            yield control
            if depth >= max_depth:
                continue
            try:
                children = control.GetChildren()
                stack.extend((child, depth + 1) for child in reversed(children))
            except Exception:
                continue

    @staticmethod
    def _antigravity_response_action_kind(name: str) -> str:
        normalized = re.sub(r"[\W_]+", " ", str(name or "").casefold()).strip()
        if re.search(r"\bcopy\b", normalized):
            return "copy"
        if re.search(r"\b(?:dislike|thumbs? down|bad response|not helpful)\b", normalized):
            return "negative"
        if re.search(r"\b(?:like|thumbs? up|good response|helpful)\b", normalized):
            return "positive"
        return ""

    @staticmethod
    def _antigravity_send_button_enabled(control) -> bool:
        """Read the enabled state of Antigravity's send/submit button."""
        try:
            enabled = control.IsEnabled
            if callable(enabled):
                enabled = enabled()
            return enabled is not False
        except Exception:
            # Some Electron UIA providers omit IsEnabled; presence still gives
            # a useful ready signal when paired with the current reply.
            return True

    def _antigravity_conversation_snapshot(self, hwnd) -> Optional[Dict[str, Any]]:
        """Read the latest user/agent turn and explicit completion marker from UIA."""
        try:
            document = self._antigravity_document(hwnd)
            controls = list(self._uia_descendants_in_order(document))
        except Exception as exc:
            logger.debug("Could not read Antigravity transcript state: %s", exc)
            return None

        entries = []
        background_task_count = None
        composer_available = False
        generation_active = False
        send_button_ready = False
        response_action_count = 0
        for control in controls:
            try:
                name = (control.Name or "").strip()
                control_type = control.ControlTypeName
            except Exception:
                continue
            if not name:
                continue

            if (
                name.casefold() == "message input"
                and control_type in ("ComboBoxControl", "EditControl")
            ):
                composer_available = True
            if (
                control_type == "ButtonControl"
                and re.fullmatch(
                    r"(?:stop(?:\s+(?:generating|response|agent|execution))?|"
                    r"cancel\s+(?:response|generation)|interrupt(?:\s+generation)?)",
                    name,
                    re.IGNORECASE,
                )
            ):
                generation_active = True

            if control_type == "ButtonControl":
                normalized_name = re.sub(r"[\W_]+", " ", name.casefold()).strip()
                if re.fullmatch(r"(?:send(?: message| prompt)?|submit(?: message)?|arrow upward)", normalized_name):
                    send_button_ready = self._antigravity_send_button_enabled(control)

            action_kind = self._antigravity_response_action_kind(name)
            if action_kind and control_type in (
                "ButtonControl", "HyperlinkControl", "CustomControl"
            ):
                response_action_count += 1
                entries.append({"kind": "response_action", "action": action_kind, "text": name})
                continue

            # Antigravity exposes a workspace-level task-list badge as an
            # accessible label/button (for example, "Background Tasks 29").
            # Keep it for diagnostics, but do not treat its persistent count
            # as proof that this specific conversation is still running.
            if control_type in ("ButtonControl", "TextControl", "GroupControl"):
                task_count_match = re.match(
                    r"^background\s+tasks?\s*(?:\((\d+)\)|[:\-–]?\s*(\d+))?\s*$",
                    name,
                    re.IGNORECASE,
                )
                if task_count_match:
                    count_text = next((value for value in task_count_match.groups() if value), None)
                    if count_text is not None:
                        background_task_count = int(count_text)
                else:
                    reverse_count_match = re.match(
                        r"^(\d+)\s+background\s+tasks?\s*$", name, re.IGNORECASE
                    )
                    if reverse_count_match:
                        background_task_count = int(reverse_count_match.group(1))

            # Recent Antigravity builds expose transcript labels such as
            # "You said" and "Agent said" as headings/custom text elements
            # rather than TextControl. Match the exact accessible label
            # regardless of its UIA role so a submitted turn is not missed.
            if name.casefold() in ("you said", "agent said"):
                kind = name.casefold()
            # Antigravity has rendered these indicators as different UIA
            # control types across releases. Match by their accessible name,
            # rather than requiring ButtonControl, so a plan-progress marker
            # cannot disappear from the completion check after a UI update.
            elif re.match(r"^(worked|running) for\b", name, re.IGNORECASE):
                kind = "completion_status"
            elif re.match(r"^\d+\s*/\s*\d+\s+steps?\b", name, re.IGNORECASE):
                kind = "response_text"
            elif control_type == "ButtonControl" and re.search(
                r"\b(?:finished|completed|passed|failed|cancelled|stopped)\b|"
                r"\b(?:\d+\s+)?(?:background\s+)?tasks?\s+running\b",
                name,
                re.IGNORECASE,
            ):
                # Antigravity exposes some final subtask/verification markers
                # as buttons (for example, "Run full verification ... finished").
                # Keep these in transcript order so the completion gate can
                # distinguish a later result from active delegated work.
                kind = "response_text"
            elif control_type == "TextControl":
                kind = "response_text"
            else:
                continue
            entries.append({"kind": kind, "text": name})

        user_indexes = [i for i, item in enumerate(entries) if item["kind"] == "you said"]
        if not user_indexes:
            return {
                "user_count": 0,
                "latest_user_text": "",
                "agent_after_latest_user": False,
                "status": "",
                "response_text": "",
                "background_task_count": background_task_count,
                "composer_available": composer_available,
                "generation_active": generation_active,
                "send_button_ready": send_button_ready,
                "response_action_count": response_action_count,
                "response_actions_visible": False,
            }

        latest_user_index = user_indexes[-1]
        first_agent_after_latest_user = next(
            (
                i for i, item in enumerate(entries)
                if i > latest_user_index and item["kind"] == "agent said"
            ),
            len(entries),
        )
        latest_user_text = " ".join(
            item["text"]
            for item in entries[latest_user_index + 1:first_agent_after_latest_user]
            if item["kind"] == "response_text"
        ).strip()
        agent_indexes = [
            i for i, item in enumerate(entries)
            if item["kind"] == "agent said" and i > latest_user_index
        ]
        if not agent_indexes:
            return {
                "user_count": len(user_indexes),
                "latest_user_text": latest_user_text,
                "agent_after_latest_user": False,
                "status": "",
                "response_text": "",
                "background_task_count": background_task_count,
                "composer_available": composer_available,
                "generation_active": generation_active,
                "send_button_ready": send_button_ready,
                "response_action_count": response_action_count,
                "response_actions_visible": False,
            }

        latest_agent_index = agent_indexes[-1]
        next_user_index = next(
            (i for i in user_indexes if i > latest_agent_index), len(entries)
        )
        current_turn = entries[latest_agent_index + 1:next_user_index]
        statuses = [item for item in current_turn if item["kind"] == "completion_status"]
        latest_status = statuses[-1]["text"] if statuses else ""
        # Inspect every accessible text node in this turn. Antigravity can put
        # its "Worked for…" marker before the response body, so only reading
        # nodes after that marker misses statements such as "still waiting for
        # task-16 to finish" and lets the next workflow step start too early.
        response_entries = current_turn
        response_text = " ".join(
            item["text"] for item in response_entries if item["kind"] == "response_text"
        ).strip()
        turn_actions = {
            item.get("action") for item in current_turn
            if item.get("kind") == "response_action"
        }
        response_actions_visible = "copy" in turn_actions and bool(
            {"positive", "negative"} & turn_actions
        )
        return {
            "user_count": len(user_indexes),
            "latest_user_text": latest_user_text,
            "agent_after_latest_user": True,
            "status": latest_status,
            "response_text": response_text,
            "background_task_count": background_task_count,
            "composer_available": composer_available,
            "generation_active": generation_active,
            "send_button_ready": send_button_ready,
            "response_action_count": response_action_count,
            "response_actions_visible": response_actions_visible,
        }

    @staticmethod
    def _antigravity_reports_pending_work(response_text: str) -> bool:
        text = re.sub(r"\s+", " ", response_text or "").casefold()
        step_progress = list(re.finditer(r"\b(\d+)\s*/\s*(\d+)\s+steps?\b", text))
        if step_progress:
            current, total = (int(value) for value in step_progress[-1].groups())
            if total > 0 and current < total:
                return True
        pending_patterns = (
            r"\b(?:still\s+)?waiting\s+for\b",
            r"\bawaiting\b.{0,160}\b(?:tasks?|scans?|jobs?|process(?:es)?|subtasks?|completion|result)\b",
            r"\b(?:tasks?|scans?|jobs?|process(?:es)?|subtasks?)\b.{0,120}\b(?:still\s+running|running|in progress|pending|not finished|not complete|not completed)\b",
            r"\b(?:still\s+)?(?:running|working)\s+in\s+the\s+background\b",
            r"\b(?:has not|hasn't|is not|isn't)\s+(?:yet\s+)?(?:finished|completed|complete)\b",
            r"\bworking through (?:the )?(?:remaining )?steps\b",
        )
        pending_matches = [
            match
            for pattern in pending_patterns
            for match in re.finditer(pattern, text)
        ]
        if not pending_matches:
            return False

        # Agent responses can contain many progress updates followed by a
        # final summary. A stale "waiting for..." sentence must not hold the
        # workflow forever after that same category of work is later reported
        # complete. Match the later completion to the kind of work that was
        # pending; a completed test must not mask an unfinished Git scan.
        completion_patterns = {
            "history": (
                r"\b(?:history|scan|blob(?:s)?|commit history)\b.{0,120}"
                r"\b(?:passed|finished|completed|verified|succeeded|cleaned|scrubbed)\b",
                r"\b(?:passed|finished|completed|verified|succeeded|cleaned|scrubbed)\b"
                r".{0,120}\b(?:history|scan|blob(?:s)?|commit history)\b",
            ),
            "verification": (
                r"\b(?:test(?:s)?|lint|build|verification|checks?)\b.{0,120}"
                r"\b(?:passed|finished|completed|verified|succeeded)\b",
                r"\b(?:passed|finished|completed|verified|succeeded)\b.{0,120}"
                r"\b(?:test(?:s)?|lint|build|verification|checks?)\b",
            ),
            "task": (
                r"\b(?:tasks?|subtasks?|jobs?|process(?:es)?|background work)\b.{0,120}"
                r"\b(?:passed|finished|completed|verified|succeeded|done)\b",
                r"\b(?:passed|finished|completed|verified|succeeded|done)\b.{0,120}"
                r"\b(?:tasks?|subtasks?|jobs?|process(?:es)?|background work)\b",
            ),
            "assets": (
                r"\b(?:assets?|images?|videos?|media|encodes?|loops?|screenshots?|"
                r"previews?|icons?|manifests?|visuals?)\b.{0,180}"
                r"\b(?:generated|rendered|encoded|created|optimized|updated|integrated|"
                r"added|wired|verified|finished|completed|ready|committed|passed|succeeded)\b",
                r"\b(?:generated|rendered|encoded|created|optimized|updated|integrated|"
                r"added|wired|verified|finished|completed|ready|committed|passed|succeeded)\b"
                r".{0,180}\b(?:assets?|images?|videos?|media|encodes?|loops?|"
                r"screenshots?|previews?|icons?|manifests?|visuals?)\b",
            ),
            "general": (
                r"\b(?:all|full|remaining|entire)\s+(?:work|tasks?|steps?|checks?|"
                r"verification|response)\b.{0,120}\b(?:passed|finished|completed|verified|done)\b",
                r"\b(?:work|tasks?|steps?|checks?|verification|response)\b.{0,80}"
                r"\b(?:is|are|was|were)?\s*(?:finished|completed|verified|done)\b",
            ),
        }

        for pending in pending_matches:
            sentence_start = max(
                text.rfind(mark, 0, pending.start()) for mark in ".!?"
            ) + 1
            sentence_end_candidates = [
                index for mark in ".!?"
                if (index := text.find(mark, pending.end())) >= 0
            ]
            sentence_end = min(sentence_end_candidates) if sentence_end_candidates else len(text)
            nearby = text[sentence_start:sentence_end]
            # Status chips are often rendered as their own sentence after a
            # task description, e.g. "Running the full repository history
            # check. Waiting for the command to finish." Include the
            # immediately preceding sentence so this generic wait is matched
            # to the work it describes and a later history-pass result can
            # clear it.
            previous_sentence_start = max(
                text.rfind(mark, 0, max(0, sentence_start - 1))
                for mark in ".!?"
            ) + 1
            preceding = text[previous_sentence_start:sentence_start]
            pending_context = f"{preceding} {nearby}"
            if re.search(r"\b(?:history|scan|blob(?:s)?|commit history)\b", pending_context):
                category = "history"
            elif re.search(r"\b(?:test(?:s)?|lint|build|verification|checks?)\b", pending_context):
                category = "verification"
            elif re.search(
                r"\b(?:assets?|images?|videos?|media|encodes?|loops?|screenshots?|"
                r"previews?|icons?|manifests?|visuals?)\b",
                pending_context,
            ):
                category = "assets"
            elif re.search(r"\b(?:tasks?|subtasks?|jobs?|process(?:es)?|background work)\b", pending_context):
                category = "task"
            else:
                category = "general"

            # Only later sentences are newer status updates. Text after the
            # pending phrase in the same sentence may merely say that a task
            # is waiting "to finish" or mention an unrelated completed check.
            later_text = text[sentence_end + 1:] if sentence_end < len(text) else ""
            if any(re.search(pattern, later_text) for pattern in completion_patterns[category]):
                continue
            return True

        return False

    @classmethod
    def _antigravity_completion_gate(cls, baseline, snapshot) -> Tuple[bool, str]:
        """Fail closed unless this prompt has a completed, non-pending agent reply."""
        if baseline is None or snapshot is None:
            return False, "Waiting for a readable Antigravity response state"
        if snapshot.get("user_count", 0) <= baseline.get("user_count", 0):
            return False, "Waiting for Antigravity to receive this step"
        if not snapshot.get("agent_after_latest_user"):
            return False, "Waiting for Antigravity's response to this step"

        response = snapshot.get("response_text", "")
        if re.search(r"\b(?:user cancelled agent execution|response was cancelled|generation cancelled)\b", response, re.IGNORECASE):
            return False, "Antigravity cancelled this step"

        status = (snapshot.get("status") or "").casefold()
        if status.startswith("running for"):
            return False, "Antigravity still reports this response as running"
        if snapshot.get("generation_active"):
            return False, "Antigravity still exposes a response stop control"
        has_duration_marker = status.startswith("worked for")
        if not has_duration_marker:
            if not response.strip() or not snapshot.get("composer_available"):
                return False, "Waiting for Antigravity's completed response marker"
        try:
            new_response_actions = (
                int(snapshot.get("response_action_count", 0))
                > int(baseline.get("response_action_count", 0))
            )
        except (TypeError, ValueError):
            new_response_actions = False
        completion_ui_signal = bool(
            snapshot.get("response_actions_visible")
            or new_response_actions
            or snapshot.get("send_button_ready")
        )
        normalized_response = re.sub(r"\s+", " ", response or "").casefold()
        progress = list(re.finditer(
            r"\b(?P<current>\d+)\s*/\s*(?P<total>\d+)\s+steps?\b(?P<summary>[^.]{0,60})",
            normalized_response,
        ))
        if progress:
            latest_progress = progress[-1]
            current = int(latest_progress.group("current"))
            total = int(latest_progress.group("total"))
            failure_match = re.search(r"\b(\d+)\s+failed\b", latest_progress.group("summary"))
            failed_steps = int(failure_match.group(1)) if failure_match else 0
            if failed_steps:
                detail = (
                    f"Antigravity finished with {failed_steps} failed plan step(s) "
                    f"({current}/{total}); this workflow step is failed."
                )
                if (
                    "blocked step" in normalized_response
                    and "no space left on device" in normalized_response
                ):
                    detail += " The commit was blocked because C: has no free disk space."
                return False, detail


        if progress:
            latest_progress = progress[-1]
            current = int(latest_progress.group("current"))
            total = int(latest_progress.group("total"))
            if total > 0 and current < total:
                return False, "Antigravity reports unfinished background work; waiting before the next step"

        # The live turn controls and idle status are authoritative. Antigravity
        # keeps progress narration in the transcript after delegated work has
        # finished (for example, an earlier "waiting for ..." update followed
        # by a final 5/5 summary). Once the stop control is gone, the response
        # has a Worked-for marker, and its response actions/composer are ready,
        # stale narration must not hold a workflow step open until timeout.
        # An explicit incomplete plan above still blocks advancement.
        if (
            has_duration_marker
            and completion_ui_signal
            and snapshot.get("composer_available")
        ):
            return True, "Antigravity response controls confirm completion"

        # Without a definitive idle UI state, current-turn pending language
        # remains a reason to wait. The workspace-wide task badge is purposely
        # ignored because it does not describe this response.
        if cls._antigravity_reports_pending_work(response):
            return False, "Antigravity reports unfinished background work; waiting before the next step"

        if completion_ui_signal:
            return True, "Antigravity response controls confirm completion"
        if not has_duration_marker:
            return True, "Antigravity response present without a duration marker"
        return True, "Antigravity response completed"

    @staticmethod
    def _antigravity_stability_text(response: str) -> str:
        """Drop changing message-age labels before comparing completed replies."""
        text = re.sub(r"\s+", " ", response or "").strip()
        text = re.sub(
            r"\b(?:just now|\d+\s*(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)(?:\s+ago)?|"
            r"(?:a|an|few)\s+(?:seconds?|minutes?|hours?|days?)\s+ago)\b",
            " ",
            text,
            flags=re.IGNORECASE,
        )
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _antigravity_markerless_response_stability(
        snapshot,
        previous_response: str,
        stable_count: int,
        required_checks: int = 4,
    ) -> Tuple[str, int, bool]:
        """Require the reply body to stay unchanged, ignoring its live age label."""
        response = EditorBridge._antigravity_stability_text(snapshot.get("response_text", ""))
        status = (snapshot.get("status") or "").casefold()
        if (
            not response
            or not snapshot.get("composer_available")
            or snapshot.get("generation_active")
            or status.startswith("running for")
        ):
            return response, 0, False

        next_count = stable_count + 1 if response == previous_response else 1
        return response, next_count, next_count >= required_checks

    def _wait_for_antigravity_target(
        self,
        hwnd,
        project_id: str,
        *,
        require_new_chat: bool,
        previous_conversation_id: str = "",
    ) -> Dict[str, Any]:
        deadline = time.monotonic() + 15.0
        last_state = {}
        last_error = ""
        while time.monotonic() < deadline:
            if self._cancel_wait.is_set():
                raise RuntimeError("Workflow cancelled before the Antigravity prompt was sent.")
            try:
                state = self._antigravity_page_state(hwnd)
                last_state = state
                last_error = ""
                expected_name = self._project_path.name.strip().casefold()
                visible_project = (state.get("selected_project") or state.get("project_breadcrumb") or "").casefold()
                route_matches = self._antigravity_state_matches_project(
                    hwnd, state, project_id
                )
                project_matches = visible_project == expected_name
                if not project_matches and not visible_project:
                    project_matches = self._antigravity_project_matches(
                        hwnd, self._project_path.name
                    )
                # Antigravity can regenerate its local project route while
                # leaving the same project and conversation open. Recover only
                # when the exact visible project name AND conversation ID match
                # this workflow's already-verified chat. Fresh chats stay strict.
                if (
                    not route_matches
                    and not require_new_chat
                    and self._antigravity_same_verified_chat(
                        state, self._project_path.name,
                        self._antigravity_conversation_id,
                    )
                ):
                    route_matches = True
                page_ready = state.get("message_input") is not None
                fresh_chat = self._antigravity_route_is_fresh(
                    state, previous_conversation_id
                )
                conversation_matches = (
                    require_new_chat
                    or self._antigravity_expected_user_message_count is None
                    or state.get("user_message_count", 0)
                    == self._antigravity_expected_user_message_count
                )
                if route_matches and page_ready and project_matches and conversation_matches:
                    if not require_new_chat or fresh_chat:
                        return state
            except Exception as exc:
                # Electron's accessibility tree can be temporarily unavailable
                # while a project page or fresh chat is opening. Retry the read
                # until the normal deadline, but retain the reason for a useful
                # fail-closed error if it never stabilizes.
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.25)

        detail = last_state.get("url", "")
        if last_state:
            detail = (
                f"{detail or 'Antigravity page was readable'} "
                f"[selected project: {last_state.get('selected_project') or last_state.get('project_breadcrumb') or 'not exposed'}; "
                f"project route: {last_state.get('project_id') or 'not exposed'} "
                f"(expected {project_id or 'not recorded'}); "
                f"conversation: {last_state.get('conversation_id') or 'not exposed'} "
                f"(expected {self._antigravity_conversation_id or 'not recorded'}); "
                f"composer: {'ready' if last_state.get('message_input') is not None else 'missing'}; "
                f"messages: {last_state.get('user_message_count', 'unknown')} "
                f"(expected {self._antigravity_expected_user_message_count if self._antigravity_expected_user_message_count is not None else 'any'})]"
            )
        elif not detail and last_error:
            detail = f"Antigravity accessibility read did not stabilize ({last_error})"
        elif not detail:
            detail = "Antigravity did not expose a readable project page"
        if require_new_chat:
            raise RuntimeError(
                f"Antigravity did not open a fresh chat for '{self._project_path.name}' ({detail}). "
                "No prompt was sent."
            )
        raise RuntimeError(
            f"The active Antigravity chat no longer matches '{self._project_path.name}' ({detail}). "
            "No prompt was sent."
        )

    def _open_antigravity_workflow_chat(self, hwnd) -> None:
        """Open a fresh chat from the mapped project and verify its route before sending."""
        document = self._antigravity_document(hwnd)
        current = self._antigravity_page_state(hwnd)
        expected_name = self._project_path.name.strip().casefold()
        previous_conversation_id = current.get("conversation_id", "")
        if (
            current.get("is_home")
            and current.get("selected_project", "").casefold() == expected_name
            and current.get("project_id")
        ):
            project_id = current["project_id"]
        else:
            selected_project = (
                current.get("selected_project") or current.get("project_breadcrumb", "")
            ).strip()
            route_deadline = time.monotonic() + 12.0
            route_error = None
            route_wait_reported = False
            while True:
                if getattr(self, "_cancel_wait", None) is not None and self._cancel_wait.is_set():
                    raise RuntimeError("Workflow cancelled before the Antigravity prompt was sent.")
                try:
                    link, project_id = self._find_antigravity_project_link(
                        document,
                        self._project_path.name,
                        selected_project=selected_project,
                    )
                    break
                except RuntimeError as exc:
                    route_error = exc

                # Account switching can temporarily leave the project sidebar
                # empty while Antigravity refreshes its authenticated workspace.
                # Re-read the live selected project and route instead of treating
                # one incomplete accessibility snapshot as a permanent failure.
                current_project_is_verified = (
                    selected_project.casefold() == expected_name
                    and bool(current.get("project_id"))
                    and current.get("message_input") is not None
                )
                if current_project_is_verified:
                    # If the current chat proves the exact project, its own
                    # New Conversation action is a safe fallback. Fresh-chat
                    # verification below still runs before any prompt is sent.
                    try:
                        link = self._find_antigravity_new_conversation_control(document)
                    except RuntimeError as action_error:
                        raise RuntimeError(
                            f"Could not start a fresh chat for the verified project "
                            f"'{self._project_path.name}': {action_error} "
                            f"Project-route lookup also failed: {route_error} No prompt was sent."
                        ) from action_error
                    project_id = current["project_id"]
                    break

                if time.monotonic() >= route_deadline:
                    raise RuntimeError(
                        f"Antigravity did not expose the '{self._project_path.name}' project route "
                        f"after refreshing its account/project list: {route_error} No prompt was sent."
                    ) from route_error

                if not route_wait_reported and getattr(self, "on_status_change", None):
                    self._emit_status(
                        "waiting",
                        f"Waiting for Antigravity to finish loading the '{self._project_path.name}' project after its account refresh.",
                    )
                route_wait_reported = True
                time.sleep(0.4)
                document = self._antigravity_document(hwnd)
                current = self._antigravity_page_state(hwnd)
                selected_project = (
                    current.get("selected_project") or current.get("project_breadcrumb", "")
                ).strip()
                previous_conversation_id = current.get("conversation_id", previous_conversation_id)

            try:
                link.Click(waitTime=0.1)
            except Exception as exc:
                raise RuntimeError(
                    f"Could not open a new Antigravity chat for '{self._project_path.name}': {exc}"
                ) from exc
        state = self._wait_for_antigravity_target(
            hwnd,
            project_id,
            require_new_chat=True,
            previous_conversation_id=previous_conversation_id,
        )
        self._antigravity_project_id = project_id
        self._antigravity_conversation_id = state.get("conversation_id", "")
        self._antigravity_expected_user_message_count = state.get("user_message_count", 0)
        self._antigravity_message_input = state.get("message_input")
        self._antigravity_new_conversation_required = False
        self._log(
            f"Antigravity opened a fresh chat for '{self._project_path.name}' and verified the project route.",
            "success",
        )

    def _ensure_antigravity_workflow_target(self, hwnd=None) -> int:
        """Prepare a new project chat once, then reject project or conversation changes."""
        if self._editor != "antigravity":
            return hwnd or 0
        with self._antigravity_target_lock:
            hwnd = hwnd or self._find_editor_window()
            if not hwnd:
                if not self.launch_editor():
                    raise RuntimeError(
                        f"Could not open Antigravity for '{self._project_path.name}'. The prompt was not sent."
                    )
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline and not self._cancel_wait.is_set():
                    hwnd = self._find_editor_window()
                    if hwnd:
                        break
                    time.sleep(0.4)
            if not hwnd:
                raise RuntimeError(
                    f"Could not connect to the Antigravity project '{self._project_path.name}'. "
                    "The prompt was not sent."
                )

            if self._antigravity_new_conversation_required:
                self._open_antigravity_workflow_chat(hwnd)
            else:
                state = self._antigravity_page_state(hwnd)
                if not self._antigravity_project_id:
                    self._antigravity_project_id = state.get("project_id", "")
                    if not self._antigravity_project_id:
                        visible_project = (
                            state.get("selected_project")
                            or state.get("project_breadcrumb")
                            or ""
                        ).strip()
                        if visible_project.casefold() == self._project_path.name.casefold():
                            _, self._antigravity_project_id = self._find_antigravity_project_link(
                                self._antigravity_document(hwnd),
                                self._project_path.name,
                                selected_project=visible_project,
                            )
                if not self._antigravity_project_id:
                    raise RuntimeError("The active Antigravity chat has no verifiable project route. No prompt was sent.")

                if (
                    self._antigravity_resume_mode
                    and not self._antigravity_conversation_id
                    and not state.get("conversation_id")
                ):
                    raise RuntimeError(
                        "Antigravity is on the iCampus_Website project home, and the runner has no saved "
                        "conversation ID for the pending step. Open that existing iCampus chat before Resume; "
                        "the prompt was not resent."
                    )

                if (
                    not self._antigravity_conversation_id
                    and state.get("conversation_id")
                    and self._antigravity_state_matches_project(
                        hwnd, state, self._antigravity_project_id
                    )
                ):
                    self._antigravity_conversation_id = state["conversation_id"]

                if (
                    self._antigravity_conversation_id
                    and state.get("conversation_id") != self._antigravity_conversation_id
                ):
                    if not self._antigravity_state_matches_project(
                        hwnd, state, self._antigravity_project_id
                    ):
                        raise RuntimeError(
                            "Antigravity left the verified iCampus_Website project; "
                            "the saved workflow chat was not opened and no prompt was sent."
                        )
                    document = self._antigravity_document(hwnd)
                    link = self._find_antigravity_conversation_control(
                        document, self._antigravity_conversation_id
                    )
                    previous_expected_count = self._antigravity_expected_user_message_count
                    self._antigravity_expected_user_message_count = None
                    try:
                        link.Click(waitTime=0.1)
                        state = self._wait_for_antigravity_target(
                            hwnd, self._antigravity_project_id, require_new_chat=False
                        )
                        if not self._antigravity_same_verified_chat(
                            state,
                            self._project_path.name,
                            self._antigravity_conversation_id,
                        ):
                            raise RuntimeError(
                                "Antigravity did not reopen the exact saved iCampus_Website chat. "
                                "No prompt was sent."
                            )
                    except Exception:
                        self._antigravity_expected_user_message_count = previous_expected_count
                        raise
                    self._antigravity_expected_user_message_count = state.get(
                        "user_message_count", 0
                    )
                    self._log(
                        "Reopened the exact saved Antigravity chat for iCampus_Website before resuming.",
                        "info",
                    )
                else:
                    state = self._wait_for_antigravity_target(
                        hwnd, self._antigravity_project_id, require_new_chat=False
                    )
                if self._antigravity_expected_user_message_count is None:
                    self._antigravity_expected_user_message_count = state.get("user_message_count", 0)
                conversation_id = state.get("conversation_id", "")
                if self._antigravity_conversation_id and conversation_id != self._antigravity_conversation_id:
                    raise RuntimeError("The active Antigravity conversation changed during the workflow. No prompt was sent.")
                if conversation_id:
                    self._antigravity_conversation_id = conversation_id
                self._antigravity_message_input = state.get("message_input")
            return hwnd

    # ═══════════════════════════════════════════════════
    # AUTO-INTERACT MODE
    # ═══════════════════════════════════════════════════
    def _send_via_auto_interact(self, prompt: str, *, retrying_after_quota=False) -> str:
        """Send through the selected editor; Google AI Studio is DOM-only."""
        if self._editor == "groq":
            return self._send_via_clipboard(prompt) + " (Groq Virtual Editor Mode)"

        if self._editor == "google_ai_studio":
            if not get_playwright_manager:
                message = "Google AI Studio requires the Playwright DOM engine, which is not available."
                self._emit_status("error", message)
                raise RuntimeError(message)
            try:
                pw = get_playwright_manager(self.browser_session_id)
                if not pw.is_connected():
                    connection_error = pw.get_connection_error()
                    raise RuntimeError(
                        connection_error
                        or "Click Connect / Open Studio to connect the Studio tab, then try again."
                    )
                state = pw.get_chat_status()
                self._verify_studio_target(pw, state)
                if state.get("requires_login"):
                    self._emit_status("waiting", "Sign in to Google AI Studio in the managed browser; the step will resume when the chat is ready.")
                    return self._send_with_playwright(pw, prompt, state, retrying_after_quota=retrying_after_quota)
                if not state.get("is_ai_studio"):
                    raise RuntimeError(f"The connected tab is not Google AI Studio ({state.get('url') or 'unknown URL'}).")
                if not state.get("chat_ready"):
                    raise RuntimeError(
                        "The configured AI Studio app opened, but its chat input is not ready. "
                        "Open the app's Build chat screen and try again; no text was sent."
                    )
                self._emit_status("waiting", self._format_ai_studio_usage(state))
                return self._send_with_playwright(pw, prompt, state, retrying_after_quota=retrying_after_quota)
            except Exception as exc:
                message = f"Google AI Studio DOM automation failed: {exc}"
                self._emit_status("error", message)
                self._log(message, "error")
                if isinstance(exc, RuntimeError):
                    raise
                raise RuntimeError(message) from exc

        if self._editor == "antigravity":
            self._log(
                f"Focusing Antigravity and verifying the '{self._project_path.name}' chat before this step.",
                "info",
            )

        import ctypes
        from ctypes import wintypes
        editor_config = self.EDITORS[self._editor]
        user32 = ctypes.windll.user32

        # 1. Find and focus the editor window
        hwnd = (
            self._ensure_antigravity_workflow_target()
            if self._editor == "antigravity"
            else self._find_editor_window()
        )
        if not hwnd:
            # Try to launch the editor
            launched = self.launch_editor()
            if launched:
                # A workflow may be mapped to a second Antigravity project while
                # another workflow already owns the first window. Wait for the
                # dedicated --new-window launch to appear before sending anything.
                deadline = time.monotonic() + (20.0 if self._editor == "antigravity" else 5.0)
                while time.monotonic() < deadline and not self._cancel_wait.is_set():
                    hwnd = self._find_editor_window()
                    if hwnd:
                        break
                    time.sleep(0.5)
            if not hwnd:
                if self._editor == "antigravity":
                    raise RuntimeError(
                        f"Could not find an Antigravity window for project '{self._project_path.name}'. "
                        "The prompt was not sent; open this project folder in a separate Antigravity window and retry."
                    )
                raise RuntimeError(
                    f"Could not find the {editor_config['display']} window; the prompt was not sent. "
                    "Open the editor and its chat panel, then retry."
                )

        # Bring the verified window to front. Windows can reject the first
        # foreground request when Antigravity has just finished a response or
        # rebuilt its Electron window after an account switch. Retry the same
        # verified target before failing; no keyboard input is sent until this
        # check succeeds.
        focused = self._bring_window_to_foreground(hwnd, user32, attempts=4)

        if not focused and self._editor == "antigravity":
            # The original handle may have been replaced by Electron. Re-find
            # only a window that still maps to this workflow's project, then
            # retry the foreground check once more.
            refreshed_hwnd = self._find_editor_window()
            if refreshed_hwnd and int(refreshed_hwnd) != int(hwnd):
                hwnd = refreshed_hwnd
                focused = self._bring_window_to_foreground(hwnd, user32, attempts=3)

        composer_focused = False
        if self._editor == "antigravity":
            # UIA SetFocus can activate an Electron child even when Windows
            # rejects SetForegroundWindow (common after Antigravity account
            # or window changes). It is safe to proceed only after verifying
            # both the top-level window and the composer focus.
            composer_focused = self._focus_antigravity_message_input(hwnd, user32)
            focused = focused or composer_focused

        if not focused:
            raise RuntimeError(
                f"Could not focus the {editor_config['display']} window; the prompt was not sent."
            )

        if self._editor == "antigravity":
            if not composer_focused:
                composer_focused = self._focus_antigravity_message_input(hwnd, user32)
            if not composer_focused:
                raise RuntimeError(
                    "Could not focus Antigravity's verified message input; the prompt was not sent."
                )
        else:
            # Step A: Clear transient menus and selections.
            for _ in range(3):
                self._press_key("escape")
                time.sleep(0.1)

            # Step B: Focus the editor group for IDEs with multiple work areas.
            self._press_hotkey("ctrl+1")
            time.sleep(0.4)

            # Step C: Open or focus the chat panel using the editor's shortcut.
            chat_command = editor_config.get("chat_command", "")
            chat_hotkey = editor_config.get("chat_hotkey", "")
            if chat_command:
                palette_hotkey = editor_config.get("command_palette_hotkey", "ctrl+shift+p")
                if palette_hotkey:
                    self._press_hotkey(palette_hotkey)
                    time.sleep(0.6)
                if not self._clipboard_set(chat_command):
                    raise RuntimeError("Could not access the clipboard to open the editor chat.")
                time.sleep(0.1)
                self._press_hotkey("ctrl+v")
                time.sleep(0.2)
                self._press_key("enter")
                time.sleep(1.0)
            elif chat_hotkey:
                self._press_hotkey(chat_hotkey)
                time.sleep(1.2)  # wait for panel to open and take focus

        if self._editor == "antigravity":
            # Snapshot the transcript before submission so an older assistant
            # reply or an idle composer cannot satisfy this step's wait.
            self._antigravity_wait_baseline = self._antigravity_conversation_snapshot(hwnd)

        # 3. Copy prompt to clipboard
        if not self._clipboard_set(prompt):
            raise RuntimeError("Could not access the clipboard; the prompt was not sent.")
        time.sleep(0.2)

        # 4. Paste (Ctrl+V)
        self._press_hotkey("ctrl+v")
        time.sleep(0.5)

        if self._editor != "antigravity":
            # Force state updates in editors whose paste path does not dispatch input.
            self._press_key("space")
            time.sleep(0.1)
            self._press_key("backspace")
            time.sleep(0.5)

        # 5. Press Enter to submit
        self._press_key("enter")
        time.sleep(0.3)
        if self._editor == "antigravity":
            self._antigravity_last_submitted_prompt = prompt

        return f"✅ Prompt submitted to {editor_config['display']} ({len(prompt)} chars)"

    @staticmethod
    def _bring_window_to_foreground(hwnd, user32, *, attempts: int = 4) -> bool:
        """Retry foreground activation around Windows/Electron focus races."""
        for attempt in range(max(1, int(attempts))):
            # SW_MAXIMIZE alone is not reliable for a minimized Electron
            # window. Restore it first, then maximize and request foreground.
            try:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            except Exception:
                pass
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            try:
                user32.BringWindowToTop(hwnd)
            except Exception:
                pass
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.25 + (attempt * 0.2))
            if int(user32.GetForegroundWindow() or 0) == int(hwnd):
                return True
        return False

    def _focus_antigravity_message_input(self, hwnd=None, user32=None) -> bool:
        """Focus the verified composer and confirm it belongs to the active window."""
        control = getattr(self, "_antigravity_message_input", None)
        if control is None:
            return False

        for _attempt in range(4):
            try:
                control.SetFocus()
            except Exception:
                pass
            time.sleep(0.15)

            try:
                active_window = int(user32.GetForegroundWindow() or 0) if user32 else 0
                if hwnd is not None and active_window != int(hwnd):
                    continue
                # Some UIA providers expose HasKeyboardFocus; when available,
                # require it. If the provider omits/throws for this property,
                # the verified top-level foreground check remains mandatory.
                try:
                    has_keyboard_focus = bool(control.HasKeyboardFocus)
                except Exception:
                    has_keyboard_focus = None
                if has_keyboard_focus is not False:
                    return True
            except Exception:
                continue
        return False

    def detect_browser_url(self, hwnd=None) -> Optional[str]:
        """Detect the active URL from the browser window using UIA or window properties."""
        if not hwnd:
            hwnd = self._find_editor_window()
        if not hwnd:
            return None

        try:
            import uiautomation as auto
            auto.SetGlobalSearchTimeout(0.5)

            window = auto.ControlFromHandle(hwnd)
            if not window or not window.Exists(1, 0.2):
                window = auto.WindowControl(searchDepth=1, handle=hwnd)

            if not window.Exists(1, 0.2):
                return None

            addr_ctrl = None
            # 1. Search by AutomationId
            for auto_id in ["urlbar-input", "address-edit-box", "view_1020"]:
                c = window.EditControl(searchDepth=6, AutomationId=auto_id)
                if c.Exists(0.4, 0.1):
                    addr_ctrl = c
                    break

            # 2. Search by Name
            if not addr_ctrl:
                for name in ["Address and search bar", "Search with Google or enter address", "Search or enter web address", "Address"]:
                    c = window.EditControl(searchDepth=6, Name=name)
                    if c.Exists(0.4, 0.1):
                        addr_ctrl = c
                        break

            # 3. Search by ClassName
            if not addr_ctrl:
                c = window.EditControl(searchDepth=6, ClassName="OmniboxViewViews")
                if c.Exists(0.4, 0.1):
                    addr_ctrl = c

            if addr_ctrl:
                url_val = ""
                try:
                    vp = addr_ctrl.GetValuePattern()
                    if vp:
                        url_val = (vp.Value or "").strip()
                except Exception:
                    pass

                if not url_val:
                    try:
                        url_val = (addr_ctrl.Name or "").strip()
                    except Exception:
                        pass

                if url_val:
                    if not url_val.startswith("http://") and not url_val.startswith("https://") and "://" not in url_val:
                        if "." in url_val:
                            url_val = "https://" + url_val
                    self.detected_browser_url = url_val
                    return url_val

            # Fallback: DocumentControl Name or ValuePattern
            doc = window.DocumentControl(searchDepth=8)
            if doc.Exists(0.5, 0.1):
                try:
                    vp = doc.GetValuePattern()
                    if vp and vp.Value:
                        self.detected_browser_url = vp.Value.strip()
                        return self.detected_browser_url
                except Exception:
                    pass

            # Fallback: Window Title check
            title = self._get_window_title(hwnd)
            if any(k in title.lower() for k in ["google ai studio", "aistudio", "gemini"]):
                self.detected_browser_url = "https://aistudio.google.com/"
                return self.detected_browser_url

        except Exception as e:
            logger.debug(f"detect_browser_url error: {e}")

        return None

    def refresh_google_ai_studio(self, hwnd=None) -> bool:
        """
        Refreshes the Google AI Studio browser page before executing a step.
        Waits for the page reload to complete and the chat prompt area to become ready.
        Only runs for google_ai_studio.
        """
        if self._editor != "google_ai_studio":
            return False

        if get_playwright_manager:
            try:
                pw = get_playwright_manager(self.browser_session_id)
                if pw.is_connected():
                    self._emit_status("refresh", "🔄 Refreshing Google AI Studio page via Playwright DOM...")
                    return pw.refresh_page()
            except Exception as e:
                logger.debug(f"Playwright refresh error: {e}")

        import ctypes
        user32 = ctypes.windll.user32

        if not hwnd:
            hwnd = self._find_editor_window()
        if not hwnd:
            logger.warning("Cannot refresh Google AI Studio: browser window not found")
            return False

        logger.info(f"🔄 Refreshing Google AI Studio page (HWND: {hwnd}) before step...")
        self._emit_status("refresh", "🔄 Refreshing Google AI Studio page before step...")

        try:
            # 1. Bring window to front
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            time.sleep(0.2)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.3)

            # 2. Trigger browser refresh (Ctrl+R)
            self._press_hotkey("ctrl+r")
            time.sleep(1.5)

            # 3. Wait for page reload to complete and chat screen to stabilize
            import uiautomation as auto
            window = auto.ControlFromHandle(hwnd)
            if not window or not window.Exists(1, 0.2):
                window = auto.WindowControl(searchDepth=1, handle=hwnd)

            doc = None
            max_wait = 20  # seconds
            start_time = time.time()

            while time.time() - start_time < max_wait:
                if self._cancel_wait.is_set():
                    return False

                if window and window.Exists(0.5, 0.1):
                    doc = window.DocumentControl(searchDepth=8)
                    if doc.Exists(0.5, 0.1):
                        doc_rect = doc.BoundingRectangle
                        if doc_rect and doc_rect.width > 100:
                            break
                time.sleep(1.0)

            # Stabilization delay for dynamic components
            time.sleep(2.0)

            # Check if any errors are present immediately after refresh
            errors = self.detect_google_ai_studio_errors(hwnd, doc=doc)
            if errors:
                logger.warning(f"Error detected on Google AI Studio after refresh: {errors}")

            self._emit_status("ready", "✅ Google AI Studio refreshed & ready")
            logger.info("Google AI Studio refreshed successfully.")
            return True

        except Exception as e:
            logger.error(f"Failed to refresh Google AI Studio: {e}")
            return False

    def detect_google_ai_studio_errors(self, hwnd=None, doc=None, allow_ocr: bool = False) -> List[str]:
        """
        Scans Google AI Studio chat screen for active error banners / messages.
        Returns list of detected error strings. Fast by default; OCR is opt-in to prevent lag.
        """
        error_keywords = [
            "unexpected error",
            "quota exceeded",
            "quota limit",
            "please try again later",
            "reached your limit",
            "limit for the day",
            "daily usage limit",
            "upgrade to continue your flow",
            "task timed out",
            "response timed out",
            "response canceled",
            "response cancelled",
            "finish what you were doing",
            "resource has been exhausted",
            "resourceexhausted",
            "rate limit exceeded",
            "model is overloaded",
            "failed to generate",
            "something went wrong",
            "internal error",
            "invalid argument",
            "invalid request",
            "bad request",
            "permission denied",
        ]
        detected = []

        if get_playwright_manager:
            try:
                pw = get_playwright_manager(self.browser_session_id)
                if pw.is_connected():
                    pw_errors = pw.detect_errors()
                    if pw_errors:
                        return pw_errors
            except Exception as e:
                logger.debug(f"Playwright detect_errors: {e}")

        try:
            import uiautomation as auto

            if not doc:
                if not hwnd:
                    hwnd = self._find_editor_window()
                if hwnd:
                    window = auto.ControlFromHandle(hwnd)
                    if window and window.Exists(0.5, 0.1):
                        doc = window.DocumentControl(searchDepth=6)

            if doc and doc.Exists(0.5, 0.1):
                doc_rect = doc.BoundingRectangle
                chat_right = doc_rect.left + int(doc_rect.width * 0.45) if doc_rect else 999999

                # Scan text elements in Document (focusing on left chat screen pane)
                def scan_errors(ctrl, depth=0):
                    if depth > 6:
                        return
                    try:
                        name = (ctrl.Name or "").strip()
                        if name:
                            rect = ctrl.BoundingRectangle
                            is_in_chat = (rect is None or rect.left <= chat_right + 30)
                            if is_in_chat:
                                name_lower = name.lower()
                                for kw in error_keywords:
                                    if kw in name_lower:
                                        if name not in detected:
                                            detected.append(name)
                                        break
                        for child in ctrl.GetChildren():
                            scan_errors(child, depth + 1)
                    except Exception:
                        pass

                scan_errors(doc)

        except Exception as e:
            logger.debug(f"UIA error scan error: {e}")

        # OCR fallback only if explicitly allowed (avoids continuous PowerShell spawns)
        if not detected and allow_ocr:
            try:
                ocr_errors = self._scan_errors_via_ocr(hwnd)
                if ocr_errors:
                    detected.extend(ocr_errors)
            except Exception as e:
                logger.debug(f"OCR error scan error: {e}")

        if detected:
            self.last_ai_studio_error = " | ".join(detected)
            logger.warning(f"⚠️ Google AI Studio error(s) detected: {self.last_ai_studio_error}")
        else:
            self.last_ai_studio_error = None

        return detected

    def _scan_errors_via_ocr(self, hwnd=None) -> List[str]:
        """OCR-based error detector for Google AI Studio chat screen."""
        error_keywords = [
            "unexpected error",
            "quota exceeded",
            "try again later",
            "finish what you were doing",
            "resource has been exhausted",
            "rate limit",
            "model is overloaded",
            "something went wrong",
            "failed to generate",
            "invalid argument",
            "invalid request",
            "bad request",
            "permission denied",
        ]
        script_dir = os.path.dirname(os.path.abspath(__file__))
        ocr_script = os.path.join(script_dir, "ocr_helper.ps1")
        if not os.path.exists(ocr_script):
            return []

        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", ocr_script
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=10)
            if res.returncode == 0 and res.stdout:
                data = json.loads(res.stdout, strict=False)
                found = []
                for line in data.get("lines", []):
                    text = line.get("text", "")
                    text_lower = text.lower()
                    for kw in error_keywords:
                        if kw in text_lower:
                            clean_text = text.strip()
                            if clean_text not in found:
                                found.append(clean_text)
                            break
                return found
        except Exception:
            pass
        return []

    def find_and_click_ocr_target(
        self,
        target_keywords: List[str],
        region_filter: Optional[Tuple[float, float, float, float]] = None,
        hwnd: Optional[int] = None,
        click: bool = True
    ) -> Optional[Tuple[int, int]]:
        """
        Locates a UI element via OCR using spatial suppression and optionally clicks it.
        
        target_keywords: words or phrases to search for (case-insensitive)
        region_filter: tuple of (min_x, max_x, min_y, max_y). If floats <= 1.0,
                       treated as percentage of window / image dimension.
                       If > 1.0, treated as absolute coordinates.
        hwnd: window handle to capture (or uses _find_editor_window)
        click: if True, clicks the center of the matching element
        
        Returns: (x, y) coordinates of the target center, or None if not found.
        """
        import tempfile
        import pyautogui

        if hwnd is None:
            hwnd = self._find_editor_window()

        temp_img = None
        try:
            import pygetwindow as gw
            win = None
            if hwnd:
                wins = [w for w in gw.getAllWindows() if getattr(w, '_hWnd', 0) == hwnd]
                if wins:
                    win = wins[0]

            if win and win.width > 100 and win.height > 100:
                bbox = (win.left, win.top, win.width, win.height)
                img = pyautogui.screenshot(region=bbox)
                offset_x, offset_y = win.left, win.top
            else:
                img = pyautogui.screenshot()
                offset_x, offset_y = 0, 0

            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                temp_img = tf.name
            img.save(temp_img)
            img_w, img_h = img.size

            script_dir = os.path.dirname(os.path.abspath(__file__))
            ocr_script = os.path.join(script_dir, "ocr_helper.ps1")
            if not os.path.exists(ocr_script):
                return None

            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy", "Bypass",
                "-File", ocr_script,
                temp_img
            ]
            res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=12)
            if res.returncode != 0 or not res.stdout:
                return None

            data = json.loads(res.stdout, strict=False)

            # Resolve region filter bounds
            min_x_abs = 0
            max_x_abs = img_w
            min_y_abs = 0
            max_y_abs = img_h
            if region_filter:
                f_min_x, f_max_x, f_min_y, f_max_y = region_filter
                min_x_abs = int(f_min_x * img_w) if f_min_x <= 1.0 else f_min_x
                max_x_abs = int(f_max_x * img_w) if f_max_x <= 1.0 else f_max_x
                min_y_abs = int(f_min_y * img_h) if f_min_y <= 1.0 else f_min_y
                max_y_abs = int(f_max_y * img_h) if f_max_y <= 1.0 else f_max_y

            for line in data.get("lines", []):
                text = line.get("text", "")
                text_lower = text.lower()
                if any(k.lower() in text_lower for k in target_keywords):
                    words = line.get("words", [])
                    if not words:
                        continue
                    lx = words[0]["x"]
                    ly = words[0]["y"]
                    lw = (words[-1]["x"] + words[-1]["w"]) - words[0]["x"]
                    lh = max(w["h"] for w in words)
                    cx = lx + lw // 2
                    cy = ly + lh // 2

                    # Apply spatial suppression
                    if not (min_x_abs <= cx <= max_x_abs and min_y_abs <= cy <= max_y_abs):
                        continue

                    # Absolute screen coordinate
                    target_x = int(offset_x + cx)
                    target_y = int(offset_y + cy)

                    if click:
                        logger.info(f"OCR Match: '{text}' at ({target_x}, {target_y}) — Clicking target.")
                        pyautogui.click(target_x, target_y)
                        time.sleep(0.3)

                    return (target_x, target_y)

            return None
        except Exception as e:
            logger.debug(f"find_and_click_ocr_target failed: {e}")
            return None
        finally:
            if temp_img and os.path.exists(temp_img):
                try:
                    os.remove(temp_img)
                except Exception:
                    pass

    def rotate_google_ai_studio_model(self, hwnd=None) -> bool:
        """Switch to a verified lower model through the AI Studio DOM."""
        if not get_playwright_manager:
            self._emit_status("error", "Model switching requires the Playwright DOM engine.")
            return False
        try:
            pw = get_playwright_manager(self.browser_session_id)
            if not pw.is_connected():
                raise RuntimeError("Click Connect / Open Studio before switching models.")
            state = pw.get_chat_status()
            self._verify_studio_target(pw, state)
            if not state.get("is_ai_studio") or not state.get("chat_ready"):
                raise RuntimeError("Model switching requires a connected AI Studio Build chat screen.")
            before = state.get("model") or "unknown model"
            self._emit_status("typing", f"Quota detected on {before}; looking for a lower enabled Gemini model.")
            if not pw.rotate_model():
                self._emit_status("error", f"No lower model could be verified after {before}; the prompt was not resent.")
                return False
            state = pw.get_chat_status()
            after = state.get("last_model") or state.get("model") or "lower Gemini model"
            self._ai_studio_quota_switch_count += 1
            self._ai_studio_current_model = after
            self._emit_status("waiting", f"Switched from {before} to {after}.")
            return True
        except Exception as exc:
            message = f"Could not switch the AI Studio model: {exc}"
            self._emit_status("error", message)
            logger.exception(message)
            return False

    def republish_and_test_ai_studio(self, hwnd=None) -> bool:
        """Publish or republish through exact AI Studio DOM controls only."""
        if not get_playwright_manager:
            message = "Publishing from Google AI Studio requires the Playwright DOM engine."
            self._emit_status("error", message)
            self._log(message, "error")
            return False
        try:
            pw = get_playwright_manager(self.browser_session_id)
            if not pw.is_connected():
                raise RuntimeError("Click Connect / Open Studio before publishing.")
            state = pw.get_chat_status()
            self._verify_studio_target(pw, state)
            if not state.get("is_ai_studio") or not state.get("chat_ready"):
                raise RuntimeError("Publishing requires the configured Google AI Studio app's Build chat screen.")
            self._emit_status("waiting", "Publish flow: opening the exact Republish or Publish control.")
            success = pw.republish_and_test(status_callback=self._emit_status)
            if success:
                self._emit_status("done", "AI Studio publish/republish completed; the publish panel remains open.")
                self._log("AI Studio publish/republish completed.", "success")
            else:
                self._emit_status("error", "AI Studio did not confirm the publish/republish result.")
                self._log("AI Studio publish/republish was not confirmed.", "error")
            return success
        except Exception as exc:
            message = f"Google AI Studio publish/republish failed: {exc}"
            self._emit_status("error", message)
            self._log(message, "error")
            logger.exception(message)
            return False

    def _send_via_web_uia(self, prompt: str, hwnd=None) -> str:
        """
        Reliable prompt injection into Google AI Studio via Windows UI Automation.

        Strategy (in order of preference):
        1. Use UIA to walk the accessibility tree and find the actual chat input element
           (contenteditable div in Firefox exposes as EditControl or DocumentControl child)
        2. If UIA finds an element → click its bounding rect center + paste + Ctrl+Enter
        3. If UIA can't find it → fall back to safe coordinate zones: try 4 positions in the
           left chat pane working from bottom-up, clicking each and testing if typing registers
        No blind Tab/Enter/Space fallback (those caused misclicks on + upload buttons).
        """
        import ctypes
        import time
        import pyautogui
        pyautogui.FAILSAFE = False
        user32 = ctypes.windll.user32

        if hwnd is None:
            hwnd = self._find_editor_window()
        if not hwnd:
            return self._web_uia_fallback(prompt, hwnd)

        # 1. Bring window to front and maximize
        user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.2)

        self._emit_status("typing", "Typing prompt into Google AI Studio...")

        # 2. Fast check: active generation check without heavy OCR
        gen_check = self._check_google_ai_studio_generation(hwnd, allow_ocr=False)
        if gen_check.get("is_generating"):
            r_text = gen_check.get("running_text") or "ongoing generation"
            self._log(f"Previous conversation is still generating ({r_text}). Waiting...", "info")
            self._emit_status("waiting", f"Waiting for active generation to finish ({r_text})...")
            wait_res = self._wait_for_google_ai_studio_completion(hwnd)
            if wait_res == "cancelled":
                return "⏹ Wait cancelled"
            elif wait_res == "retry_with_new_model":
                return self._send_via_web_uia(prompt, hwnd)
            elif wait_res and wait_res.startswith("error:"):
                return f"❌ {wait_res}"

        # 3. Get window geometry
        win_rect = self._get_window_rect(hwnd)
        if not win_rect:
            w_left, w_top, w_width, w_height = 0, 0, 1280, 800
        else:
            w_left, w_top = win_rect[0], win_rect[1]
            w_width = win_rect[2] - win_rect[0]
            w_height = win_rect[3] - win_rect[1]

        # 4. Deep UIA scan for the prompt input area
        # In Firefox, the Google AI Studio contenteditable div is exposed as an
        # EditControl or a DocumentControl descendant with specific names.
        input_rect = None
        try:
            import uiautomation as auto
            auto.SetGlobalSearchTimeout(0.3)
            win_ctrl = auto.ControlFromHandle(hwnd)
            if win_ctrl and win_ctrl.Exists(0.3, 0.05):
                # Keywords that identify the AI Studio chat input in different views
                prompt_keywords = [
                    "make changes", "ask for anything", "prompt", "message",
                    "type a message", "send a message", "chat", "input"
                ]

                def _scan_for_input(ctrl, max_depth=12):
                    """BFS over UIA tree looking for an editable input matching prompt keywords."""
                    from collections import deque
                    queue = deque([(ctrl, 0)])
                    best = None
                    while queue:
                        node, depth = queue.popleft()
                        if depth > max_depth:
                            continue
                        try:
                            ctrl_type = node.ControlTypeName
                            name = (node.Name or "").lower()
                            is_edit = ctrl_type in ("EditControl", "DocumentControl")
                            # Check if it's a visible edit-like element with prompt keywords
                            if is_edit:
                                try:
                                    r = node.BoundingRectangle
                                    if r and r.width > 100 and r.height > 20:
                                        if any(kw in name for kw in prompt_keywords):
                                            best = r
                                            return best  # Exact match, stop
                                        elif not best:
                                            # Accept any sufficiently large edit in left pane
                                            if r.left < w_left + w_width * 0.55:
                                                best = r
                                except Exception:
                                    pass
                            # Recurse into children
                            try:
                                children = node.GetChildren()
                                for child in children:
                                    queue.append((child, depth + 1))
                            except Exception:
                                pass
                        except Exception:
                            continue
                    return best

                input_rect = _scan_for_input(win_ctrl)
                if input_rect:
                    logger.info(f"UIA found prompt input element at rect: ({input_rect.left},{input_rect.top},{input_rect.width}x{input_rect.height})")
        except Exception as e:
            logger.debug(f"UIA tree scan error: {e}")

        # 5. Compute click target
        if input_rect and input_rect.width > 100:
            # Hit the center of the actual element found in the tree
            click_x = input_rect.left + int(input_rect.width * 0.45)
            click_y = input_rect.top + int(input_rect.height * 0.5)
            logger.info(f"Using UIA element coords: ({click_x}, {click_y})")
        else:
            # Fallback: coordinate zones for AI Studio App Builder left panel.
            # The App Builder left panel is ~30% of window width (chat assistant area).
            # The input "Make changes, add new features..." is at the very bottom of that panel.
            # Center of left 30% panel = 15% from left edge.
            # Input y: approximately 50px above the bottom toolbar row.
            chat_pane_x = w_left + int(w_width * 0.15)  # Center of left 30% pane
            candidate_ys = [
                w_top + w_height - 50,   # Very near bottom (input bar)
                w_top + w_height - 75,
                w_top + w_height - 100,
                w_top + w_height - 130,
            ]
            click_x = chat_pane_x
            click_y = candidate_ys[0]
            logger.info(f"No UIA element found. Using coordinate fallback: ({click_x}, {click_y})")


        # 6. Dismiss any popup/modal
        self._press_key("escape")
        time.sleep(0.1)

        # 7. Click the prompt area
        logger.info(f"Clicking prompt input at ({click_x}, {click_y})")
        pyautogui.click(click_x, click_y)
        time.sleep(0.15)

        # 8. Clear existing text and paste prompt
        #    Do NOT use ctrl+a — it selects the entire PAGE if focus is wrong.
        #    Instead: use Ctrl+Shift+Home to select from cursor to start (scoped to element),
        #    then delete. The input in AI Studio App Builder is usually already empty.
        self._press_key("end")           # Move to end of existing text (if any)
        time.sleep(0.05)
        self._press_hotkey("ctrl+shift+home")   # Select all text back to start, within the focused field
        time.sleep(0.05)
        self._press_key("delete")        # Delete selection
        time.sleep(0.05)

        self._clipboard_set(prompt)
        time.sleep(0.1)
        self._press_hotkey("ctrl+v")
        time.sleep(0.15)


        # Trigger reactive framework change event
        self._press_key("space")
        time.sleep(0.03)
        self._press_key("backspace")
        time.sleep(0.08)

        # 9. Submit via Ctrl+Enter
        logger.info("Submitting via Ctrl+Enter...")
        self._press_hotkey("ctrl+enter")
        time.sleep(0.25)

        # 10. Also click the Send button (↑ arrow) located bottom-right of left chat pane
        # Use UIA to find it precisely, else compute from geometry
        send_clicked = False
        try:
            import uiautomation as auto
            win_ctrl = auto.ControlFromHandle(hwnd)
            if win_ctrl and win_ctrl.Exists(0.2, 0.05):
                for btn_label in ["Send", "Send prompt", "arrow_upward", "Submit"]:
                    btn = win_ctrl.ButtonControl(searchDepth=10, Name=btn_label)
                    if btn and btn.Exists(0.2, 0.05):
                        r = btn.BoundingRectangle
                        if r and r.width > 10:
                            pyautogui.click(r.left + r.width // 2, r.top + r.height // 2)
                            send_clicked = True
                            logger.info(f"Clicked Send button via UIA at ({r.left + r.width//2}, {r.top + r.height//2})")
                            break
        except Exception:
            pass

        if not send_clicked:
            # Coordinate fallback for send button: bottom-right of left chat pane
            chat_right = w_left + int(w_width * 0.44)
            send_x = chat_right - 40
            send_y = w_top + w_height - 45
            logger.info(f"Clicking Send button (coord fallback) at ({send_x}, {send_y})")
            pyautogui.click(send_x, send_y)

        time.sleep(0.2)
        return f"✅ Prompt injected and submitted into Google AI Studio ({len(prompt)} chars)"


    def _web_uia_fallback(self, prompt: str, hwnd=None) -> str:
        """Robust fallback: focuses chat textarea, pastes, dispatches Enter, Ctrl+Enter, and clicks Send button."""
        import pyautogui
        pyautogui.FAILSAFE = False
        import ctypes
        user32 = ctypes.windll.user32

        win_rect = self._get_window_rect(hwnd) if hwnd else None
        if win_rect:
            w_left, w_top, w_right, w_bottom = win_rect
            w_width = w_right - w_left
            w_height = w_bottom - w_top
        else:
            w_left, w_top, w_width, w_height = 0, 0, 1200, 800

        if hwnd:
            try:
                user32.ShowWindow(hwnd, 3)
                user32.SetForegroundWindow(hwnd)
                time.sleep(0.3)
            except Exception:
                pass

        # 1. Click into Chat input area (~35% from left, ~85px from bottom)
        input_x = w_left + int(w_width * 0.35)
        input_y = w_top + w_height - 85
        logger.info(f"Fallback: Clicking chat input area at ({input_x}, {input_y})")
        pyautogui.click(input_x, input_y)
        time.sleep(0.4)

        try:
            import uiautomation as auto
            root = auto.GetRootControl()
            dialog = root.TextControl(searchDepth=14, Name="Select or upload a file")
            if dialog.Exists(0.2, 0.05):
                logger.warning("Fallback accidentally opened file upload dialog. Closing it and shifting click right.")
                self._press_key("escape")
                time.sleep(0.4)
                input_x += 180
                pyautogui.click(input_x, input_y)
                time.sleep(0.2)
        except Exception:
            pass
        # 2. Clear existing text — use Ctrl+Shift+Home (selects to start within focused field)
        #    NOT ctrl+a which selects the entire page
        self._press_key("end")
        time.sleep(0.05)
        self._press_hotkey("ctrl+shift+home")
        time.sleep(0.05)
        self._press_key("delete")
        time.sleep(0.08)


        # 3. Paste prompt
        self._clipboard_set(prompt)
        time.sleep(0.15)
        self._press_hotkey("ctrl+v")
        time.sleep(0.3)

        # 4. Trigger input change event
        self._press_key("space")
        time.sleep(0.05)
        self._press_key("backspace")
        time.sleep(0.2)

        # 5. SUBMIT VIA ENTER
        logger.info("Fallback: Pressing Enter...")
        self._press_key("enter")
        time.sleep(0.3)

        # 6. SUBMIT VIA CTRL+ENTER
        logger.info("Fallback: Pressing Ctrl+Enter...")
        self._press_hotkey("ctrl+enter")
        time.sleep(0.3)

        # 7. CLICK SEND BUTTON ICON (.send-button at ~38% width, ~65px from bottom)
        send_x = w_left + int(w_width * 0.38)
        send_y = w_top + w_height - 65
        logger.info(f"Fallback: Clicking Send button icon at ({send_x}, {send_y})")
        pyautogui.click(send_x, send_y)
        time.sleep(0.4)

        # 8. TAB + ENTER (Fallback for when coordinates miss and Ctrl+Enter fails)
        logger.info("Fallback: Pressing Tab then Enter (to target Send button)...")
        self._press_key("tab")
        time.sleep(0.1)
        self._press_key("enter")
        time.sleep(0.1)
        self._press_key("space")
        time.sleep(0.3)

        return f"✅ Prompt injected and submitted into Google AI Studio ({len(prompt)} chars)"

    def _get_window_rect(self, hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
        """Get window bounding rectangle (left, top, right, bottom) via Win32 API.
        Returns (left, top, right, bottom) tuple or None if unavailable.
        """
        if not hwnd:
            return None
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return (rect.left, rect.top, rect.right, rect.bottom)
        except Exception as e:
            logger.debug(f"Error getting window rect for hwnd {hwnd}: {e}")
        return None

    def _find_editor_window(self) -> Optional[int]:
        """Find and reserve one visible editor window for this workflow bridge."""
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32

            search_terms = self._get_window_keywords()
            if not search_terms:
                return None

            EnumWindowsProc = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )

            title_matches = []

            def window_title(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return ""
                buff = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buff, length + 1)
                return buff.value

            def enum_callback(hwnd, lparam):
                if user32.IsWindowVisible(hwnd):
                    title = window_title(hwnd)
                    if any(term.lower() in title.lower() for term in search_terms):
                        title_matches.append((int(hwnd), title))
                return True

            user32.EnumWindows(EnumWindowsProc(enum_callback), 0)
            candidate_windows = title_matches
            if not candidate_windows:
                pids = set(self._get_editor_pids())
                if not pids:
                    return None

                def enum_pid_callback(hwnd, lparam):
                    if user32.IsWindowVisible(hwnd):
                        pid = wintypes.DWORD()
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        if pid.value in pids:
                            candidate_windows.append((int(hwnd), window_title(hwnd)))
                    return True

                user32.EnumWindows(EnumWindowsProc(enum_pid_callback), 0)

            if not candidate_windows:
                return None
            session = self.browser_session_id
            target_path = str(self._project_path.resolve())
            target_key = os.path.normcase(target_path)
            with self._window_assignment_lock:
                used = set()
                for owner, assigned_hwnd in list(self._window_assignments.items()):
                    if not user32.IsWindowVisible(assigned_hwnd):
                        self._window_assignments.pop(owner, None)
                        self._window_assignment_paths.pop(owner, None)
                    elif owner != session:
                        used.add(assigned_hwnd)
                previous = self._window_assignments.get(session)
                previous_path = self._window_assignment_paths.get(session)
                if previous_path and os.path.normcase(previous_path) != target_key:
                    self._window_assignments.pop(session, None)
                    self._window_assignment_paths.pop(session, None)
                    previous = None
                if (previous in [hwnd for hwnd, _title in candidate_windows]
                        and user32.IsWindowVisible(previous)):
                    if (
                        self._editor != "antigravity"
                        or self._antigravity_project_matches(previous, self._project_path.name)
                    ):
                        return previous
                    self._window_assignments.pop(session, None)
                    self._window_assignment_paths.pop(session, None)
                    previous = None

                if self._editor == "antigravity":
                    all_candidates = candidate_windows
                    candidate_windows, provisional = self._select_antigravity_windows(
                        candidate_windows, target_path, used
                    )
                    candidate_windows = [
                        (hwnd, title) for hwnd, title in candidate_windows
                        if hwnd not in used
                    ]
                    if not candidate_windows:
                        candidate_windows = [
                            (hwnd, title) for hwnd, title in all_candidates
                            if hwnd not in used
                            and self._antigravity_project_matches(hwnd, self._project_path.name)
                        ]
                    if not candidate_windows:
                        return None
                    if provisional:
                        logger.info(
                            "Using the only unassigned Antigravity window as a provisional candidate; "
                            "the selected project route must be verified before sending."
                        )

                candidates = [hwnd for hwnd, _title in candidate_windows]
                selected = next((hwnd for hwnd in candidates if hwnd not in used), None)
                if selected is None:
                    # Never send into another workflow's Antigravity window just
                    # because it is the only matching process currently open.
                    return None
                self._window_assignments[session] = selected
                self._window_assignment_paths[session] = target_key
            return selected

        except Exception as e:
            logger.debug(f"Could not find editor window: {e}")
            return None

    @staticmethod
    def _window_title_matches_project(title: str, project_path: str | Path) -> bool:
        """Match the selected folder as a complete title token, avoiding prefix collisions."""
        project_name = Path(project_path).name.strip()
        if not project_name:
            return False
        pattern = rf"(?<![\w]){re.escape(project_name)}(?![\w])"
        return bool(re.search(pattern, str(title or ""), re.IGNORECASE))

    @classmethod
    def _select_antigravity_windows(
        cls,
        candidate_windows: List[tuple[int, str]],
        project_path: str | Path,
        used_hwnds: set[int],
    ) -> tuple[List[tuple[int, str]], bool]:
        """Prefer exact project titles; allow one idle candidate for route verification."""
        exact = [
            (hwnd, title) for hwnd, title in candidate_windows
            if hwnd not in used_hwnds
            and cls._window_title_matches_project(title, project_path)
        ]
        if exact:
            return exact, False
        available = [
            (hwnd, title) for hwnd, title in candidate_windows
            if hwnd not in used_hwnds
        ]
        if len(available) == 1:
            # A generic/native Electron title is common. This candidate is only
            # safe because _ensure_antigravity_workflow_target verifies its
            # selected project and route before the prompt can be submitted.
            return available, True
        return [], False

    def _interaction_lock(self, hwnd=None):
        key = ("hwnd", int(hwnd)) if hwnd else ("editor", self._editor)
        with self._window_assignment_lock:
            if key not in self._interaction_locks:
                self._interaction_locks[key] = threading.RLock()
            return self._interaction_locks[key]

    def _get_window_title(self, hwnd) -> str:
        """Get the current title of a window"""
        try:
            import ctypes
            user32 = ctypes.windll.user32
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buff, length + 1)
                return buff.value
        except Exception:
            pass
        return ""

    def _get_window_keywords(self) -> List[str]:
        keywords = {
            "antigravity": ["Antigravity", "antigravity"],
            "windsurf": ["Windsurf", "windsurf"],
            "windsurf_next": ["Windsurf Next", "windsurf-next", "Windsurf", "windsurf"],
            "cursor": ["Cursor", "cursor"],
            "vscode": ["Visual Studio Code", "Code"],
            "codex": ["Codex", "codex"],
            "google_ai_studio": ["Google AI Studio", "Gemini", "aistudio", "AI Studio"],
        }
        override = os.getenv(f"{self._editor.upper()}_WINDOW_KEYWORDS")
        if override:
            return [item.strip() for item in override.split(",") if item.strip()]
        return keywords.get(self._editor, [])

    def _get_process_names(self) -> List[str]:
        override = os.getenv(f"{self._editor.upper()}_PROCESS_NAMES")
        if override:
            return [item.strip() for item in override.split(",") if item.strip()]
        return self.EDITORS[self._editor].get("process_names", [])

    def _get_editor_pids(self) -> List[int]:
        process_names = self._get_process_names()
        if not process_names:
            return []

        try:
            import csv
            output = subprocess.check_output(
                ["tasklist", "/FO", "CSV", "/NH"],
                shell=True, text=True, stderr=subprocess.DEVNULL
            )
            pids = []
            for row in csv.reader(output.splitlines()):
                if len(row) < 2:
                    continue
                image_name = row[0]
                pid_str = row[1]
                for pname in process_names:
                    if pname.lower() == image_name.lower():
                        try:
                            pids.append(int(pid_str))
                        except ValueError:
                            pass
            return pids
        except Exception:
            return []

    def _wait_for_antigravity_completion(self, hwnd, start_time: float) -> str:
        """Wait for the already-submitted Antigravity turn across transient UIA/COM errors."""
        last_markerless_response = ""
        markerless_response_stable_count = 0
        poll_interval = max(0.1, float(getattr(self, "_poll_interval", 1.0)))
        transient_read_errors = 0
        route_mismatch_count = 0
        route_read_errors = 0
        unreadable_snapshot_count = 0
        expected_project_id = str(getattr(self, "_antigravity_project_id", "") or "")
        expected_conversation_id = str(getattr(self, "_antigravity_conversation_id", "") or "")
        baseline = getattr(self, "_antigravity_wait_baseline", None) or {}
        try:
            baseline_user_count = int(baseline.get("user_count", 0))
        except (TypeError, ValueError):
            baseline_user_count = 0
        last_detail = "No Antigravity reply state was readable"

        while True:
            if self._cancel_wait.is_set():
                return "cancelled"
            elapsed = time.time() - start_time
            if elapsed >= self._completion_timeout:
                return (
                    f"error: Antigravity timed out after {self._completion_timeout}s. "
                    f"Last observed state: {last_detail}. The step remains pending; "
                    "the prompt was not resent and no later step was sent."
                )

            try:
                generating = self.visual_detector.is_generating(hwnd) if hwnd else False
                visual_state = getattr(self.visual_detector, "_last_state", "unknown")
                snapshot = self._antigravity_conversation_snapshot(hwnd) if hwnd else None
                if snapshot is not None and generating:
                    snapshot["generation_active"] = True

                route_detail = ""
                if expected_project_id or expected_conversation_id:
                    try:
                        chat_state = self._antigravity_page_state(hwnd) if hwnd else {}
                    except Exception as exc:
                        route_read_errors += 1
                        route_detail = "Antigravity project/chat route is unreadable"
                        last_detail = f"Antigravity project/chat route could not be verified: {exc}"
                        if route_read_errors >= 15:
                            return (
                                "error: Antigravity's project/chat route stayed unreadable for 15 checks. "
                                "The submitted step remains pending; it was not resent and no later step was sent."
                            )
                        chat_state = None
                    else:
                        route_read_errors = 0
                else:
                    chat_state = None

                if chat_state is not None:
                    current_conversation_id = str(chat_state.get("conversation_id") or "")
                    route_matches = (
                        not expected_project_id
                        or self._antigravity_state_matches_project(
                            hwnd, chat_state, expected_project_id
                        )
                    )
                    if (
                        not route_matches
                        and expected_conversation_id
                        and self._antigravity_same_verified_chat(
                            chat_state,
                            getattr(getattr(self, "_project_path", None), "name", ""),
                            expected_conversation_id,
                        )
                    ):
                        # Reauthentication can rotate the local project route
                        # while preserving the exact verified chat.
                        route_matches = True
                        if chat_state.get("project_id"):
                            expected_project_id = str(chat_state["project_id"])
                            self._antigravity_project_id = expected_project_id
                    conversation_matches = (
                        not expected_conversation_id
                        or current_conversation_id == expected_conversation_id
                    )
                    if chat_state.get("is_home") and expected_conversation_id:
                        conversation_matches = False

                    if not route_matches:
                        route_detail = (
                            "Antigravity is no longer showing the verified iCampus_Website project"
                        )
                    elif not conversation_matches:
                        route_detail = (
                            "Antigravity left the verified chat for this submitted step"
                        )
                    elif not expected_conversation_id and current_conversation_id:
                        # A workflow can start from the project home route. Bind
                        # the newly-created chat once Antigravity exposes it.
                        expected_conversation_id = current_conversation_id
                        self._antigravity_conversation_id = current_conversation_id

                    if route_detail:
                        route_mismatch_count += 1
                        last_detail = route_detail
                        if route_mismatch_count >= 3:
                            return (
                                f"error: {route_detail}. The prompt was already submitted and "
                                "will not be resent; this step remains pending and no later step was sent."
                            )
                    else:
                        route_mismatch_count = 0

                if snapshot is None:
                    unreadable_snapshot_count += 1
                    if unreadable_snapshot_count >= 15:
                        return (
                            "error: Antigravity's response controls stayed unreadable for 15 checks. "
                            "The submitted step remains pending; it was not resent and no later step was sent."
                        )
                else:
                    unreadable_snapshot_count = 0

                if (
                    snapshot is not None
                    and int(snapshot.get("user_count", 0) or 0) <= baseline_user_count
                    and elapsed >= 30
                    and not generating
                ):
                    return (
                        "error: Antigravity did not show the submitted prompt in the verified "
                        "iCampus_Website chat within 30 seconds. The step remains pending; "
                        "the prompt was not resent and no later step was sent."
                    )

                can_advance, detail = self._antigravity_completion_gate(
                    self._antigravity_wait_baseline, snapshot
                )
                if snapshot is None:
                    transient_read_errors += 1
                    detail = "Antigravity's accessibility tree is temporarily unavailable; retrying the completion check"
                else:
                    transient_read_errors = 0

                if detail == "Antigravity cancelled this step":
                    return "error: Antigravity cancelled this step; it remains pending and the next step was not sent."
                if detail.startswith("Antigravity finished with "):
                    return f"error: {detail} The next workflow step was not sent."

                if can_advance and snapshot:
                    try:
                        self._antigravity_expected_user_message_count = int(snapshot.get("user_count", 0))
                    except (TypeError, ValueError):
                        pass
                    try:
                        chat_state = self._antigravity_page_state(hwnd) if hwnd else {}
                        if chat_state.get("conversation_id"):
                            self._antigravity_conversation_id = chat_state["conversation_id"]
                    except Exception as exc:
                        logger.debug("Transient Antigravity chat identity read failed: %s", exc)

                if detail == "Antigravity response present without a duration marker":
                    (
                        last_markerless_response,
                        markerless_response_stable_count,
                        markerless_is_stable,
                    ) = self._antigravity_markerless_response_stability(
                        snapshot,
                        last_markerless_response,
                        markerless_response_stable_count,
                    )
                    can_advance = markerless_is_stable
                    if not markerless_is_stable:
                        detail = (
                            "Waiting for Antigravity response text to stabilize "
                            f"({markerless_response_stable_count}/4)"
                        )
                else:
                    last_markerless_response = ""
                    markerless_response_stable_count = 0

                if route_detail:
                    if route_read_errors:
                        detail = f"{route_detail} ({route_read_errors}/15 reads)"
                    else:
                        detail = f"{route_detail} ({route_mismatch_count}/3 checks)"
                    can_advance = False
                last_detail = detail

                if can_advance:
                    logger.info("Antigravity completion confirmed from the current response and ready composer")
                    return "done"

                if generating or visual_state == "generating":
                    detail = f"🔴 Antigravity is generating · {detail}"
                elif transient_read_errors:
                    detail = f"Antigravity UI read retry {transient_read_errors} · {detail}"
                else:
                    detail = f"Antigravity · {detail}"
                self._emit_status(
                    "waiting",
                    f"{detail} ({int(elapsed)}s). The submitted prompt will not be resent.",
                )
            except Exception as exc:
                # Electron/UIA may transiently throw COM subscriber errors
                # even after prompt submission. Preserve this turn and retry
                # observation only; never type or submit again from this loop.
                transient_read_errors += 1
                logger.warning(
                    "Transient Antigravity completion-state read failed (retry %s): %s",
                    transient_read_errors,
                    exc,
                )
                self._emit_status(
                    "waiting",
                    "Antigravity temporarily rejected a UI state read; retrying completion detection. "
                    "The prompt is already submitted and will not be resent.",
                )

            if self._cancel_wait.wait(timeout=poll_interval):
                return "cancelled"

    def _wait_for_completion(self) -> str:
        """Wait for the AI conversation to finish.
        Returns: 'done', 'timeout', or 'cancelled'

        Detection strategy:
        1. Check if editor window title contains 'thinking/generating' keywords
        2. Monitor editor process CPU -- high CPU = still working
        3. When title stabilizes AND CPU drops, conversation is done
        4. Fallback: timeout after _completion_timeout seconds
        """
        editor_config = self.EDITORS[self._editor]
        thinking_keywords = editor_config.get("thinking_keywords", [])
        start_time = time.time()

        hwnd = self._find_editor_window()

        # Dedicated smart wait for Google AI Studio (prevents premature exit while AI is still generating)
        if self._editor == "google_ai_studio":
            return self._wait_for_google_ai_studio_completion(hwnd)

        # Antigravity's Electron accessibility provider can throw transient
        # COM subscriber errors while rebuilding its tree. Keep polling the
        # already-submitted turn instead of failing the step after one missed
        # read; this path never resends the prompt.
        if self._editor == "antigravity":
            return self._wait_for_antigravity_completion(hwnd, start_time)

        # Wait a moment for the AI to start processing
        time.sleep(3.0)

        # Track title stability: must be stable for N consecutive checks
        stable_count = 0
        required_stable = 3  # must be stable for 3 x poll_interval
        last_title = ""
        was_thinking = False
        last_markerless_response = ""
        markerless_response_stable_count = 0

        while True:
            elapsed = time.time() - start_time

            # check for popups and allow them
            clicked_popup = self._check_and_allow()
            if clicked_popup:
                # We just clicked "Run" or "Allow". Reserving time for the terminal to launch.
                stable_count = 0
                time.sleep(1.0)
                continue

            # Check cancel
            if self._cancel_wait.is_set():
                return "cancelled"

            # Check timeout
            if elapsed >= self._completion_timeout:
                return "timeout"

            # --- Detection Logic ---
            
            detail_parts = []
            is_thinking = False
            
            # Use strict visual detection if we are using antigravity
            if self._editor == "antigravity":
                try:
                    is_generating_visually = self.visual_detector.is_generating(hwnd)
                except Exception as exc:
                    logger.debug("Antigravity stop-control image check failed: %s", exc)
                    is_generating_visually = False
                if is_generating_visually:
                    detail_parts.append("🔴 Image: Generating")
                    is_thinking = True
                    was_thinking = True
                    stable_count = 0  # reset stability since it's definitely working
                else:
                    state = self.visual_detector._last_state
                    if state == "ready_blue":
                        detail_parts.append("🔵 Image: Ready (Text)")
                        # If we see the blue arrow, it is definitely done generating
                        is_thinking = False
                        # Removed the artificial stable_count accelerator here!
                        # The "Run Alt+Enter" button is ALSO blue. Accelerating here caused the bug where
                        # the script thought it was finished when a "Run" prompt simply appeared.
                    elif state == "ready_empty":
                        detail_parts.append("⚪ Image: Ready (Empty)")
                        is_thinking = False
                    else:
                        detail_parts.append("Image Check Failed")

                # Read the current turn after checking the red Stop control.
                # Electron may briefly reject an accessibility COM call while
                # it rebuilds the tree; that is a missed poll, not a failed
                # workflow step.
                try:
                    snapshot = self._antigravity_conversation_snapshot(hwnd) if hwnd else None
                except Exception as exc:
                    logger.debug("Transient Antigravity completion read failed: %s", exc)
                    snapshot = None
                if snapshot is not None and is_generating_visually:
                    snapshot["generation_active"] = True
                can_advance, gate_detail = self._antigravity_completion_gate(
                    self._antigravity_wait_baseline, snapshot
                )
                if can_advance and snapshot:
                    try:
                        self._antigravity_expected_user_message_count = int(
                            snapshot.get("user_count", 0)
                        )
                    except (TypeError, ValueError):
                        pass
                    if hwnd:
                        try:
                            chat_state = self._antigravity_page_state(hwnd)
                            if chat_state.get("conversation_id"):
                                self._antigravity_conversation_id = chat_state["conversation_id"]
                        except Exception as exc:
                            logger.debug("Could not refresh Antigravity chat identity: %s", exc)
                if gate_detail == "Antigravity cancelled this step":
                    return "error: Antigravity cancelled this step; it remains pending and the next step was not sent."
                if gate_detail.startswith("Antigravity finished with "):
                    return f"error: {gate_detail} The next workflow step was not sent."
                if can_advance and gate_detail in (
                    "Antigravity response controls confirm completion",
                    "Antigravity response completed",
                ):
                    logger.info("Antigravity completion confirmed by current-turn UI controls/status")
                    return "done"
                if gate_detail == "Antigravity response present without a duration marker":
                    (
                        last_markerless_response,
                        markerless_response_stable_count,
                        markerless_is_stable,
                    ) = self._antigravity_markerless_response_stability(
                        snapshot,
                        last_markerless_response,
                        markerless_response_stable_count,
                    )
                    can_advance = markerless_is_stable
                    if not markerless_is_stable:
                        gate_detail = (
                            "Waiting for Antigravity response text to stabilize "
                            f"({markerless_response_stable_count}/4)"
                        )
                else:
                    last_markerless_response = ""
                    markerless_response_stable_count = 0
                if not can_advance:
                    is_thinking = True
                    was_thinking = True
                    stable_count = 0
                    detail_parts.append(gate_detail)

            current_title = ""
            if hwnd:
                current_title = self._get_window_title(hwnd)

            # Check if title shows thinking/generating (Fallback/Augment)
            if self._editor != "antigravity" or self.visual_detector._last_state == "unknown":
                title_is_thinking = False
                for kw in thinking_keywords:
                    if kw.lower() in current_title.lower():
                        title_is_thinking = True
                        was_thinking = True
                        break
                is_thinking = is_thinking or title_is_thinking

            # Check process CPU usage (Fallback/Augment)
            cpu_busy = False
            if self._editor != "antigravity" or self.visual_detector._last_state == "unknown":
                if self._editor != "google_ai_studio":
                    cpu_busy = self._is_editor_cpu_busy()

            # Web DOM Explicit Check (Google AI Studio)
            if self._editor == "google_ai_studio":
                # Check for active errors (filtering out historical errors from scrollback)
                web_errors = self.detect_google_ai_studio_errors(hwnd)
                pre_errors = getattr(self, "_pre_prompt_errors", set())
                new_errors = [e for e in web_errors if e not in pre_errors]
                if new_errors:
                    err_msg = " | ".join(new_errors)
                    is_quota = is_google_ai_studio_quota_error(err_msg)
                    if is_quota and getattr(self, "auto_rotate_model", True):
                        self._emit_status("typing", "Quota exceeded. Switching to another available model...")
                        logger.warning(f"Quota error detected: {err_msg}. Triggering model rotation...")
                        rotated = self.rotate_google_ai_studio_model(hwnd)
                        if rotated:
                            return "retry_with_new_model"

                    self._emit_status("error", f"❌ AI Studio Error: {err_msg}")
                    return f"error: {err_msg}"

                # Override title/CPU checks with true Web DOM reflection
                is_thinking = self._is_web_generating(hwnd)
                if is_thinking:
                    was_thinking = True
                    stable_count = 0

            # Status update
            if is_thinking and not "🔴 Image: Generating" in detail_parts:
                detail_parts.append("AI is thinking")
            if cpu_busy:
                detail_parts.append("high CPU")
            detail_parts.append(f"{int(elapsed)}s elapsed")
            self._emit_status("waiting", f"🔵 {' | '.join(detail_parts)}")

            # If NOT thinking AND CPU is low AND title is stable
            if not is_thinking and not cpu_busy:
                if current_title == last_title:
                    stable_count += 1
                else:
                    stable_count = 0

                # Require either: was_thinking and now stable, OR stable for longer
                if was_thinking and stable_count >= required_stable:
                    return "done"
                elif stable_count >= (required_stable + 3):  # extra patience if we never saw thinking
                    return "done"
            else:
                stable_count = 0

            last_title = current_title

            if self._cancel_wait.wait(timeout=self._poll_interval):
                return "cancelled"

    def _get_chat_ocr_lines(self, hwnd=None) -> List[str]:
        """Runs fast local WinRT OCR on the left chat pane of the Google AI Studio window."""
        import tempfile
        import pyautogui

        if hwnd is None:
            hwnd = self._find_editor_window()
        if not hwnd:
            return []

        win_rect = self._get_window_rect(hwnd)
        if not win_rect:
            return []

        w_left, w_top, w_right, w_bottom = win_rect
        w_width = w_right - w_left
        w_height = w_bottom - w_top
        if w_width <= 100 or w_height <= 100:
            return []

        # Crop strictly to the chat pane (left ~45% of browser window)
        chat_w = int(w_width * 0.45)
        bbox = (w_left, w_top, chat_w, w_height)

        temp_img = None
        try:
            img = pyautogui.screenshot(region=bbox)
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                temp_img = tf.name
            img.save(temp_img)

            script_dir = os.path.dirname(os.path.abspath(__file__))
            ocr_script = os.path.join(script_dir, "ocr_helper.ps1")
            if not os.path.exists(ocr_script):
                return []

            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy", "Bypass",
                "-File", ocr_script,
                temp_img
            ]
            res = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=6)
            if res.returncode == 0 and res.stdout:
                data = json.loads(res.stdout, strict=False)
                lines = [l.get("text", "").strip() for l in data.get("lines", []) if l.get("text", "").strip()]
                return lines
        except Exception as e:
            logger.debug(f"OCR chat lines error: {e}")
        finally:
            if temp_img and os.path.exists(temp_img):
                try:
                    os.remove(temp_img)
                except Exception:
                    pass
        return []

    def _check_google_ai_studio_generation(self, hwnd=None, allow_ocr: bool = False) -> Dict[str, Any]:
        """
        Scans Google AI Studio chat screen to determine active generation status.
        Fast by default (depth <= 6); OCR is opt-in to eliminate background CPU spikes.
        """
        if get_playwright_manager:
            try:
                pw = get_playwright_manager(self.browser_session_id)
                if pw.is_connected():
                    pw_gen = pw.is_generating()
                    is_gen = pw_gen.get("is_generating", False)
                    status_text = pw_gen.get("status_text", "")
                    return {
                        "is_generating": is_gen,
                        "is_finished": not is_gen,
                        "running_text": status_text if is_gen else "",
                        "ran_text": status_text if not is_gen else "",
                        "has_stop_btn": pw_gen.get("has_stop_btn", False),
                        "has_send_btn": pw_gen.get("has_send_btn", False),
                    }
            except Exception as e:
                logger.debug(f"Playwright is_generating error: {e}")

        if hwnd is None:
            hwnd = self._find_editor_window()

        info = {
            "is_generating": False,
            "is_finished": False,
            "running_text": "",
            "ran_text": "",
            "has_stop_btn": False,
            "has_send_btn": False,
        }
        if not hwnd:
            return info

        # --- 1. Fast UIA DOM Inspection ---
        try:
            import uiautomation as auto
            window = auto.ControlFromHandle(hwnd)
            if not window or not window.Exists(0.3, 0.1):
                window = auto.WindowControl(searchDepth=1, handle=hwnd)

            if window and window.Exists(0.3, 0.1):
                doc = window.DocumentControl(searchDepth=6)
                if doc and doc.Exists(0.3, 0.1):
                    doc_rect = doc.BoundingRectangle
                    chat_right = (doc_rect.left + int(doc_rect.width * 0.45)) if doc_rect else 999999
                    chat_bottom = doc_rect.bottom if doc_rect else 999999

                    nodes_scanned = 0
                    def scan_node(ctrl, depth=0):
                        nonlocal nodes_scanned
                        if depth > 6 or nodes_scanned > 60:
                            return
                        try:
                            nodes_scanned += 1
                            rect = ctrl.BoundingRectangle
                            # Restrict search strictly to the chat screen (left ~45%)
                            if rect and rect.left > chat_right + 40:
                                return

                            name = (ctrl.Name or "").strip()
                            name_lower = name.lower()
                            help_lower = (ctrl.HelpText or "").lower()
                            c_type = ctrl.ControlTypeName

                            # 1. "Running for <N>s" indicator
                            if "running for" in name_lower or "running for" in help_lower:
                                info["is_generating"] = True
                                info["running_text"] = name or "Running for"
                            elif "ran for" in name_lower or "ran for" in help_lower:
                                info["ran_text"] = name or "Ran for"
                                info["is_finished"] = True

                            # 2. Stop Button in chat input area
                            if c_type in ("ButtonControl", "Button"):
                                if any(s in name_lower or s in help_lower for s in ["stop", "stop generating", "stop generation", "cancel"]):
                                    if rect and rect.bottom >= chat_bottom - 180:
                                        info["has_stop_btn"] = True
                                        info["is_generating"] = True
                                elif any(s in name_lower or s in help_lower for s in ["send", "arrow_upward_alt", "↑", "submit"]):
                                    if rect and rect.bottom >= chat_bottom - 180:
                                        info["has_send_btn"] = True

                            # 3. Text/Icon controls representing stop
                            if ("stop" in name_lower or "cancel" in name_lower) and c_type in ("TextControl", "Text", "ImageControl", "Image"):
                                if rect and rect.bottom >= chat_bottom - 180:
                                    info["has_stop_btn"] = True
                                    info["is_generating"] = True

                            for child in ctrl.GetChildren():
                                scan_node(child, depth + 1)
                        except Exception:
                            pass

                    scan_node(doc)
        except Exception as e:
            logger.debug(f"UIA generation check error: {e}")

        # --- 2. OCR Fallback ONLY if explicitly allowed ---
        if not info["is_generating"] and not info["is_finished"] and allow_ocr:
            try:
                ocr_lines = self._get_chat_ocr_lines(hwnd)
                for line in ocr_lines:
                    t = line.lower()
                    is_model_header = any(m in t for m in ["gemin", "flash", "pro", "2.5", "2.0", "1.5"])
                    if "running for" in t or ("running" in t and "for" in t) or ("rurnnq" in t) or ("rurning" in t) or (is_model_header and any(r in t for r in ["rurn", "runn", "running"])):
                        info["is_generating"] = True
                        info["running_text"] = line
                        break
                    elif "ran for" in t or ("ran" in t and "for" in t) or (is_model_header and "ran" in t):
                        info["ran_text"] = line
                        info["is_finished"] = True
            except Exception as e:
                logger.debug(f"OCR generation check error: {e}")

        return info

    def _is_web_generating(self, hwnd=None) -> bool:
        """Dynamically check if Google AI Studio is currently generating."""
        gen_state = self._check_google_ai_studio_generation(hwnd)
        return bool(gen_state.get("is_generating", False))

    def _click_proceed_uia(self, hwnd=None) -> bool:
        """
        Detect and click the AI Studio App Builder 'Proceed' plan button.
        Uses three strategies in order: UIA tree, PIL pixel scan, coordinate fallback.
        Returns True if the button was found and clicked.
        """
        proceed_labels = {"proceed", "continue", "apply", "confirm", "approve", "execute"}
        try:
            import pyautogui
            import win32gui

            # Get browser window rect
            w_left, w_top, w_right, w_bottom = (0, 0, 0, 0)
            if hwnd:
                try:
                    w_left, w_top, w_right, w_bottom = win32gui.GetWindowRect(hwnd)
                except Exception:
                    pass
            w_width = w_right - w_left
            w_height = w_bottom - w_top

            # ── Strategy 1: UIA tree scan ───────────────────────────────────────
            try:
                import uiautomation as auto
                root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetRootControl()
                queue = [(root, 0)]
                while queue:
                    node, depth = queue.pop(0)
                    if depth > 12:
                        continue
                    try:
                        ctrl_type = getattr(node, "ControlType", None)
                        name = (getattr(node, "Name", None) or "").strip().lower()
                        # Match exact label OR partial match (e.g. "Proceed to implementation")
                        matched = name in proceed_labels or any(
                            lbl in name for lbl in proceed_labels
                        )
                        if ctrl_type == auto.ControlType.ButtonControl and matched:
                            r = node.BoundingRectangle
                            # Fix: BoundingRectangle has left/top/right/bottom, NOT width()/height()
                            rw = r.right - r.left
                            rh = r.bottom - r.top
                            cx = r.left + rw // 2
                            cy = r.top + rh // 2
                            if cx > 0 and cy > 0 and rw > 10:
                                logger.info(f"UIA proceed: '{name}' at ({cx},{cy})")
                                pyautogui.click(cx, cy)
                                time.sleep(0.5)
                                return True
                    except Exception:
                        pass
                    try:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        pass
            except Exception as uia_err:
                logger.debug(f"UIA proceed scan: {uia_err}")

            # ── Strategy 2: PIL pixel scan — find "Proceed" button by color ───
            # The Proceed button in AI Studio is a dark-filled primary button.
            # Scan the bottom 40% of the left 35% of the window.
            if w_width > 100 and w_height > 100:
                try:
                    from PIL import ImageGrab, Image
                    # Only scan the left panel, bottom 40%
                    scan_left = w_left
                    scan_top = w_top + int(w_height * 0.60)
                    scan_right = w_left + int(w_width * 0.35)
                    scan_bottom = w_bottom
                    img = ImageGrab.grab(bbox=(scan_left, scan_top, scan_right, scan_bottom))
                    img_rgb = img.convert("RGB")
                    width, height = img_rgb.size

                    # Look for rows of pixels that are dark (filled button background)
                    # Proceed button is typically dark (#1a73e8 blue or dark gray/black)
                    found_rows = []
                    for y in range(height - 5, max(0, height - 120), -1):
                        dark_pixels = 0
                        for x in range(5, min(width, 200)):
                            r, g, b = img_rgb.getpixel((x, y))
                            # Dark/filled button: low luminance or Google blue
                            lum = (r * 299 + g * 587 + b * 114) // 1000
                            if lum < 80 or (b > 150 and b > r * 1.3 and b > g * 1.1):
                                dark_pixels += 1
                        if dark_pixels > 30:
                            found_rows.append(y)

                    if found_rows:
                        btn_y_local = found_rows[0]
                        # Find horizontal center of the dark region in this row
                        row_y = found_rows[0]
                        dark_xs = []
                        for x in range(5, min(width, 200)):
                            r, g, b = img_rgb.getpixel((x, row_y))
                            lum = (r * 299 + g * 587 + b * 114) // 1000
                            if lum < 80 or (b > 150 and b > r * 1.3):
                                dark_xs.append(x)
                        if dark_xs:
                            btn_cx = scan_left + (dark_xs[0] + dark_xs[-1]) // 2
                            btn_cy = scan_top + btn_y_local
                            logger.info(f"PIL scan: proceed button region at ({btn_cx},{btn_cy})")
                            pyautogui.click(btn_cx, btn_cy)
                            time.sleep(0.5)
                            return True
                except Exception as pil_err:
                    logger.debug(f"PIL proceed scan: {pil_err}")

            # ── Strategy 3: Coordinate fallback ────────────────────────────────
            # Only use if we can first confirm "plan" text is visible in the UIA tree
            # (to avoid blindly clicking a random area when there's no plan dialog)
            if w_width > 100 and w_height > 100:
                plan_confirmed = False
                try:
                    import uiautomation as auto
                    root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetRootControl()
                    queue = [(root, 0)]
                    while queue and not plan_confirmed:
                        node, depth = queue.pop(0)
                        if depth > 8:
                            continue
                        try:
                            name = (getattr(node, "Name", None) or "").lower()
                            value = (getattr(node, "LegacyIAccessiblePattern", None) and "") or ""
                            if any(kw in name for kw in ("plan", "proceed", "here's a plan", "build your app")):
                                plan_confirmed = True
                        except Exception:
                            pass
                        try:
                            for child in node.GetChildren():
                                queue.append((child, depth + 1))
                        except Exception:
                            pass
                except Exception:
                    pass

                if plan_confirmed:
                    # Clamp y to exclude browser chrome (top ~80px = address bar/nav)
                    # The content area starts after the chrome
                    chrome_offset = 80  # pixels for browser UI (tab bar + address bar)
                    content_top = w_top + chrome_offset
                    content_height = w_height - chrome_offset
                    if content_height < 100:
                        logger.debug("Coordinate fallback: window too small, skipping")
                    else:
                        cx = w_left + int(w_width * 0.12)
                        cy = content_top + int(content_height * 0.87)
                        logger.info(f"Coordinate fallback (plan confirmed): clicking ({cx},{cy})")
                        pyautogui.click(cx, cy)
                        time.sleep(0.5)
                        return True

                else:
                    logger.debug("Coordinate fallback skipped — no plan dialog text found in UIA tree")


        except Exception as e:
            logger.debug(f"_click_proceed_uia error: {e}")
        return False

    def _wait_for_google_ai_studio_completion(self, hwnd=None) -> str:
        """Wait on the AI Studio DOM; never infer completion from OCR or coordinates."""
        if not get_playwright_manager:
            message = "Google AI Studio completion tracking requires the Playwright DOM engine."
            self._emit_status("error", message)
            return f"error: {message}"
        try:
            pw = get_playwright_manager(self.browser_session_id)
            if not pw.is_connected():
                self._emit_status("waiting", "Reconnecting to the existing AI Studio tab before deciding this step.")
                # A transient CDP disconnect must not turn a completed response
                # into a failed step. Reattach only to an already-open tab; never
                # launch a browser or resend the prompt from this recovery path.
                try:
                    reconnected = pw.connect_cdp(create_if_missing=False, url=self.configured_browser_url or None)
                except Exception as reconnect_error:
                    reconnected = False
                    logger.debug("AI Studio CDP reattach failed: %s", reconnect_error)
                if not reconnected or not pw.is_connected():
                    message = "The Playwright connection to Google AI Studio was lost while waiting; the prompt was not resent."
                    self._emit_status("error", message)
                    return f"error: {message}"
            return pw.wait_for_completion(
                timeout_s=max(getattr(self, "_completion_timeout", 2700), 2700),
                status_callback=self._emit_status,
                cancel_event=self._cancel_wait,
                auto_rotate=getattr(self, "auto_rotate_model", True),
            )
        except Exception as exc:
            message = f"Google AI Studio DOM completion tracking failed: {exc}"
            self._emit_status("error", message)
            logger.exception(message)
            return f"error: {message}"

    def _is_editor_cpu_busy(self) -> bool:
        """Check if the editor process is using significant CPU.
        Returns True if CPU usage is above threshold (suggests still working)."""
        editor_config = self.EDITORS[self._editor]
        process_names = editor_config.get("process_names", [])

        if not process_names:
            return False

        try:
            # 1. Try wmic (Old School)
            for pname in process_names:
                try:
                    output = subprocess.check_output(
                        f'wmic process where "name=\'{pname}\'" get PercentProcessorTime',
                        shell=True, text=True, stderr=subprocess.DEVNULL,
                        timeout=3,
                    )
                    for line in output.strip().split("\n"):
                        line = line.strip()
                        if line and line.isdigit():
                            cpu = int(line)
                            if cpu > 15:
                                return True
                except Exception:
                    continue

            # 2. Try PowerShell fallback (Better for Windows 10/11)
            pnames_str = ",".join([f"'{p.replace('.exe','')}'" for p in process_names])
            ps_cmd = (
                f"Get-Process -Name {pnames_str} -ErrorAction SilentlyContinue | "
                "Where-Object { $_.CPU -gt 0 } | Select-Object -ExpandProperty Name"
            )
            output = subprocess.check_output(
                ["powershell", "-Command", ps_cmd],
                shell=True, text=True, stderr=subprocess.DEVNULL,
                timeout=5
            )
            if output.strip():
                return True

        except Exception:
            pass
        return False

    def _trigger_ocr_click(self) -> bool:
        """Looks for action buttons using UI Automation first, then falls back to PyAutoGUI pixel search"""
        if not getattr(self, "use_ocr_click", True):
            return False

        # 1. Try UI Automation first (Requires --force-renderer-accessibility)
        try:
            import uiautomation as auto
            import time
            hwnd = self._find_editor_window()
            if hwnd:
                window = auto.WindowControl(searchDepth=1, handle=hwnd)
                if window.Exists(0, 0):
                    # Safely attempt to focus and scroll down the view to reveal the latest buttons
                    try:
                        window.SetFocus()
                        time.sleep(0.1)
                        window.SendKeys('{PageDown}', waitTime=0.05)
                        window.SendKeys('{PageDown}', waitTime=0.05)
                    except Exception:
                        pass

                    action_names = ["Run Alt+↵", "Allow Once", "Allow This Conversation", "Accept all", "Run", "Allow"]
                    
                    # Deep search for the specific button names (Electron wraps elements deeply)
                    for name in action_names:
                        btn = window.ButtonControl(searchDepth=12, Name=name)
                        if btn.Exists(0, 0):
                            try:
                                # Ask the UI framework to natively scroll it into view if supported
                                btn.GetScrollItemPattern().ScrollIntoView()
                            except Exception:
                                pass
                                
                            btn.Click(waitTime=0.1)
                            logger.info(f"UIA Auto-Clicked button: '{btn.Name}'")
                            return True
        except ImportError:
            pass  # Fail silently if uiautomation isn't installed
        except Exception as e:
            logger.debug(f"UIA click failed: {e}")

        # 2. Fallback to pixel color logic
        try:
            import pyautogui
            
            # Using pyautogui.screenshot() matches its own coordinate system (handles DPI scaling inherently)
            screen = pyautogui.screenshot()
            pixels = screen.load()
            width, height = screen.size
            
            # Focus on the right half of the screen
            start_x = width // 2
            
            buttons = []
            clicked = False
            
            # Sub-sample image vertically for speed
            y = 0
            while y < height:
                x = start_x
                while x < width:
                    r, g, b = pixels[x, y]
                    # Check for VS Code/Antigravity Blue background
                    # Must be decently bright, and blue must be the dominant channel over red/green.
                    if b > 120 and r < b * 0.7 and g < b * 0.9:
                        # Test if this is a solid block of blue with possible WHITE text
                        blue_count = 0
                        white_count = 0
                        total_checks = 0
                        for dy in range(0, 20, 5):
                            for dx in range(0, 60, 5):
                                sx = min(width - 1, x + dx)
                                sy = min(height - 1, y + dy)
                                sr, sg, sb = pixels[sx, sy]
                                
                                # Is it blue background?
                                if sb > 110 and sr < sb * 0.8 and sg < sb * 0.95:
                                    blue_count += 1
                                # Is it white text?
                                elif sr > 180 and sg > 180 and sb > 180:
                                    white_count += 1
                                total_checks += 1
                                
                        # Valid button: Mostly Blue + White, with at least 30% being the blue background
                        # This prevents rejecting buttons just because the white text is very large
                        if (blue_count + white_count) >= (total_checks * 0.8) and blue_count >= (total_checks * 0.3):
                            center_x = min(width - 1, x + 30)
                            center_y = min(height - 1, y + 10)
                            buttons.append((center_x, center_y))
                            
                            # Skip ahead horizontally to avoid detecting the exact same button multiple times
                            x += 160
                            continue
                    x += 10
                y += 10
            
            if buttons:
                # We prioritize the right-most and bottom-most button
                buttons.sort(key=lambda p: (p[0], p[1]), reverse=True)
                
                # DPI NORMALIZATION: Pillow screenshots are physical, pyautogui.click is logical.
                # If pyautogui.size() is 1920x1080 and screenshot is 3840x2160, scale is 2.0.
                try:
                    logical_w, logical_h = pyautogui.size()
                    scale_factor = width / logical_w
                except Exception:
                    scale_factor = 1.0
                
                pos_phys = buttons[0]
                pos_log = (pos_phys[0] / scale_factor, pos_phys[1] / scale_factor)
                
                try:
                    pyautogui.click(pos_log[0], pos_log[1])
                    clicked = True
                    logger.info(f"PIL Auto-Clicked blue button at Logical:{pos_log} (Physical:{pos_phys}, Scale:{scale_factor})")
                except Exception:
                    pass
                        
            return clicked
        except Exception as e:
            logger.debug(f"PIL click loop error: {e}")
            return False

    def _check_and_allow(self):
        """Check for common AI editor 'Allow', 'Run', or 'Confirm' buttons and interact with them"""
        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        # High frequency pulse
        if not hasattr(self, "_last_allow_time"):
            self._last_allow_time = 0
            
        now = time.time()
        if now - self._last_allow_time < 2.0:  # check every 2 seconds
            return
            
        self._last_allow_time = now
        
        # DOM Editors (Web Browsers) don't have modal 'Allow Workspace' prompts
        # Blasting blind keyboard shortcuts into a web browser cancels active text.
        if self._editor in ("google_ai_studio", "antigravity"):
            return False
        
        # Track title stability for CodeX smart prompt detection
        if self._editor == "codex":
            # State is now initialized in __init__
            pass
        
        # Look for the window
        hwnd = self._find_editor_window()
        if not hwnd:
            return

        # FORCE FOCUS: More robust than simple SetForegroundWindow
        try:
            foreground_hwnd = user32.GetForegroundWindow()
            if foreground_hwnd != hwnd:
                # Get thread IDs
                fore_thread = user32.GetWindowThreadProcessId(foreground_hwnd, None)
                this_thread = kernel32.GetCurrentThreadId()
                
                # Attach input to bypass focus restrictions
                user32.AttachThreadInput(this_thread, fore_thread, True)
                user32.ShowWindow(hwnd, 5)  # SW_SHOW
                user32.SetForegroundWindow(hwnd)
                user32.BringWindowToTop(hwnd)
                user32.AttachThreadInput(this_thread, fore_thread, False)
                time.sleep(0.1)
        except Exception:
            # Fallback to simple focus
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.1)

        # Pulsing logic for Blue Buttons
        # Update for CodeX: send '1' (for "Yes" option) and then 'Enter'
        # SMART DETECTION: Only pulse if title has been stable for 5+ seconds and AI isn't 'thinking'
        if self._editor == "codex":
            hwnd = self._find_editor_window()
            if not hwnd: return
            
            editor_config = self.EDITORS[self._editor]
            title = self._get_window_title(hwnd)
            is_thinking = False
            for kw in editor_config.get("thinking_keywords", []):
                if kw.lower() in title.lower():
                    is_thinking = True
                    break
            
            if not is_thinking:
                if title == self._codex_last_title and title != "":
                    if self._codex_stable_start == 0:
                        self._codex_stable_start = time.time()
                    
                    elapsed_stable = time.time() - self._codex_stable_start
                    # If stable for 5s and we haven't pulsed in the last 10s
                    if elapsed_stable > 5.0 and (time.time() - self._codex_last_pulse > 10.0):
                        logger.info(f"CodeX prompt heuristic triggered (title stable for {int(elapsed_stable)}s)")
                        self._press_key("1")
                        time.sleep(0.1)
                        self._press_key("enter")
                        self._codex_last_pulse = time.time()
                else:
                    self._codex_last_title = title
                    self._codex_stable_start = 0
            else:
                self._codex_stable_start = 0
            
            return

        # 1. OPTICAL DETECTION: Scan for blue buttons and click
        if getattr(self, "use_ocr_click", True):
            clicked = self._trigger_ocr_click()
            if clicked:
                self._last_allow_time = time.time()
                return True  # Signal to caller that we clicked something

            # 2. KEYBOARD FALLBACK: OCR found nothing visible, pulse hotkeys
            # PRIMARY: Antigravity's "Run Alt+↵" button
            self._press_hotkey("alt+enter")
            time.sleep(0.04)

            # SECONDARY: "Always allow" (Alt+A) / "Allow" (Alt+L)
            self._press_hotkey("alt+a")
            time.sleep(0.04)
            self._press_hotkey("alt+l")
            time.sleep(0.04)

            # TERTIARY: Run, Confirm, Yes
            self._press_hotkey("alt+r")
            time.sleep(0.04)
            self._press_hotkey("alt+c")
            time.sleep(0.04)
            self._press_hotkey("alt+y")
            time.sleep(0.04)

            # FALLBACKS: Plain Enter and Ctrl+Enter
            self._press_hotkey("enter")
            time.sleep(0.04)
            self._press_hotkey("ctrl+enter")

            logger.debug("Pulsed accept/allow hotkeys.")

        return False

    # ═══════════════════════════════════════════════════
    # KEYBOARD SIMULATION HELPERS
    # ═══════════════════════════════════════════════════
    def _press_hotkey(self, hotkey: str):
        """Press a hotkey combination like 'ctrl+l' or 'ctrl+shift+i'"""
        import ctypes

        VK_MAP = {
            "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
            "enter": 0x0D, "tab": 0x09, "escape": 0x1B,
            "space": 0x20, "backspace": 0x08,
        }
        # Add letters a-z
        for c in "abcdefghijklmnopqrstuvwxyz":
            VK_MAP[c] = ord(c.upper())
        # Add digits 0-9
        for d in "0123456789":
            VK_MAP[d] = ord(d)
        # Add v specifically for Ctrl+V
        VK_MAP["v"] = 0x56

        KEYEVENTF_KEYUP = 0x0002
        user32 = ctypes.windll.user32

        keys = [k.strip().lower() for k in hotkey.split("+")]
        vk_codes = [VK_MAP.get(k, 0) for k in keys]

        # Press down all keys
        for vk in vk_codes:
            if vk:
                user32.keybd_event(vk, 0, 0, 0)
                time.sleep(0.02) # Small delay for reliability

        time.sleep(0.05) # Hold keys down briefly

        # Release all keys in reverse
        for vk in reversed(vk_codes):
            if vk:
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
                time.sleep(0.02)

    def _press_key(self, key: str):
        """Press a single key"""
        self._press_hotkey(key)

    def _clipboard_set(self, text: str):
        """Set clipboard content and report failure to automatic-send callers."""
        try:
            process = subprocess.Popen(
                ["clip"], stdin=subprocess.PIPE, shell=True,
            )
            process.communicate(input=text.encode("utf-16le"))
            if process.returncode == 0:
                return True
        except Exception:
            pass
        # Fallback: tkinter
        try:
            import tkinter as tk
            r = tk.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
            r.destroy()
            return True
        except Exception:
            return False


if __name__ == "__main__":
    bridge = EditorBridge()
    print(f"✅ EditorBridge loaded")
    print(f"   Supported editors: {bridge.supported_editors}")
    print(f"   Modes: clipboard | file_drop | terminal | auto_interact")
    for key, config in EditorBridge.EDITORS.items():
        hotkey = config.get('chat_hotkey', 'N/A')
        print(f"   {config['icon']} {config['display']} ({key}) -- chat: {hotkey}")
