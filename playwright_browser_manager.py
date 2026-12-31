#!/usr/bin/env python3
"""
Playwright Browser Manager — High-precision, DOM-level browser automation engine
for Google AI Studio and web-based AI workspaces.

Connects through Chromium DevTools Protocol (CDP) for direct DOM control when a debug endpoint is available.
EditorBridge can retain UI Automation as a compatibility fallback for ordinary browser windows.
"""

import os
import sys
import time
import json
import http.client
import logging
import socket
import threading
import subprocess
import contextvars
import re
from collections import Counter
from pathlib import Path
from typing import Optional, List, Dict, Any, Callable
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("PlaywrightBrowserManager")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] [Playwright] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


_AI_STUDIO_QUOTA_PATTERN = re.compile(
    r"(?:\bquota\b|\bresource[_\s-]*exhausted\b|\b(?:rate|request)\s+limit\b|"
    r"\btoo many requests\b|\b429\b|\btry again later\b|"
    r"\b(?:daily\s+(?:usage\s+)?limit|usage\s+limit)\b|\blimit\s+for\s+(?:the\s+)?day\b|"
    r"\breached\s+(?:your|the)\s+(?:daily\s+)?limit\b|"
    r"\breached\s+your\s+limit\s+for\s+the\s+day\b|"
    r"\bupgrade\s+to\s+continue\s+(?:your\s+)?flow\b|"
    r"\blimit\s+(?:has\s+been\s+)?exceeded\b|\bquota\s+exhausted\b)",
    re.I,
)


def is_google_ai_studio_quota_error(message: str) -> bool:
    """Recognize Studio quota and daily-usage-limit banners across UI variants."""
    return bool(_AI_STUDIO_QUOTA_PATTERN.search(message or ""))


DEFAULT_AI_STUDIO_URL = "https://aistudio.google.com/"


def normalize_ai_studio_url(url: str) -> str:
    """Validate a pasted Studio URL and preserve its account, path and launch flags."""
    candidate = (url or "").strip()
    try:
        parsed = urlsplit(candidate)
        if (
            parsed.scheme == "https"
            and parsed.netloc.lower() in ("aistudio.google.com", "aistudio.google.com:443")
            and not re.search(r"[\s\\\x00-\x1f\x7f]", candidate)
        ):
            return urlunsplit(("https", "aistudio.google.com", parsed.path or "/", parsed.query, parsed.fragment))
    except ValueError:
        pass
    raise ValueError("Enter a full Google AI Studio URL starting with https://aistudio.google.com/.")


def _is_studio_url(url: str) -> bool:
    try:
        normalize_ai_studio_url(url)
        return True
    except ValueError:
        return False


def _is_studio_login_url(url: str) -> bool:
    try:
        parsed = urlsplit(url or "")
        return parsed.scheme == "https" and (
            parsed.netloc.lower() == "accounts.google.com"
            or (
                _is_studio_url(url)
                and any(part in ("signin", "sign-in", "login") for part in parsed.path.lower().split("/"))
            )
        )
    except ValueError:
        return False


class PlaywrightWorker(threading.Thread):
    """
    Dedicated worker thread running the Playwright sync loop.
    Guarantees thread-safe access from Tkinter GUI or background workflow threads.
    """
    def __init__(self):
        super().__init__(name="PlaywrightWorkerThread", daemon=True)
        import queue
        self._q = queue.Queue()
        self._ready_event = threading.Event()
        self._fatal_error = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.active_page = None
        self.pages = {}
        self.active_session_id = "default"
        self.submission_state = {}
        self.usage_state = {}
        # Media workflows share one managed browser process, but each session
        # must own a different tab.  Keeping the ownership table on the
        # worker lets connect_managed_url exclude a page already assigned to
        # another workflow, even when both workflows use the same service URL.
        self.media_page_conflicts = {}
        # Page mappings survive failures and app restarts while the managed
        # browser stays open.  A mapping without a recent browser operation is
        # a stale reservation, not proof that another workflow still owns it.
        self.media_session_heartbeats = {}
        self._connected = False
        self.browser_port = None

    def run(self):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                self.playwright = p
                self._ready_event.set()
                logger.info("Playwright worker loop started.")

                while True:
                    task = self._q.get()
                    if task is None:
                        break
                    fn, fut = task
                    # Calls that timed out while waiting in the queue must not
                    # run later as stale DOM reads and block current workflow work.
                    with fut["lock"]:
                        if fut["cancelled"]:
                            fut["event"].set()
                            self._q.task_done()
                            continue
                        fut["started"] = True
                    try:
                        res = fn(self)
                        fut["result"] = res
                    except Exception as e:
                        fut["error"] = e
                    finally:
                        fut["event"].set()
                        self._q.task_done()

                # Cleanup on exit
                if self.context:
                    try:
                        self.context.close()
                    except Exception:
                        pass
                if self.browser:
                    try:
                        self.browser.close()
                    except Exception:
                        pass
        except Exception as e:
            self._fatal_error = e
            logger.error(f"Fatal Playwright worker error: {e}")
            self._ready_event.set()

    def execute(
        self,
        fn: Callable[['PlaywrightWorker'], Any],
        timeout: float = 60.0,
        progress: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Execute a function inside the Playwright worker thread and return the result."""
        if not self._ready_event.wait(timeout=10.0):
            raise RuntimeError("Playwright worker did not finish starting")
        if self._fatal_error or not self.is_alive():
            if isinstance(self._fatal_error, ModuleNotFoundError) and self._fatal_error.name == "playwright":
                raise RuntimeError(
                    "Playwright is missing from the Python environment running this app. "
                    f'From the app folder in Command Prompt, run: "{sys.executable}" -m pip install -r requirements.txt'
                )
            detail = f": {self._fatal_error}" if self._fatal_error else ""
            raise RuntimeError(f"Playwright worker is unavailable{detail}")

        fut = {
            "event": threading.Event(), "result": None, "error": None,
            "lock": threading.Lock(), "started": False, "cancelled": False,
        }
        self._q.put((fn, fut))
        if not fut["event"].wait(timeout=timeout):
            with fut["lock"]:
                started = fut["started"]
                if not started:
                    fut["cancelled"] = True
            if started:
                reason = "browser operation did not return"
            else:
                reason = "worker queue stayed busy; the pending check was discarded"
            stage = (progress or {}).get("stage", "").strip()
            stage_detail = f" while {stage}" if stage else ""
            raise TimeoutError(f"Playwright {reason}{stage_detail} after {timeout}s")
        if fut["error"] is not None:
            raise fut["error"]
        return fut["result"]


class PlaywrightBrowserManager:
    """
    Singleton manager providing high-level DOM automation for Google AI Studio.
    """
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self, cdp_port: int = 9222):
        if self._initialized:
            return
        self._initialized = True
        self.cdp_port = cdp_port
        self._worker: Optional[PlaywrightWorker] = None
        self._session_context = contextvars.ContextVar("playwright_browser_session", default="default")
        self._workers: Dict[str, PlaywrightWorker] = {}
        self._workers_lock = threading.RLock()
        self._session_state_lock = threading.RLock()
        self._session_heartbeats: Dict[str, float] = {}
        self._session_targets: Dict[str, str] = {}
        self._session_active_calls: Dict[str, int] = {}
        self._browser_launch_lock = threading.Lock()
        self._page_assignment_lock = threading.Lock()
        self._model_rotation_errors: Dict[str, str] = {}
        self._connection_errors: Dict[str, str] = {}
        self._target_redirects: Dict[str, tuple[str, str]] = {}
        self._start_worker()

    def _session_id(self) -> str:
        return self._session_context.get() or "default"

    def _execute(
        self,
        fn: Callable[[PlaywrightWorker], Any],
        timeout: float = 60.0,
        progress: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Run a browser operation against the page assigned to the calling workflow."""
        session_id = self._session_id()

        def _in_session(worker: PlaywrightWorker):
            worker.media_session_heartbeats[session_id] = time.monotonic()
            previous_page = worker.active_page
            previous_session = worker.active_session_id
            worker.active_session_id = session_id
            worker.active_page = worker.pages.get(session_id)
            with self._session_state_lock:
                now = time.monotonic()
                self._session_active_calls[session_id] = self._session_active_calls.get(session_id, 0) + 1
                self._session_heartbeats[session_id] = now
                if worker.active_page is not None:
                    self._session_targets[session_id] = worker.active_page.url
            try:
                if worker.active_page is not None:
                    # Prevent a single locator with no explicit timeout from
                    # holding the shared browser worker for Playwright's 30s default.
                    try:
                        worker.active_page.set_default_timeout(5000)
                        worker.active_page.set_default_navigation_timeout(15000)
                    except Exception:
                        pass
                result = fn(worker)
                if worker.active_page is not None:
                    worker.pages[session_id] = worker.active_page
                return result
            finally:
                finished_at = time.monotonic()
                worker.media_session_heartbeats[session_id] = finished_at
                with self._session_state_lock:
                    self._session_heartbeats[session_id] = finished_at
                    if worker.active_page is not None:
                        self._session_targets[session_id] = worker.active_page.url
                    active_calls = self._session_active_calls.get(session_id, 0) - 1
                    if active_calls > 0:
                        self._session_active_calls[session_id] = active_calls
                    else:
                        self._session_active_calls.pop(session_id, None)
                worker.active_page = previous_page
                worker.active_session_id = previous_session

        worker = self._get_worker(session_id, create=True)
        return worker.execute(_in_session, timeout=timeout, progress=progress)

    def _start_worker(self, session_id: str = "default"):
        """Create one Playwright thread per workflow session.

        A workflow may keep a browser operation in a waiter for several
        minutes (YouTube ingest/upload and generation polling). With a single
        global worker, every other workflow queues behind it and times out
        despite owning a separate tab. Dedicated threads preserve Playwright's
        thread affinity while letting separate workflow tabs make progress.
        """
        with self._workers_lock:
            worker = self._workers.get(session_id)
            if worker is not None and worker.is_alive():
                return worker
            if session_id == "default" and self._worker is not None and self._worker.is_alive():
                worker = self._worker
            else:
                worker = PlaywrightWorker()
                worker.name = f"PlaywrightWorker:{session_id}"
                worker.start()
                worker._ready_event.wait(timeout=5.0)
            self._workers[session_id] = worker
            if session_id == "default":
                self._worker = worker
            return worker

    def _get_worker(self, session_id: Optional[str] = None, *, create: bool = True):
        session_id = session_id or self._session_id()
        with self._workers_lock:
            worker = self._workers.get(session_id)
            # Preserve compatibility with tests and older integrations that
            # assign the legacy default worker directly.
            if worker is None and session_id == "default":
                worker = getattr(self, "_worker", None)
                if worker is not None:
                    self._workers[session_id] = worker
            if worker is not None and worker.is_alive():
                return worker
        if not create:
            return None
        return self._start_worker(session_id)

    # ═══════════════════════════════════════════════════
    # CONNECTION & LAUNCH MANAGEMENT
    # ═══════════════════════════════════════════════════

    def is_connected(self) -> bool:
        """Check if currently connected to a browser page with active DOM."""
        worker = self._get_worker(create=False)
        if worker is None or not worker.is_alive():
            return False
        session_id = self._session_id()
        # Keep this workflow's last known page mapping so a busy queue is not
        # mistaken for a disconnected browser. The next DOM operation will
        # verify it on the workflow's own Playwright thread.
        known_page = bool(worker.pages.get(session_id))
        try:
            def _check(w: PlaywrightWorker) -> bool:
                if not w.active_page:
                    return False
                try:
                    if w.browser is not None and w.browser.is_connected() and not w.active_page.is_closed():
                        return True
                except Exception:
                    pass
                w.active_page = None
                w.pages.pop(w.active_session_id, None)
                w._connected = bool(w.pages)
                return False
            return bool(self._execute(_check, timeout=3.0))
        except TimeoutError:
            if known_page:
                logger.debug("Playwright connection probe queued behind browser work; preserving the attached session.")
                return True
            return False
        except Exception:
            return False

    def get_connection_error(self) -> str:
        """Return the last explicit connection error for the calling workflow."""
        return self._connection_errors.get(self._session_id(), "")

    def media_page_conflict(self) -> bool:
        """Return whether this session's last media connection shared a URL.

        Browser tabs are isolated by session, but two tabs pointed at the same
        Gemini ``/app/<chat>`` still share the server-side conversation.  The
        media workflow uses this signal to stop before prompts can be mixed.
        """
        worker = self._get_worker(create=False)
        if worker is None:
            return False
        return bool(getattr(worker, "media_page_conflicts", {}).get(self._session_id(), False))

    @staticmethod
    def _exception_detail(error: Exception) -> str:
        # Playwright appends a multiline call log. The first line names the failure.
        return (str(error).strip().splitlines() or [type(error).__name__])[0]

    @staticmethod
    def _studio_url_key(url: str) -> str:
        try:
            parsed = urlsplit(normalize_ai_studio_url(url))
        except ValueError:
            return ""
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), parsed.query, parsed.fragment))

    @classmethod
    def _same_browser_page_route(cls, left: str, right: str) -> bool:
        """Compare URLs that identify the same live browser page/session."""
        try:
            a, b = urlsplit(left or ""), urlsplit(right or "")
            if (a.scheme.lower(), a.netloc.lower()) != (b.scheme.lower(), b.netloc.lower()):
                return False
            host = a.netloc.lower()
            if host == "aistudio.google.com":
                return cls._same_ai_studio_app(left, right)
            if host == "gemini.google.com":
                def gemini_path(path):
                    path = re.sub(r"^/u/\d+(?=/|$)", "", path or "/")
                    return path.rstrip("/") or "/"
                return gemini_path(a.path) == gemini_path(b.path)
            return (a.path.rstrip("/") or "/", a.query) == (b.path.rstrip("/") or "/", b.query)
        except ValueError:
            return False

    def _other_recent_session_targets(self, session_id: str):
        """Return active/recent page assignments owned by other workflow sessions."""
        active_after = time.monotonic() - 180.0
        with self._session_state_lock:
            return [
                (owner, owner_url)
                for owner, owner_url in self._session_targets.items()
                if owner != session_id
                and owner_url
                and (
                    self._session_active_calls.get(owner, 0) > 0
                    or self._session_heartbeats.get(owner, 0.0) >= active_after
                )
            ]

    def matches_target(self, target_url: str, current_url: str) -> bool:
        """Check the saved URL, including any redirect observed on an explicit open."""
        return self._matches_target(self._session_id(), target_url, current_url)

    def _matches_target(self, session_id: str, target_url: str, current_url: str) -> bool:
        target_key = self._studio_url_key(target_url)
        current_key = self._studio_url_key(current_url)
        if not target_key:
            return False
        if target_key == current_key or (target_key == self._studio_url_key(DEFAULT_AI_STUDIO_URL) and current_key):
            return True
        requested, landed = self._target_redirects.get(session_id, ("", ""))
        if target_key != requested:
            return False
        if _is_studio_login_url(landed):
            return _is_studio_login_url(current_url) or self._same_ai_studio_app(current_url, target_url)
        landed_key = self._studio_url_key(landed)
        # Studio can toggle preview/chat query flags after loading. An edited saved
        # URL still needs a fresh open because it won't match the requested key.
        return bool(current_key and landed_key and urlsplit(current_key).path == urlsplit(landed_key).path)

    @staticmethod
    def _managed_profiles():
        for executable, path, suffix in (
            ("Chrome", Path("Google/Chrome/Application/chrome.exe"), "chrome"),
            ("Edge", Path("Microsoft/Edge/Application/msedge.exe"), "edge"),
        ):
            yield executable, path, Path.home() / f".ai_studio_{suffix}_profile"

    @staticmethod
    def _chrome_user_data_dir() -> Path:
        """Return the normal Chrome profile root for legacy CDP detection."""
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local_app_data / "Google" / "Chrome" / "User Data"

    @staticmethod
    def _edge_user_data_dir() -> Path:
        """Return the normal Edge profile root for chrome://inspect detection."""
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local_app_data / "Microsoft" / "Edge" / "User Data"

    @staticmethod
    def _managed_chrome_profile() -> Path:
        """Return the persistent Chrome profile used by this runner."""
        return Path.home() / ".ai_studio_chrome_profile"

    @staticmethod
    def _chrome_executable() -> Optional[Path]:
        """Find the user's installed Google Chrome without launching a managed profile."""
        relative_exe = Path("Google/Chrome/Application/chrome.exe")
        locations = [
            Path(os.environ[name])
            for name in ("LocalAppData", "ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
            if os.environ.get(name)
        ]
        return next((root / relative_exe for root in locations if (root / relative_exe).is_file()), None)

    @staticmethod
    def _close_managed_edge_profile(profile_dir: Path) -> None:
        """Gracefully close only the Edge process using the automation profile."""
        if os.name != "nt":
            return
        script = r"""
$profilePath = [System.IO.Path]::GetFullPath($env:AUTO_PROMPT_EDGE_PROFILE).TrimEnd('\')
$roots = Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" | Where-Object {
    $_.CommandLine -and
    $_.CommandLine.IndexOf($profilePath, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and
    $_.CommandLine -notmatch '--type='
}
foreach ($root in $roots) {
    $process = Get-Process -Id $root.ProcessId -ErrorAction SilentlyContinue
    if ($process) {
        [void]$process.CloseMainWindow()
        if (-not $process.WaitForExit(10000)) { "OPEN:$($root.ProcessId)" }
    }
}
"""
        env = os.environ.copy()
        env["AUTO_PROMPT_EDGE_PROFILE"] = str(profile_dir)
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=15, env=env, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not close the managed Edge window cleanly: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "PowerShell could not inspect Edge processes.").strip()
            raise RuntimeError(f"Could not switch the managed Edge profile safely: {detail}")
        if "OPEN:" in result.stdout:
            raise RuntimeError(
                "The managed Edge sign-in window is still open. Close it, then click Connect / Open Studio again."
            )

    @staticmethod
    def _edge_executable() -> Optional[Path]:
        relative_exe = Path("Microsoft/Edge/Application/msedge.exe")
        locations = [
            Path(os.environ[name])
            for name in ("LocalAppData", "ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
            if os.environ.get(name)
        ]
        return next((root / relative_exe for root in locations if (root / relative_exe).is_file()), None)

    def open_studio_sign_in_browser(self, url: str) -> bool:
        """Bring the runner's persistent Chrome profile forward for Google sign-in."""
        normalize_ai_studio_url(url)
        if self.is_connected():
            def _show_sign_in(w: PlaywrightWorker) -> bool:
                if not w.active_page:
                    return False
                w.active_page.bring_to_front()
                return True
            return bool(self._execute(_show_sign_in, timeout=5.0))
        return self.launch_ai_studio_browser(url)

    @staticmethod
    def _choose_debug_port() -> int:
        """Choose a free loopback port without Chrome's automation-signaling port 0."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    def _start_managed_chrome_browser(self, w: PlaywrightWorker, errors: list):
        """Start regular Chrome with a durable runner profile and standard local CDP."""
        exe = self._chrome_executable()
        if exe is None:
            raise RuntimeError("Google Chrome was not found in its standard installation locations.")

        profile_dir = self._managed_chrome_profile()
        profile_dir.mkdir(parents=True, exist_ok=True)

        # Chrome 136+ ignores remote-debugging flags for the default user-data
        # directory. Keep this persistent runner profile separate from the
        # user's ordinary Chrome profile while preserving its Google sign-in.
        # Reuse a Chrome process from this same persistent profile if it is still
        # running. Chrome only writes DevToolsActivePort when --remote-debugging-port=0,
        # so the runner stores its selected fixed port in a small profile marker.
        known_ports = []
        marked_port = self._runner_debug_port(profile_dir)
        if marked_port:
            known_ports.append((marked_port, ""))
        active_endpoint = self._managed_debug_port(profile_dir)
        if active_endpoint and active_endpoint not in known_ports:
            known_ports.append(active_endpoint)
        for port, expected_path in known_ports:
            try:
                endpoint = self._get_devtools_socket(port, expected_path)
                return self._attach_browser(w, port, endpoint)
            except Exception as exc:
                errors.append(f"Existing runner Chrome: {self._exception_detail(exc)}")

        port = self._choose_debug_port()
        try:
            (profile_dir / "AutoPromptDevToolsPort").write_text(str(port), encoding="ascii")
        except OSError as exc:
            raise RuntimeError(f"Could not save the persistent Chrome connection port: {exc}") from exc
        argv = [
            str(exe),
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ]
        logger.info("Starting persistent Google Chrome profile for Studio at %s.", profile_dir)
        try:
            process = subprocess.Popen(argv)
        except OSError as exc:
            raise RuntimeError(f"Could not start Google Chrome: {exc}") from exc

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                endpoint = self._get_devtools_socket(port)
                browser = self._attach_browser(w, port, endpoint)
                logger.info(
                    "Connected to persistent Chrome on port %s; Google sign-in will be saved in this profile.",
                    port,
                )
                return browser
            except Exception as exc:
                errors.append(f"Persistent Chrome on port {port}: {self._exception_detail(exc)}")

            exit_code = process.poll()
            if exit_code not in (None, 0):
                raise RuntimeError(
                    f"Google Chrome exited with code {exit_code} before enabling local DevTools. "
                    "Close any existing runner Chrome window and click Connect / Open Studio again."
                )
            time.sleep(0.2)

        raise RuntimeError(
            "Google Chrome did not expose its local DevTools endpoint within 30 seconds. "
            "Close any existing runner Chrome window and click Connect / Open Studio again."
        )

    @staticmethod
    def _get_devtools_socket(port: int, expected_path: str = "") -> str:
        """Discover a browser-level CDP websocket over loopback, without proxy or redirects."""
        if not 1 <= port <= 65535:
            raise ValueError("DevTools port must be between 1 and 65535.")
        # Chrome 144+ remote debugging enabled from chrome://inspect writes a
        # DevToolsActivePort file but deliberately returns 404 for /json/version.
        # That listener accepts the browser websocket at /devtools/browser
        # (without the UUID from the marker).  Older command-line CDP servers
        # expose /json/version and require the UUID path, so distinguish the
        # two modes before choosing the endpoint.
        if expected_path:
            if not re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]+", expected_path):
                raise RuntimeError(f"Port {port} did not return a matching local Chrome DevTools endpoint.")
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            try:
                connection.request("GET", "/json/version")
                response = connection.getresponse()
                if response.status == 404:
                    return f"ws://127.0.0.1:{port}/devtools/browser"
            except (OSError, ConnectionError):
                # Let the normal websocket attach report the actionable error.
                pass
            finally:
                connection.close()
            return f"ws://127.0.0.1:{port}{expected_path}"
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            connection.request("GET", "/json/version")
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Port {port} returned HTTP {response.status} for Chrome DevTools.")
            info = json.loads(response.read(16384))
        finally:
            connection.close()
        endpoint = urlsplit(info.get("webSocketDebuggerUrl", ""))
        if (
            endpoint.scheme != "ws"
            or endpoint.netloc not in (f"127.0.0.1:{port}", f"localhost:{port}")
            or not re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]+", endpoint.path)
            or (expected_path and endpoint.path != expected_path)
        ):
            raise RuntimeError(f"Port {port} did not return a matching local Chrome DevTools endpoint.")
        return f"ws://127.0.0.1:{port}{endpoint.path}"

    @staticmethod
    def _managed_debug_port(profile_dir: Path):
        try:
            port, path = (profile_dir / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[:2]
            if re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]+", path):
                return int(port), path
        except (OSError, ValueError):
            pass
        return None

    @staticmethod
    def _runner_debug_port(profile_dir: Path) -> Optional[int]:
        """Read the fixed-port marker used for reconnecting to persistent Chrome."""
        try:
            port = int((profile_dir / "AutoPromptDevToolsPort").read_text(encoding="ascii").strip())
            return port if 1 <= port <= 65535 else None
        except (OSError, ValueError):
            return None

    def _attach_browser(self, w: PlaywrightWorker, port: int, endpoint: str):
        logger.info("Attaching Playwright to local browser DevTools on port %s.", port)
        # This receives either the traditional /json/version endpoint or the
        # exact DevToolsActivePort websocket written by Chrome 144+. Chrome's
        # chrome://inspect remote-debugging server holds the
        # websocket handshake while its one-time "Allow remote debugging"
        # consent sheet is visible.  Give the user enough time to approve it;
        # the old 20-second timeout made a valid signed-in browser look dead.
        browser = w.playwright.chromium.connect_over_cdp(endpoint, timeout=120000)
        if not browser.contexts:
            raise RuntimeError("DevTools connected but did not expose a browser context.")
        w.browser = browser
        w.browser_port = port
        return browser

    def _existing_browser(self, w: PlaywrightWorker, port: Optional[int], errors: list,
                          browser_preference: Optional[str] = None):
        if w.browser is not None:
            if w.browser.is_connected():
                if port is None or port == w.browser_port:
                    return w.browser
                raise RuntimeError(f"Workflows are already connected to DevTools on port {w.browser_port}.")
            w.browser = w.context = w.active_page = None
            w.pages.clear()

        candidates = []
        if port is None:
            # First check the normal profile (including Chrome 144+'s
            # DevToolsActivePort file), then reconnect to the runner's durable
            # profile.  The file-based endpoint is needed because the newer
            # chrome://inspect server intentionally returns 404 for /json/version.
            if browser_preference == "Edge":
                profile_dirs = (self._edge_user_data_dir(),)
            elif browser_preference == "Chrome":
                profile_dirs = (self._chrome_user_data_dir(), self._managed_chrome_profile())
            else:
                profile_dirs = (self._chrome_user_data_dir(), self._edge_user_data_dir(), self._managed_chrome_profile())
            managed_profile = self._managed_chrome_profile()
            for profile_dir in profile_dirs:
                if profile_dir == managed_profile:
                    marked_port = self._runner_debug_port(profile_dir)
                    if marked_port:
                        candidate = (marked_port, "")
                        if candidate not in candidates:
                            candidates.append(candidate)
                managed = self._managed_debug_port(profile_dir)
                if managed and managed not in candidates:
                    candidates.append(managed)
            # Fall back to the conventional HTTP discovery port only when no
            # profile marker was found.  Probing it first can trigger a second
            # Chrome consent prompt on newer builds.
            if self.cdp_port and not any(candidate_port == self.cdp_port for candidate_port, _ in candidates):
                candidates.append((self.cdp_port, ""))
        else:
            # Keep explicit CDP port connections available for callers that
            # deliberately choose a specific browser endpoint.
            candidates.append((port, ""))

        for candidate_port, expected_path in candidates:
            try:
                endpoint = self._get_devtools_socket(candidate_port, expected_path)
                return self._attach_browser(w, candidate_port, endpoint)
            except ConnectionRefusedError:
                continue
            except Exception as exc:
                errors.append(f"Local DevTools on port {candidate_port}: {self._exception_detail(exc)}")
        return None

    def connect_cdp_url(self, url: str, create_if_missing: bool = False,
                        browser: Optional[str] = None) -> bool:
        """Attach to an existing CDP browser and open a permitted web app URL.

        Media workflows use this generic variant because YouTube Studio is not
        an AI Studio route. It deliberately does not launch a managed profile.
        The caller must provide a Gemini or YouTube Studio HTTPS URL.
        """
        candidate = (url or "").strip()
        parsed = urlsplit(candidate)
        allowed_hosts = {"gemini.google.com", "studio.youtube.com"}
        if parsed.scheme != "https" or parsed.netloc.lower() not in allowed_hosts:
            raise ValueError("The browser target must be a Gemini or YouTube Studio HTTPS URL.")
        target = urlunsplit(("https", parsed.netloc.lower(), parsed.path or "/", parsed.query, parsed.fragment))
        # Capture the workflow identity before dispatching to Playwright's
        # worker thread. ContextVars do not automatically cross that boundary.
        session_id = self._session_id()

        def _connect_page(w: PlaywrightWorker):
            errors = []
            attached_browser = self._existing_browser(w, None, errors, browser_preference=browser)
            if attached_browser is None:
                return False
            assigned = w.pages.get(session_id)
            contexts = attached_browser.contexts
            used_pages = list(w.pages.values())
            other_targets = self._other_recent_session_targets(session_id)

            def owned_by_other(page):
                return any(self._same_browser_page_route(page.url, owner_url) for _, owner_url in other_targets)

            if parsed.netloc.lower() == "gemini.google.com":
                owner = next(
                    (owner for owner, owner_url in other_targets
                     if self._same_browser_page_route(target, owner_url)),
                    None,
                )
                if owner is not None:
                    raise RuntimeError(
                        "Gemini chat collision: this conversation is already assigned to "
                        f"active workflow session {owner}. Use a unique Gemini chat URL for each workflow."
                    )
            available = [page for context in contexts for page in context.pages
                         if page not in used_pages and not page.is_closed() and not owned_by_other(page)]

            def matches(page):
                if page.is_closed():
                    return False
                current = urlsplit(page.url)
                return (current.scheme, current.netloc.lower(), current.path, current.query) == (
                    parsed.scheme, parsed.netloc.lower(), parsed.path or "/", parsed.query
                )

            page = assigned if assigned is not None and matches(assigned) else None
            page = page or next((item for item in available if matches(item)), None)
            if page is None:
                if not create_if_missing:
                    page = assigned if assigned is not None and not assigned.is_closed() else None
                    if page is None:
                        page = next((item for item in available if item.url == "about:blank"), None)
                if page is None and create_if_missing:
                    page = contexts[0].new_page()
                if page is None:
                    return False
                page.goto(target, wait_until="domcontentloaded", timeout=30000)
            w.active_page = page
            w.pages[session_id] = page
            w.context = page.context
            w._connected = True
            page.bring_to_front()
            with self._session_state_lock:
                self._session_targets[session_id] = page.url
                self._session_heartbeats[session_id] = time.monotonic()
            return True

        def _connect(w: PlaywrightWorker):
            # A second worker must not claim the same unassigned about:blank
            # tab while the first session is navigating it to its target.
            with self._page_assignment_lock:
                return _connect_page(w)

        return bool(self._execute(_connect, timeout=180.0))

    def connect_managed_url(self, url: str, browser: Optional[str] = "Chrome") -> bool:
        """Open a Gemini/YouTube URL in the runner-managed Playwright browser.

        Media workflows must not depend on the user's normal Chrome
        ``chrome://inspect`` server.  That server can display Chrome's external
        remote-debugging consent sheet and leave the workflow waiting before a
        prompt is ever sent.  AI Studio already uses the persistent managed
        browser path, so media uses the same path and the same saved runner
        profile.  An already attached worker is reused; otherwise the matching
        managed Chrome/Edge process is started by the existing launcher.
        """
        candidate = (url or "").strip()
        parsed = urlsplit(candidate)
        allowed_hosts = {"gemini.google.com", "studio.youtube.com"}
        if parsed.scheme != "https" or parsed.netloc.lower() not in allowed_hosts:
            raise ValueError("The browser target must be a Gemini or YouTube Studio HTTPS URL.")
        target = urlunsplit(("https", parsed.netloc.lower(), parsed.path or "/", parsed.query, parsed.fragment))
        preference = (browser or "Chrome").strip() or "Chrome"
        if preference not in {"Chrome", "Edge"}:
            raise ValueError("Select Edge or Chrome for the managed media browser.")
        # Capture on the caller's workflow context; the worker thread has its
        # own ContextVar context and would otherwise use the shared "default"
        # reservation, falsely colliding with this workflow's existing tab.
        session_id = self._session_id()

        def _connect_page(w: PlaywrightWorker):
            attached = None
            if w.browser is not None:
                try:
                    if w.browser.is_connected():
                        attached = w.browser
                except Exception:
                    attached = None
            if attached is None:
                # Two newly started workflow workers can connect at the same
                # time. Serialize browser discovery/launch so they reuse one
                # signed-in profile; page work remains concurrent.
                with self._browser_launch_lock:
                    if w.browser is not None and w.browser.is_connected():
                        attached = w.browser
                    else:
                        errors = []
                        if preference == "Edge":
                            attached = self._start_managed_browser(w, errors)
                        else:
                            attached = self._start_managed_chrome_browser(w, errors)

            page = w.pages.get(session_id)
            target_parts = urlsplit(target)
            is_gemini_target = target_parts.netloc.lower() == "gemini.google.com"

            def canonical_gemini_session(owner):
                # Older media code used a service-specific child session for
                # Gemini while EditorBridge used the workflow's base session.
                # They still represent one workflow and must hand off the same
                # tab instead of rejecting each other as concurrent owners.
                legacy_suffix = ":media:gemini"
                return owner[:-len(legacy_suffix)] if owner.endswith(legacy_suffix) else owner

            def same_gemini_workflow(owner):
                return (
                    is_gemini_target
                    and canonical_gemini_session(owner) == canonical_gemini_session(session_id)
                )

            def same_url(left, right):
                try:
                    actual, expected = urlsplit(left or ""), urlsplit(right or "")
                    if (actual.scheme, actual.netloc.lower()) != (expected.scheme, expected.netloc.lower()):
                        return False
                    if actual.netloc.lower() == "gemini.google.com":
                        def chat_route(path):
                            path = re.sub(r"^/u/\d+(?=/|$)", "", path or "/")
                            return path.rstrip("/") or "/"
                        return chat_route(actual.path) == chat_route(expected.path)
                    return (actual.path, actual.query) == (expected.path, expected.query)
                except ValueError:
                    return False

            # ``pages`` is retained for resumable runs, so it is not by itself
            # an activity registry.  Ignore reservations that have not made a
            # browser call recently; otherwise a completed/failed workflow
            # forces every later run to open a second copy of the same chat.
            active_after = time.monotonic() - 180.0
            with self._session_state_lock:
                active_other_targets = [
                    (owner, owner_url)
                    for owner, owner_url in self._session_targets.items()
                    if owner != session_id
                    and not same_gemini_workflow(owner)
                    and owner_url
                    and (
                        self._session_active_calls.get(owner, 0) > 0
                        or self._session_heartbeats.get(owner, 0.0) >= active_after
                    )
                ]
            assigned_by_other = {
                item for sid, item in w.pages.items()
                if sid != session_id
                and not same_gemini_workflow(sid)
                and item is not None
                and not item.is_closed()
                and w.media_session_heartbeats.get(sid, 0.0) >= active_after
            }
            assigned_by_other.update(
                candidate
                for context in attached.contexts
                for candidate in context.pages
                if candidate is not None
                and not candidate.is_closed()
                and any(same_url(candidate.url, owner_url) for _, owner_url in active_other_targets)
            )
            def matches(candidate):
                if candidate is None or candidate.is_closed():
                    return False
                actual = urlsplit(candidate.url)
                # Gemini adds/removes harmless launch flags (for example
                # ``pli=1``) while navigating the same conversation.  Match
                # the chat route, not the transient query string, otherwise a
                # reconnect to one workflow opens a second tab for the same
                # /app/<chat-id>.  Keep exact URL matching for YouTube Studio.
                if target_parts.netloc.lower() == "gemini.google.com":
                    def chat_route(path):
                        path = re.sub(r"^/u/\d+(?=/|$)", "", path or "/")
                        return path.rstrip("/") or "/"
                    return (
                        actual.scheme == target_parts.scheme
                        and actual.netloc.lower() == target_parts.netloc.lower()
                        and chat_route(actual.path) == chat_route(target_parts.path)
                    )
                return (actual.scheme, actual.netloc.lower(), actual.path, actual.query) == (
                    target_parts.scheme, target_parts.netloc.lower(), target_parts.path, target_parts.query
                )

            # If the workflow is reconnecting through the old media alias,
            # take over its already assigned Gemini page even when the URL is
            # about to change.  This keeps the one-tab-per-workflow behavior
            # consistent across an app upgrade or an automatic resume.
            if page is None and is_gemini_target:
                page = next(
                    (
                        candidate for sid, candidate in w.pages.items()
                        if same_gemini_workflow(sid)
                        and candidate is not None
                        and not candidate.is_closed()
                    ),
                    None,
                )

            # Do not create a second tab and only then report a semantic
            # collision.  Two live media sessions on the same Gemini /app URL
            # share one server-side conversation, so opening a spare tab is
            # both misleading in the UI and unsafe for prompt routing.
            active_matching_owner = next(
                (
                    sid for sid, owner_url in active_other_targets
                    if is_gemini_target and same_url(target, owner_url)
                ),
                None,
            )
            if active_matching_owner is None:
                active_matching_owner = next(
                    (
                        sid for sid, candidate in w.pages.items()
                        if sid != session_id
                        and candidate in assigned_by_other
                        and matches(candidate)
                    ),
                    None,
                )
            if active_matching_owner is not None:
                w.media_page_conflicts[session_id] = True
                raise RuntimeError(
                    "Gemini chat collision: this chat URL is already assigned to "
                    f"active workflow session {active_matching_owner}. Use a unique "
                    "Gemini Task chat URL for each concurrent workflow; no new tab was opened."
                )

            # A page already assigned to this workflow is the workflow's tab,
            # even when its URL needs to change (for example, switching this
            # workflow from AI Studio to Gemini). Reuse and navigate it instead
            # of opening a second tab. Only search other tabs when this session
            # has no usable assignment.
            if page is not None and (page.is_closed() or page in assigned_by_other):
                page = None
            if page is None:
                page = next(
                    (candidate for context in attached.contexts for candidate in context.pages
                     if matches(candidate) and candidate not in assigned_by_other),
                    None,
                )
            if page is None:
                page = attached.contexts[0].new_page()
            if not matches(page):
                page.goto(target, wait_until="domcontentloaded", timeout=60000)
            if is_gemini_target:
                # Normalize this workflow's legacy alias so subsequent editor
                # and media calls see one owner and one page assignment.
                alias_heartbeats = [
                    w.media_session_heartbeats.get(sid, 0.0)
                    for sid in list(w.pages)
                    if sid != session_id and same_gemini_workflow(sid)
                ]
                for sid in list(w.pages):
                    if sid != session_id and same_gemini_workflow(sid):
                        w.pages.pop(sid, None)
                        w.media_session_heartbeats.pop(sid, None)
                if alias_heartbeats:
                    w.media_session_heartbeats[session_id] = max(
                        [w.media_session_heartbeats.get(session_id, 0.0), *alias_heartbeats]
                    )
            # A managed browser can retain duplicate tabs across an app
            # restart.  Reusing one matching tab is correct for this session;
            # close only matching tabs that are not owned by another active
            # workflow.  Never close a page listed in ``assigned_by_other``:
            # that is a real concurrent workflow and must remain isolated.
            for context in attached.contexts:
                for duplicate in list(context.pages):
                    if duplicate is page or duplicate in assigned_by_other:
                        continue
                    if not matches(duplicate):
                        continue
                    try:
                        duplicate.close()
                    except Exception:
                        pass
            # A second session using the exact Gemini conversation is still a
            # semantic collision even though it now has its own browser tab.
            # Record it so MediaWorkflow can fail/redirect explicitly instead
            # of silently mixing prompts and responses.
            w.media_page_conflicts[session_id] = any(
                candidate not in (None, page) and matches(candidate)
                for sid, candidate in w.pages.items()
                if sid != session_id
                and candidate is not None
                and not candidate.is_closed()
                and w.media_session_heartbeats.get(sid, 0.0) >= active_after
            )
            w.active_page = page
            w.pages[session_id] = page
            w.context = page.context
            w._connected = True
            page.bring_to_front()
            with self._session_state_lock:
                self._session_targets[session_id] = page.url
                self._session_heartbeats[session_id] = time.monotonic()
            return True

        def _connect(w: PlaywrightWorker):
            with self._page_assignment_lock:
                return _connect_page(w)

        return bool(self._execute(_connect, timeout=90.0))

    def _open_studio_page(
        self, w: PlaywrightWorker, browser, target_url: Optional[str], create: bool, use_blank: bool = False,
    ) -> bool:
        session_id = w.active_session_id
        assigned = w.active_page
        if assigned is not None and assigned.is_closed():
            w.pages.pop(session_id, None)
            w.active_page = assigned = None

        other_targets = self._other_recent_session_targets(session_id)

        def owned_by_other(page):
            return any(self._same_browser_page_route(page.url, owner_url) for _, owner_url in other_targets)

        if target_url:
            owner = next(
                (owner for owner, owner_url in other_targets
                 if self._same_browser_page_route(target_url, owner_url)),
                None,
            )
            if owner is not None:
                raise RuntimeError(
                    "Google AI Studio chat collision: this Studio URL is already assigned to "
                    f"active workflow session {owner}. Give each concurrent workflow its own Studio chat URL."
                )

        def matching(page, allow_redirect=True):
            if page.is_closed():
                return False
            if target_url is None:
                return _is_studio_url(page.url) or (page == assigned and _is_studio_login_url(page.url))
            if self._studio_url_key(target_url) == self._studio_url_key(page.url):
                return True
            return allow_redirect and (
                page == assigned or not _is_studio_login_url(page.url)
            ) and self._matches_target(session_id, target_url, page.url)

        def remember_target(page):
            if target_url:
                self._target_redirects[session_id] = (self._studio_url_key(target_url), page.url)

        def landed_on_studio(page, destination):
            return _is_studio_login_url(page.url) or (
                _is_studio_url(page.url) and (
                    destination == DEFAULT_AI_STUDIO_URL or self._same_ai_studio_app(page.url, destination)
                )
            )

        if assigned is not None and matching(assigned):
            remember_target(assigned)
            if create:
                assigned.bring_to_front()
            return True

        # A workflow can adopt a matching unassigned tab or create its own.
        # It must never navigate a tab attached to another workflow.
        used_pages = list(w.pages.values())
        contexts = browser.contexts
        available = [
            page for context in contexts for page in context.pages
            if page not in used_pages and not page.is_closed() and not owned_by_other(page)
        ]
        page = next((candidate for candidate in available if matching(candidate, allow_redirect=False)), None)
        if page is None:
            page = next((candidate for candidate in available if matching(candidate)), None)
        if page is None:
            if not create:
                return False
            page = assigned
            if page is None and use_blank:
                page = next((item for item in available if item.url == "about:blank"), None)
            owns_new_tab = page is None
            page = page or contexts[0].new_page()
            destination = target_url or DEFAULT_AI_STUDIO_URL
            before_url = page.url
            try:
                try:
                    response = page.goto(destination, wait_until="domcontentloaded", timeout=20000)
                except Exception as exc:
                    if page.url == before_url or not landed_on_studio(page, destination):
                        raise RuntimeError(
                            f"Browser connected, but opening the Studio URL failed: {self._exception_detail(exc)}"
                        ) from exc
                else:
                    if response and response.status >= 400 and not _is_studio_login_url(page.url):
                        raise RuntimeError(
                            f"Studio returned HTTP {response.status}. Check that the Google account has access to this URL."
                        )
                if not landed_on_studio(page, destination):
                    raise RuntimeError(
                        "Browser connected, but the Studio URL opened a different page. Check the saved URL and Google account."
                    )
            except Exception:
                if owns_new_tab:
                    try:
                        page.close()
                    except Exception:
                        pass
                raise

        w.active_page = page
        w.pages[session_id] = page
        w.context = page.context
        w._connected = True
        remember_target(page)
        with self._session_state_lock:
            self._session_targets[session_id] = page.url
            self._session_heartbeats[session_id] = time.monotonic()
        if create:
            page.bring_to_front()
        logger.info("Attached workflow session '%s' to an AI Studio tab.", session_id)
        return True

    def connect_cdp(self, port: Optional[int] = None, create_if_missing: bool = True,
                    url: Optional[str] = None) -> bool:
        """Attach to local DevTools, optionally opening the supplied Studio URL."""
        session_id = self._session_id()
        self._connection_errors.pop(session_id, None)
        try:
            target_url = normalize_ai_studio_url(url) if url else None

            def _connect(w: PlaywrightWorker):
                with self._page_assignment_lock:
                    errors = []
                    browser = self._existing_browser(w, port, errors)
                    if browser is None and errors:
                        logger.debug("Could not attach to DevTools: %s", "; ".join(errors))
                    return browser is not None and self._open_studio_page(w, browser, target_url, create_if_missing)

            return bool(self._execute(_connect, timeout=45.0 if create_if_missing else 25.0))
        except Exception as exc:
            detail = self._exception_detail(exc)
            self._connection_errors[session_id] = detail
            logger.debug("Could not attach to a Studio tab: %s", detail)
            return False

    def _start_managed_browser(self, w: PlaywrightWorker, errors: list):
        locations = [
            Path(os.environ[name])
            for name in ("LocalAppData", "ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")
            if os.environ.get(name)
        ]
        found_browser = False
        for name, relative_exe, profile_dir in self._managed_profiles():
            if name != "Edge":
                continue
            exe = next((root / relative_exe for root in locations if (root / relative_exe).is_file()), None)
            if exe is None:
                continue
            found_browser = True
            try:
                profile_dir.mkdir(parents=True, exist_ok=True)
                # If the user just signed in in ordinary Edge, close that same
                # profile cleanly before relaunching it with DevTools enabled.
                self._close_managed_edge_profile(profile_dir)
                # Keep automation in a persistent, isolated Edge profile and let
                # Edge choose a free DevTools port.
                argv = [
                    str(exe), "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                    f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check",
                    "about:blank",
                ]
                logger.info("Starting managed %s with profile %s.", name, profile_dir)
                proc = subprocess.Popen(argv)
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    debug_port = self._managed_debug_port(profile_dir)
                    if debug_port:
                        port, path = debug_port
                        try:
                            endpoint = self._get_devtools_socket(port, path)
                        except (OSError, RuntimeError, ValueError):
                            pass
                        else:
                            return self._attach_browser(w, port, endpoint)
                    exit_code = proc.poll()
                    if exit_code not in (None, 0):
                        raise RuntimeError(
                            f"the process exited with code {exit_code} before enabling DevTools. "
                            f"Check whether {name} was blocked from starting."
                        )
                    time.sleep(0.2)
                raise RuntimeError(
                    f"Managed {name} did not expose a usable DevTools endpoint within 30 seconds."
                )
            except Exception as exc:
                detail = f"Managed {name}: {self._exception_detail(exc)}"
                errors.append(detail)
                logger.warning("%s", detail)
        if not found_browser:
            errors.append("Microsoft Edge was not found in its standard installation locations.")
        raise RuntimeError(" ".join(errors))

    def launch_ai_studio_browser(self, url: str = DEFAULT_AI_STUDIO_URL) -> bool:
        """Open Studio in Chrome's persistent runner profile and attach with standard CDP."""
        session_id = self._session_id()
        try:
            target_url = normalize_ai_studio_url(url or DEFAULT_AI_STUDIO_URL)

            def _open(w: PlaywrightWorker):
                with self._page_assignment_lock:
                    errors = []
                    browser = self._existing_browser(w, None, errors)
                    if browser is None:
                        if errors:
                            logger.info(
                                "The existing Chrome profile did not expose Playwright-compatible CDP; "
                                "starting the persistent runner profile. Details: %s",
                                "; ".join(errors),
                            )
                        browser = self._start_managed_chrome_browser(w, errors)
                    return self._open_studio_page(w, browser, target_url, create=True, use_blank=False)

            connected = bool(self._execute(_open, timeout=70.0))
            if connected:
                self._connection_errors.pop(session_id, None)
            return connected
        except Exception as exc:
            detail = self._exception_detail(exc)
            self._connection_errors[session_id] = detail
            logger.warning("Studio connection failed for workflow '%s': %s", session_id, detail)
            return False

    def ensure_page(self) -> bool:
        """Ensure active_page is valid and on Google AI Studio."""
        return self.is_connected() or self.connect_cdp()

    def get_url(self) -> str:
        """Get the current URL of the active page."""
        if not self.is_connected():
            return ""
        def _get(w: PlaywrightWorker) -> str:
            return w.active_page.url if w.active_page else ""
        return self._execute(_get, timeout=3.0)

    @staticmethod
    def _same_ai_studio_app(current_url: str, target_url: str) -> bool:
        """After navigation, confirm the Studio route while allowing account redirects."""
        if not _is_studio_url(current_url) or not _is_studio_url(target_url):
            return False

        def route(url: str) -> str:
            return re.sub(r"^/u/\d+(?=/|$)", "", urlsplit(url).path).rstrip("/")

        return route(current_url) == route(target_url)

    # ═══════════════════════════════════════════════════
    # HIGH-LEVEL DOM AUTOMATION ACTIONS
    # ═══════════════════════════════════════════════════

    @staticmethod
    def _chat_input_is_editable(locator) -> bool:
        """Avoid Playwright's role-based editable guess for non-editable divs."""
        try:
            if bool(locator.evaluate("el => Boolean(el.isContentEditable)", timeout=250)):
                return True
            contenteditable = locator.get_attribute("contenteditable", timeout=250)
            if contenteditable is not None:
                return False
        except Exception:
            pass
        try:
            return bool(locator.is_editable(timeout=250))
        except Exception:
            return True

    @staticmethod
    def _visible_chat_input(page, *, include_disabled: bool = False):
        """Find the visible Studio composer, optionally returning it while disabled.

        AI Studio can keep the Build composer mounted while a blocking dialog
        disables it. Readiness checks need to distinguish that state from a
        missing Build chat, while prompt submission must still require an enabled
        input.
        """
        disabled_candidate = None

        def candidates(locator):
            """Enumerate matching controls so a stale first match cannot mask the live one."""
            try:
                found = locator.all()
                if found:
                    yield from found
                    return
            except Exception:
                pass
            try:
                count = locator.count()
                if count:
                    for index in range(min(count, 12)):
                        yield locator.nth(index)
                    return
            except Exception:
                pass
            try:
                yield locator.first
            except Exception:
                yield locator

        def consider(locator):
            nonlocal disabled_candidate
            try:
                if not locator.is_visible(timeout=150):
                    return None
                try:
                    enabled = locator.is_enabled(timeout=150)
                except Exception:
                    enabled = True
                if enabled:
                    # AI Studio may briefly leave a visible, enabled role
                    # textbox mounted while its contenteditable editor is
                    # transitioning.  ``fill`` then waits on that stale node
                    # for several seconds even though the replacement composer
                    # is already present later in the DOM.  Skip a visible but
                    # non-editable duplicate so the selector fallback can find
                    # the actual composer.
                    editable = PlaywrightBrowserManager._chat_input_is_editable(locator)
                    if editable:
                        return locator
                if include_disabled and disabled_candidate is None:
                    disabled_candidate = locator
            except Exception:
                pass
            return None

        # AI Studio's accessible textbox name has changed independently of its
        # placeholder across Build releases. Prefer its semantic role and name
        # before relying on concrete textarea/contenteditable markup.
        try:
            semantic = page.get_by_role(
                "textbox", name=re.compile(r"make changes|ask for anything", re.I)
            )
            for candidate in candidates(semantic):
                found = consider(candidate)
                if found is not None:
                    return found
        except Exception:
            pass

        # Try the current app-builder composer first to avoid scanning unrelated
        # project editors before reaching its textarea.
        for selector in (
            'textarea[placeholder*="Make changes" i]',
            'textarea[placeholder*="ask for anything" i]',
            'textarea[aria-label*="Make changes" i]',
            'textarea[aria-label*="ask for anything" i]',
            'textarea[data-placeholder*="Make changes" i]',
            '[role="textbox"][aria-label*="Make changes" i]',
            '[role="textbox"][aria-label*="ask for anything" i]',
            '[contenteditable="true"][aria-label*="Make changes" i]',
            '[contenteditable="true"][placeholder*="Make changes" i]',
        ):
            try:
                for candidate in candidates(page.locator(selector)):
                    found = consider(candidate)
                    if found is not None:
                        return found
            except Exception:
                continue

        selectors = (
            # AI Studio app builder (project edit view)
            '[contenteditable="true"][aria-label*="Make changes" i]',
            '[contenteditable="true"][aria-label*="ask for anything" i]',
            '[contenteditable="plaintext-only"][aria-label*="Make changes" i]',
            '[contenteditable="plaintext-only"][aria-label*="ask for anything" i]',
            '[contenteditable="true"][placeholder*="Make changes" i]',
            '[contenteditable="true"][placeholder*="ask for anything" i]',
            '[contenteditable="plaintext-only"][placeholder*="Make changes" i]',
            '[contenteditable="plaintext-only"][placeholder*="ask for anything" i]',
            'ms-prompt-input [contenteditable="true"]',
            'ms-autosize-textarea [contenteditable="true"]',
            'ms-prompt-input textarea',
            # Standard textarea selectors
            'textarea[placeholder*="Make changes" i]',
            'textarea[placeholder*="prompt" i]',
            'textarea[placeholder*="ask for anything" i]',
            'textarea[placeholder*="chat" i]',
            'textarea[aria-label*="prompt" i]',
            '.chat-input-textarea',
            # Accessible chat editors used by AI Studio's chat view
            '[contenteditable="true"][role="textbox"]',
        )
        for selector in selectors:
            try:
                for candidate in candidates(page.locator(selector)):
                    found = consider(candidate)
                    if found is not None:
                        return found
            except Exception:
                continue

        # Last resort: only accept an accessible editor whose own name identifies
        # it as a prompt/chat field. Do not pick an unrelated project textarea.
        try:
            for locator in page.locator('textarea, [contenteditable="true"]').all():
                name = " ".join(filter(None, (
                    locator.get_attribute("aria-label", timeout=150),
                    locator.get_attribute("placeholder", timeout=150),
                    locator.get_attribute("data-placeholder", timeout=150),
                ))).casefold()
                if any(token in name for token in ("prompt", "chat", "ask", "make changes", "message")):
                    found = consider(locator)
                    if found is not None:
                        return found
        except Exception:
            pass
        return disabled_candidate if include_disabled else None

    @staticmethod
    def _composer_text_key(value: str) -> str:
        """Compare composer text while ignoring browser-normalized whitespace."""
        return " ".join(str(value or "").replace("\u00a0", " ").split())

    def _fill_chat_composer(self, page, prompt: str, *, timeout: float = 15.0):
        """Fill and verify the currently editable AI Studio composer.

        Studio can replace its contenteditable node while another workflow is
        active.  A locator that was visible when discovered may become stale or
        non-editable before Playwright's fill action runs. Re-discover the live
        composer and retry the *fill only* for a short bounded period; the Send
        action remains a separate, single verified action in ``send_prompt``.
        """
        expected = self._composer_text_key(prompt)
        deadline = time.monotonic() + max(0.5, float(timeout))
        last_error = None
        while time.monotonic() < deadline:
            locator = self._visible_chat_input(page)
            if locator is None:
                time.sleep(0.2)
                continue
            try:
                locator.wait_for(state="visible", timeout=700)
                if not locator.is_enabled(timeout=300) or not self._chat_input_is_editable(locator):
                    time.sleep(0.2)
                    continue
                remaining_ms = max(500, min(3500, int((deadline - time.monotonic()) * 1000)))
                try:
                    locator.fill(prompt, timeout=remaining_ms)
                except Exception as exc:
                    last_error = exc

                try:
                    actual = locator.input_value(timeout=500)
                except Exception:
                    try:
                        actual = locator.inner_text(timeout=500)
                    except Exception:
                        actual = locator.evaluate(
                            "el => ('value' in el ? el.value : el.innerText || el.textContent || '')",
                            timeout=500,
                        )
                if expected and self._composer_text_key(actual) == expected:
                    return locator
            except Exception as exc:
                last_error = exc
            time.sleep(0.2)

        detail = f": {last_error}" if last_error is not None else ""
        raise RuntimeError(
            "Could not fill and verify the live AI Studio prompt field before the composer changed"
            f"{detail}"
        ) from last_error

    @staticmethod
    def _visible_composer_blocker(page) -> str:
        """Identify the environment-variable gate that disables Build input."""
        pattern = re.compile(r"enter your environment variable to continue", re.I)
        try:
            heading = page.get_by_text(pattern).first
            if heading.is_visible(timeout=100):
                return "environment_variables"
        except Exception:
            pass
        return ""

    @staticmethod
    def _model_downgrade_key(model_name: str) -> tuple:
        """Sort selectable Gemini models from strongest to lighter fallbacks."""
        name = (model_name or "").casefold()
        tiers = ("carbon", "argon", "neon", "hydrogen", "ultra", "pro", "thinking", "flash", "lite", "nano")
        # Match a whole family name so Preview does not affect the order.
        words = set(re.findall(r"[a-z]+", name))
        if "lite" in words:
            words.discard("flash")
        family = next((index for index, tier in enumerate(tiers) if tier in words), len(tiers))
        versions = tuple(-int(value) for value in re.findall(r"\d+", name))
        return family, versions

    @staticmethod
    def _next_lower_model_name(model_names: List[str], current_model: str) -> Optional[str]:
        """Return the next weaker available model; never wrap back to a stronger one."""
        current = PlaywrightBrowserManager._gemini_model_name(current_model)
        if not current:
            return None
        rank = PlaywrightBrowserManager._model_downgrade_key
        ordered = sorted(dict.fromkeys(model_names), key=rank)
        current_rank = rank(current)
        # Studio sometimes exposes an alias such as "Gemini Flash Latest" in
        # the selected picker, while its menu contains numbered model names.
        if "latest" in current.casefold() and not current_rank[1]:
            current_rank = next(
                (rank(name) for name in ordered if rank(name)[0] == current_rank[0] and rank(name)[1]),
                current_rank,
            )
        # The current model can be disabled after hitting its quota. Rank it
        # independently of the enabled choices and never retry a model alias.
        return next((
            name for name in ordered
            if rank(name) > current_rank
            and (rank(name)[1] or rank(name)[0] > current_rank[0])
        ), None)

    @staticmethod
    def _gemini_model_name(label: str) -> str:
        """Extract a Gemini model label, keeping compound names such as Flash Lite intact."""
        model_re = re.compile(
            r"\bGemini\s+(?:\d+(?:\.\d+)*\s+)?"
            r"(?:Flash(?:[\s\-‑]+Lite)?|Pro|Thinking|Ultra|Nano|Lite|Carbon|Argon|Neon|Hydrogen)\b"
            r"(?:\s+(?:Latest|Preview|Experimental))?",
            re.I,
        )
        match = model_re.search(" ".join((label or "").split()))
        return re.sub(r"[\-‑]", " ", match.group(0)) if match else ""

    @staticmethod
    def _exact_control_label(locator) -> List[str]:
        """Return individual accessible labels, avoiding combined parent text."""
        labels = []
        for getter in (
            lambda: locator.get_attribute("aria-label", timeout=150),
            lambda: locator.get_attribute("title", timeout=150),
        ):
            try:
                value = " ".join((getter() or "").split())
                if value:
                    labels.append(value.casefold())
            except Exception:
                pass
        try:
            visible_text = locator.inner_text(timeout=100) or ""
        except Exception:
            visible_text = ""
        try:
            icons = locator.locator("mat-icon, .material-icons, [data-mat-icon-name]").all()
        except Exception:
            icons = []
        for icon in icons:
            for getter in (
                lambda item=icon: item.inner_text(timeout=50),
                lambda item=icon: item.get_attribute("data-mat-icon-name", timeout=75),
                lambda item=icon: item.get_attribute("aria-label", timeout=75),
            ):
                try:
                    icon_text = getter()
                    if icon_text:
                        visible_text = re.sub(
                            re.escape(icon_text.strip()),
                            " ",
                            visible_text,
                            flags=re.I,
                        )
                except Exception:
                    pass
        value = " ".join(visible_text.split())
        if value:
            labels.append(value.casefold())
        return list(dict.fromkeys(labels))

    @staticmethod
    def _control_matches_exact_pattern(locator, pattern) -> bool:
        """Match a single control's own label, never a parent's combined text."""
        return any(pattern.fullmatch(label) for label in PlaywrightBrowserManager._exact_control_label(locator))

    @staticmethod
    def _model_picker_label(locator) -> str:
        labels = PlaywrightBrowserManager._exact_control_label(locator)
        if locator.evaluate("item => item.tagName === 'SELECT'", timeout=200):
            labels.insert(0, (locator.locator("option:checked").first.text_content(timeout=100) or "").casefold())
        for label in labels:
            model_name = PlaywrightBrowserManager._gemini_model_name(label)
            if model_name and "ran for" not in label and "running for" not in label:
                return model_name
        return ""

    @staticmethod
    def _visible_model_selector(page, include_text_fallback=True):
        """Find the live model picker, excluding model names in chat history."""
        selectors = [
            'mat-select[aria-label="Select the model for chat" i]',
            'mat-select',
            'select[aria-label*="model" i]',
            '[role="combobox"][aria-label*="model" i]',
            'button[aria-label*="model" i]',
            'button[title*="model" i]',
            '.model-selector:is(button, [role="button"], [role="combobox"])',
        ]
        if include_text_fallback:
            selectors.extend((
                'button:has-text("Gemini")',
                '[role="button"][aria-haspopup]:has-text("Gemini")',
            ))
        for selector in selectors:
            try:
                for locator in page.locator(selector).all():
                    if not locator.is_visible(timeout=100) or locator.evaluate("""item => Boolean(
                        item.closest('.model-name, .turn-header, mat-option, [role="option"], [role="listbox"], [role="menu"]')
                    )""", timeout=200):
                        continue
                    model_name = PlaywrightBrowserManager._model_picker_label(locator)
                    if model_name:
                        return locator, model_name
                    if selector.startswith('mat-select[aria-label="Select the model for chat"'):
                        # Some account tiers show a plain Default label. The
                        # menu's selected option or last response shows its model.
                        return locator, ""
            except Exception:
                continue
        return None, ""

    @staticmethod
    def _click_and_verify_control(control, effect, *, click_timeout_ms=1200,
                                  settle_timeout_s=2.0, fallback_timeout_s=2.0):
        """Click one model-picker control, then verify its expected UI effect.

        AI Studio can finish a click after Playwright's actionability wait has
        timed out, especially while another workflow is using a separate tab
        in the same Chromium process.  Observe the intended effect before
        trying a DOM click so a delayed first click is never duplicated.
        """
        def effect_visible(timeout_s):
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                try:
                    if effect():
                        return True
                except Exception:
                    pass
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.08)

        try:
            control.click(timeout=max(100, int(click_timeout_ms)))
        except Exception as click_error:
            # A timed-out Playwright click may already have reached the page.
            if effect_visible(settle_timeout_s):
                return True

            fallback_error = None
            try:
                if control.is_visible(timeout=200) and control.is_enabled(timeout=200):
                    control.evaluate("element => element.click()", timeout=800)
            except Exception as exc:
                fallback_error = exc
            if effect_visible(fallback_timeout_s):
                return True
            if fallback_error is not None:
                raise RuntimeError(
                    f"The control click timed out and its DOM fallback failed: {fallback_error}"
                ) from fallback_error
            raise click_error

        if not effect_visible(settle_timeout_s):
            raise TimeoutError("The model-picker click returned without the expected UI change.")
        return True

    @staticmethod
    def _visible_send_button(page, input_locator, *, require_enabled: bool = True):
        """Find the visible Send control; submission requires it enabled, status does not."""
        try:
            candidate = input_locator.evaluate_handle("""(input, requireEnabled) => {
              const composerSelector = 'form, [role="form"], ms-prompt-input, ms-autosize-textarea, '
                + '[data-testid*="composer" i], [data-testid*="prompt" i], '
                + '[class*="composer" i], [class*="prompt-input" i], [class*="input-container" i]';
              let node = input;
              for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
                const controls = Array.from(node.querySelectorAll('button, [role="button"]'));
                const semantic = node.matches(composerSelector);
                if (!semantic && (node.tagName === 'BODY' || node.tagName === 'HTML')) return null;
                if (!semantic && controls.length > 2) continue;
                for (const btn of controls) {
                  const label = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                  const title = (btn.getAttribute('title') || '').trim().toLowerCase();
                  const text = (btn.textContent || '').trim().toLowerCase();
                  const icon = Array.from(btn.querySelectorAll('mat-icon, [data-mat-icon-name]'))
                    .map(el => (el.textContent || el.getAttribute('data-mat-icon-name') || '').trim().toLowerCase())
                    .join(' ');
                  const send = ['send', 'send message', 'submit', 'submit prompt'].includes(label)
                    || ['send', 'send message', 'submit', 'submit prompt'].includes(title)
                    || ['send', 'send message', 'submit'].includes(text)
                    || /(^|\\s)arrow_upward(?:_alt)?($|\\s)/.test(icon);
                  const rect = btn.getBoundingClientRect();
                  if (send && (!requireEnabled || !btn.disabled) && rect.width > 0 && rect.height > 0) return btn;
                }
                if (semantic) return null;
              }
              return null;
            }""", bool(require_enabled), timeout=750)
            return candidate.as_element()
        except Exception:
            return None

    @staticmethod
    def _has_visible_send_button(page, input_locator) -> bool:
        """Check for a visible Send control, even if empty-composer state disables it."""
        return PlaywrightBrowserManager._visible_send_button(
            page, input_locator, require_enabled=False
        ) is not None

    @staticmethod
    def _has_visible_stop_button(page, input_locator) -> bool:
        """Detect Studio's in-composer stop control, including icon-only buttons."""
        try:
            return bool(input_locator.evaluate("""input => {
              const composerSelector = 'form, [role="form"], ms-prompt-input, ms-autosize-textarea, '
                + '[data-testid*="composer" i], [data-testid*="prompt" i], '
                + '[class*="composer" i], [class*="prompt-input" i], [class*="input-container" i]';
              let node = input;
              for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
                const semantic = node.matches(composerSelector);
                if (node.tagName === 'BODY' || node.tagName === 'HTML') return false;
                const controls = Array.from(node.querySelectorAll('button, [role="button"]'));
                if (!semantic && controls.length > 8) continue;
                for (const btn of controls) {
                  const label = (btn.getAttribute('aria-label') || btn.getAttribute('title') || '')
                    .trim().toLowerCase().replace(/\\s+/g, ' ');
                  const text = (btn.textContent || '').trim().toLowerCase().replace(/\\s+/g, ' ');
                  const icons = Array.from(btn.querySelectorAll(
                    'mat-icon, [data-mat-icon-name], .material-symbols-outlined, .material-icons'
                  )).map(el => (el.getAttribute('data-mat-icon-name') || el.textContent || '')
                    .trim().toLowerCase()).join(' ');
                  const stopLabel = /^(stop|stop generation|stop generating(?: response)?|stop response)$/
                    .test(label || text);
                  const stopIcon = /(^|\\s)(stop|stop_circle|stop_circle_filled|stop_circle_outline)(\\s|$)/
                    .test(icons || text);
                  const rect = btn.getBoundingClientRect();
                  if ((stopLabel || stopIcon) && !btn.disabled && rect.width > 0 && rect.height > 0) return true;
                }
                if (semantic) return false;
              }
              return false;
            }""", timeout=750))
        except Exception:
            return False

    @staticmethod
    def _has_new_finished_response(state: Dict[str, Any], submission: Dict[str, Any]) -> bool:
        """Completion requires a new finished turn and no live generation control."""
        if (
            state.get("is_generating")
            or state.get("has_stop_btn")
            or not state.get("is_finished")
        ):
            return False
        status_text = (state.get("status_text") or "").strip()
        baseline_status = (submission.get("baseline_status") or "").strip()
        current_turn_count = int(state.get("turn_header_count") or 0)
        baseline_turn_count = int(submission.get("baseline_turn_count") or 0)
        return bool(
            status_text
            and (status_text != baseline_status or current_turn_count > baseline_turn_count)
        )

    @staticmethod
    def _inspect_page(page, baseline_body="", *, quick: bool = False) -> Dict[str, Any]:
        """Read chat readiness, generation, model and visible usage hints from the DOM."""
        url = page.url or ""
        state = {
            "is_generating": False,
            "is_finished": False,
            "is_cancelled": False,
            "is_timed_out": False,
            "status_text": "",
            "has_stop_btn": False,
            "has_send_btn": False,
            "chat_ready": False,
            "composer_present": False,
            "composer_enabled": False,
            "composer_blocker": "",
            "chat_changed": False,
            "model": "",
            "usage_text": "",
            "usage_remaining": None,
            "turn_header_count": 0,
            "url": url,
            "title": "",
            "is_ai_studio": _is_studio_url(url),
            "requires_login": _is_studio_login_url(url),
        }
        if state["requires_login"]:
            state["is_ai_studio"] = True
        chat_input = None
        if not quick:
            try:
                composer = PlaywrightBrowserManager._visible_chat_input(
                    page, include_disabled=True
                )
                state["composer_present"] = composer is not None
                if composer is not None:
                    try:
                        state["composer_enabled"] = composer.is_enabled(timeout=150)
                    except Exception:
                        state["composer_enabled"] = True
                    if state["composer_enabled"]:
                        chat_input = composer
                    else:
                        state["composer_blocker"] = (
                            PlaywrightBrowserManager._visible_composer_blocker(page)
                        )
            except Exception:
                pass
            state["chat_ready"] = chat_input is not None

        body_text = ""
        if not quick:
            try:
                # Body text is useful for usage and the last response's model label,
                # but keep the read bounded because Studio projects can have thousands
                # of rendered nodes and long conversation histories.
                body_text = page.locator("body").inner_text(timeout=500)
            except Exception:
                body_text = ""
        body_lines = [line.strip() for line in body_text.splitlines() if line.strip()]
        state["chat_changed"] = bool(baseline_body and body_text and body_text != baseline_body)

        # AI Studio exposes the active response state in its turn header. Read
        # the newest header: older turns remain in the DOM and may say "Ran for"
        # while the current response is still working.
        turn_headers = None
        has_turn_headers = False
        try:
            turn_headers = page.locator(".turn-header")
            if quick:
                latest_header = turn_headers.last
                if latest_header.is_visible(timeout=150):
                    state["status_text"] = (latest_header.inner_text(timeout=150) or "").strip()[:160]
                    has_turn_headers = bool(state["status_text"])
            else:
                state["turn_header_count"] = turn_headers.count()
                has_turn_headers = state["turn_header_count"] > 0
                if has_turn_headers:
                    # Do not fall back to an older completed header if the newest
                    # response has not rendered its status text yet.
                    latest_header = turn_headers.nth(state["turn_header_count"] - 1)
                    if latest_header.is_visible(timeout=150):
                        state["status_text"] = (latest_header.inner_text(timeout=150) or "").strip()[:160]
        except Exception:
            pass

        # Fallbacks for AI Studio layouts that do not render turn headers.
        for selector in (
            '[aria-label*="Running for" i]',
            '[aria-label*="Ran for" i]',
            '.model-status',
        ) if not has_turn_headers else ():
            try:
                locator = page.locator(selector).first
                if locator.is_visible(timeout=75):
                    text = (locator.inner_text(timeout=100) or "").strip()
                    if text:
                        state["status_text"] = text[:160]
                        break
            except Exception:
                continue

        if quick:
            # Sending only needs to know whether a response is still in flight.
            # Avoid the full transcript/model/usage scan at each submission check.
            for selector in (
                'button[aria-label*="stop" i]',
                'button[title*="stop" i]',
                '[role="button"][aria-label*="stop" i]',
                '[aria-label*="stop generating" i]',
            ):
                try:
                    if page.locator(selector).first.is_visible(timeout=100):
                        state["has_stop_btn"] = True
                        break
                except Exception:
                    continue
            status_lower = state["status_text"].lower()
            state["is_cancelled"] = bool(re.search(r"\bcancel(?:ed|led)\b", status_lower))
            state["is_timed_out"] = bool(re.search(r"\b(?:timed?\s*out|timeout)\b", status_lower))
            if not (state["is_cancelled"] or state["is_timed_out"]):
                state["is_generating"] = bool(
                    re.search(r"\b(running\s+for|working|generating|loading|thinking)\b", status_lower)
                    or state["has_stop_btn"]
                )
            state["is_finished"] = bool(re.search(r"\bran\s+for\b", status_lower))
            return state

        # The selected control is authoritative when present. In Build mode
        # it is hidden in Settings, so otherwise report the most recent turn.
        _, state["model"] = PlaywrightBrowserManager._visible_model_selector(page, include_text_fallback=False)
        if not state["model"]:
            model_name = PlaywrightBrowserManager._gemini_model_name
            state["model"] = model_name(state["status_text"])
            if not state["model"] and not has_turn_headers:
                state["model"] = next((
                    name for line in reversed(body_lines)
                    if re.match(r"^Gemini\b", line, re.I) and (name := model_name(line))
                ), "")

        for selector in (
            'button[aria-label*="stop" i]',
            'button[title*="stop" i]',
            '[role="button"][aria-label*="stop" i]',
            '[aria-label*="stop generating" i]',
        ):
            try:
                if page.locator(selector).first.is_visible(timeout=75):
                    state["has_stop_btn"] = True
                    break
            except Exception:
                continue

        if state["chat_ready"]:
            try:
                state["has_send_btn"] = PlaywrightBrowserManager._has_visible_send_button(page, chat_input)
            except Exception:
                pass
            try:
                state["has_stop_btn"] = state["has_stop_btn"] or PlaywrightBrowserManager._has_visible_stop_button(
                    page, chat_input
                )
            except Exception:
                pass

        status_lower = state["status_text"].lower()
        state["is_cancelled"] = bool(re.search(r"\bcancel(?:ed|led)\b", status_lower))
        state["is_timed_out"] = bool(re.search(r"\b(?:timed?\s*out|timeout)\b", status_lower))
        terminal_status = state["is_cancelled"] or state["is_timed_out"]
        if not terminal_status and (
            re.search(r"\b(running\s+for|working|generating|loading|thinking)\b", status_lower)
            or state["has_stop_btn"]
        ):
            state["is_generating"] = True
        if re.search(r"\bran\s+for\b", status_lower):
            state["is_finished"] = True

        try:
            usage_lines = [
                line for line in body_lines
                if re.search(
                    r"\b(quota|rate limit|requests? (?:left|remaining)|tokens? (?:left|remaining|used|total)|"
                    r"(?:input|output|prompt|response) tokens?|resets? in|rpm|tpm|rpd)\b|"
                    r"\busage\s*(?:[:=]|of)\s*\d",
                    line, re.I,
                )
            ]
            if usage_lines:
                state["usage_text"] = " · ".join(dict.fromkeys(usage_lines[-3:]))[:240]
                remaining_match = re.search(
                    r"\b(\d+)\s+(?:requests?|prompts?|tokens?)\s+(?:left|remaining)\b|\b(?:remaining|left)\D{0,12}(\d+)\b",
                    state["usage_text"], re.I,
                )
                if remaining_match:
                    state["usage_remaining"] = int(next(group for group in remaining_match.groups() if group))
        except Exception:
            pass
        return state

    def send_prompt(
        self,
        prompt: str,
        cancel_event: Optional[threading.Event] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Directly fills the prompt into the chat textarea in the DOM and submits it.
        This path does not use clipboard paste or screen coordinates.
        """
        if cancel_event and cancel_event.is_set():
            return "cancelled"
        state = state or self.get_chat_status()
        if not state.get("connected"):
            raise RuntimeError("No Playwright browser page is connected for this workflow")
        if not state.get("is_ai_studio"):
            raise RuntimeError(f"Connected browser tab is not Google AI Studio: {state.get('url', '')}")

        deadline = time.time() + (120 if state.get("requires_login") else 25)
        while state.get("requires_login") or not state.get("chat_ready"):
            if cancel_event and cancel_event.wait(timeout=0.1):
                return "cancelled"
            if not state.get("requires_login") and state.get("url") and not _is_studio_url(state["url"]):
                raise RuntimeError(f"Connected browser tab is not Google AI Studio: {state.get('url', '')}")
            if time.time() >= deadline:
                if state.get("requires_login"):
                    raise TimeoutError("Google AI Studio login was not completed within 120 seconds")
                if state.get("composer_present") and not state.get("composer_enabled"):
                    if state.get("composer_blocker") == "environment_variables":
                        raise RuntimeError(
                            "Google AI Studio Build chat is open, but its prompt box is disabled by the "
                            "environment-variable dialog. Close or complete that dialog, then try again."
                        )
                    raise RuntimeError(
                        "Google AI Studio Build chat is open, but its prompt box is disabled. "
                        "Resolve the blocking Studio dialog, then try again."
                    )
                raise RuntimeError("Google AI Studio is open, but its chat input was not found. Open a chat screen and try again.")
            if cancel_event:
                cancel_event.wait(timeout=0.9)
            else:
                time.sleep(1)
            state = self.get_chat_status()

        session_id = self._session_id()

        progress = {"stage": "checking the active Studio chat"}

        def _send(w: PlaywrightWorker) -> str:
            if cancel_event and cancel_event.is_set():
                return "cancelled"
            page = w.active_page
            if not page:
                raise RuntimeError("No active Playwright page connected")

            progress["stage"] = "checking the current Studio tab"
            if not _is_studio_url(page.url) or _is_studio_login_url(page.url):
                raise RuntimeError(f"The AI Studio chat session changed: {page.url}")

            progress["stage"] = "checking whether a response is still running"
            initial_state = self._inspect_page(page, quick=True)
            if initial_state.get("is_generating"):
                raise RuntimeError("Google AI Studio is still generating a response. Wait for it to finish before sending the next step.")

            progress["stage"] = "locating the chat composer"
            inp = self._visible_chat_input(page)
            if inp is None:
                raise RuntimeError("Google AI Studio chat input was not found; no text was sent.")

            # Capture the old page before filling so a repeated/stale error banner
            # cannot be mistaken for the result of this submission.
            baseline_body = ""
            try:
                baseline_body = page.locator("body").inner_text(timeout=1000)
            except Exception:
                pass
            baseline_status = state.get("status_text") or initial_state.get("status_text", "")
            baseline_turn_count = int(
                state.get("turn_header_count") or initial_state.get("turn_header_count") or 0
            )
            baseline_lines = Counter(
                " ".join(line.casefold().split())
                for line in baseline_body.splitlines()
                if line.strip()
            )

            progress["stage"] = "filling and verifying the live chat composer"
            inp = self._fill_chat_composer(page, prompt, timeout=15.0)
            expected_key = self._composer_text_key(prompt)

            if cancel_event and cancel_event.is_set():
                return "cancelled"

            send_button = None
            progress["stage"] = "finding the Studio send button"
            for _ in range(8):
                if cancel_event and cancel_event.is_set():
                    return "cancelled"
                send_button = self._visible_send_button(page, inp)
                if send_button is not None:
                    break
                time.sleep(0.15)

            if send_button is not None:
                progress["stage"] = "submitting the prompt"
                # Chromium can be slow to acknowledge a real button click when
                # another workflow is active in the same browser. A Playwright
                # timeout is not proof that the click was never dispatched, so
                # record it and verify the page before considering a fallback.
                send_click_error = None
                submit_method = "Send button"
                try:
                    send_button.click(timeout=10000)
                except Exception as exc:
                    send_click_error = exc
                    submit_method = "Send button (submission confirmed after click timeout)"
            else:
                # AI Studio's app-builder prompt is a multiline textarea, where
                # Enter inserts a newline instead of submitting. Do not alter the
                # user's prompt or wait for a submission that did not happen.
                raise RuntimeError(
                    "AI Studio prompt is filled, but its Send button could not be identified. "
                    "The prompt was left unsent; check that the chat composer is visible."
                )

            w.submission_state[session_id] = {
                "started_at": time.time(),
                "baseline_body": baseline_body,
                "baseline_status": baseline_status,
                "baseline_turn_count": baseline_turn_count,
                "prompt_length": len(prompt),
            }

            # A click alone is not proof that the message was sent. Wait briefly
            # for the composer to clear, the prompt to appear, generation to start,
            # or an error to render.
            baseline_flat = " ".join(baseline_body.casefold().split())
            prompt_flat = " ".join(prompt.casefold().split())
            def wait_for_acceptance(timeout_s: float) -> bool:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if cancel_event and cancel_event.is_set():
                        return False
                    try:
                        body_now = page.locator("body").inner_text(timeout=500)
                    except Exception:
                        body_now = ""
                    try:
                        remaining_input = inp.input_value(timeout=500)
                    except Exception:
                        try:
                            remaining_input = inp.inner_text(timeout=500)
                        except Exception:
                            remaining_input = ""
                    body_flat = " ".join(body_now.casefold().split())
                    composer_flat = " ".join((remaining_input or "").casefold().split())
                    composer_prompt_count = int(bool(prompt_flat) and prompt_flat in composer_flat)
                    prompt_increased = (
                        bool(prompt_flat)
                        and body_flat.count(prompt_flat)
                        > baseline_flat.count(prompt_flat) + composer_prompt_count
                    )
                    state_now = self._inspect_page(page, quick=True)
                    current_lines = Counter(
                        " ".join(line.casefold().split())
                        for line in body_now.splitlines()
                        if line.strip()
                    )
                    has_error = any(
                        current_lines[line] > baseline_lines[line]
                        and re.search(
                            r"quota|rate limit|resource[_\s-]*exhausted|try again later|failed to generate",
                            line,
                            re.I,
                        )
                        for line in current_lines
                    )
                    if (
                        prompt_increased
                        or state_now.get("is_generating")
                        or has_error
                        or (not (remaining_input or "").strip() and body_now != baseline_body)
                    ):
                        return True
                    time.sleep(0.2)
                return False

            accepted = False
            progress["stage"] = "confirming Studio accepted the prompt"
            accepted = wait_for_acceptance(8.0)
            if cancel_event and cancel_event.is_set():
                return "cancelled"

            fallback_attempted = False
            if not accepted and send_click_error is not None:
                # Only issue the one DOM fallback if the composer still holds
                # this exact prompt and the page shows neither a new user turn
                # nor active generation. This avoids resending a prompt whose
                # first click succeeded but whose Playwright acknowledgment lagged.
                try:
                    current_body = page.locator("body").inner_text(timeout=1000)
                except Exception:
                    current_body = ""
                try:
                    current_input = inp.input_value(timeout=750)
                except Exception:
                    try:
                        current_input = inp.inner_text(timeout=750)
                    except Exception:
                        current_input = ""
                current_state = self._inspect_page(page, quick=True)
                current_body_flat = " ".join(current_body.casefold().split())
                prompt_in_history = (
                    bool(prompt_flat)
                    and current_body_flat.count(prompt_flat) > baseline_flat.count(prompt_flat)
                )
                prompt_still_in_composer = self._composer_text_key(current_input) == expected_key
                if (
                    prompt_still_in_composer
                    and not prompt_in_history
                    and not current_state.get("is_generating")
                ):
                    try:
                        if send_button.is_visible(timeout=500) and send_button.is_enabled(timeout=500):
                            fallback_attempted = True
                            send_button.evaluate("element => element.click()", timeout=1500)
                            submit_method = "verified DOM fallback after delayed Send click"
                            accepted = wait_for_acceptance(8.0)
                    except Exception as fallback_error:
                        logger.warning(
                            "AI Studio Send click timed out and the verified DOM fallback failed: %s",
                            fallback_error,
                        )

            if not accepted:
                w.submission_state.pop(session_id, None)
                if send_button is not None and send_click_error is not None:
                    fallback_detail = (
                        "The guarded DOM retry did not confirm delivery. "
                        if fallback_attempted else
                        "The page state did not make a retry safe. "
                    )
                    raise RuntimeError(
                        "AI Studio did not confirm the Send action after a click error. "
                        f"{fallback_detail}The prompt was not counted as complete; inspect the "
                        "composer and chat before resuming to avoid a duplicate submission."
                    ) from send_click_error
                raise RuntimeError(
                    "AI Studio did not confirm the prompt submission. The input stayed in place, "
                    "so the step was not counted or retried automatically."
                )

            usage = w.usage_state.setdefault(session_id, {"submitted": 0, "quota_switches": 0, "last_model": ""})
            usage["submitted"] += 1
            logger.info("AI Studio accepted %s (%s characters)", submit_method, len(prompt))
            return f"Prompt submitted via Playwright DOM ({len(prompt)} characters)."

        # Include time spent waiting behind another workflow's browser task.
        return self._execute(_send, timeout=45.0, progress=progress)

    def stop_generation(self) -> bool:
        """Click AI Studio's visible generation-stop control, if one is present."""
        if not self.is_connected():
            return False

        def _stop(w: PlaywrightWorker) -> bool:
            page = w.active_page
            if not page:
                return False

            stop_labels = re.compile(
                r"^(?:stop|stop generation|stop generating(?: response)?|stop response|stop generating response)$",
                re.I,
            )
            stop_icons = {"stop", "stop_circle", "stop_circle_filled", "stop_circle_outline"}
            for control in page.locator("button, [role='button']").all():
                try:
                    if not control.is_visible(timeout=100) or not control.is_enabled():
                        continue
                    accessible_label = (
                        control.get_attribute("aria-label")
                        or control.get_attribute("title")
                        or ""
                    )
                    visible_text = control.inner_text(timeout=100) or ""
                    icon_text = ""
                    for selector in ("mat-icon", "[data-mat-icon-name]"):
                        icon = control.locator(selector).first
                        if icon.count():
                            icon_text = (
                                icon.get_attribute("data-mat-icon-name")
                                or icon.inner_text(timeout=100)
                                or ""
                            ).strip().casefold()
                            if icon_text:
                                break
                    exact_stop_label = bool(
                        stop_labels.fullmatch(" ".join(accessible_label.split()))
                        if accessible_label
                        else stop_labels.fullmatch(" ".join(visible_text.split()))
                    )
                    if not exact_stop_label and icon_text not in stop_icons:
                        continue
                    control.click(timeout=1200)
                    logger.info("Clicked AI Studio's visible stop-generation control.")
                    return True
                except Exception:
                    continue
            return False

        try:
            return bool(self._execute(_stop, timeout=5.0))
        except Exception as exc:
            logger.debug("Could not click AI Studio's stop-generation control: %s", exc)
            return False



    def get_chat_status(self) -> Dict[str, Any]:
        """Return browser, chat, selected model and observed usage state for this workflow."""
        session_id = self._session_id()
        empty = {
            "connected": False, "is_ai_studio": False, "chat_ready": False,
            "composer_present": False, "composer_enabled": False,
            "composer_blocker": "",
            "url": "", "title": "", "model": "", "usage_text": "",
            "usage_remaining": None,
            "is_generating": False, "is_finished": False, "status_text": "",
            "submitted": 0, "quota_switches": 0,
        }
        if not self.is_connected():
            return empty

        def _read(w: PlaywrightWorker) -> Dict[str, Any]:
            page = w.active_page
            if not page:
                return dict(empty)
            baseline = (w.submission_state.get(session_id) or {}).get("baseline_body", "")
            try:
                state = self._inspect_page(page, baseline)
            except Exception as exc:
                # Preserve the browser attachment even if Studio temporarily
                # fails to expose optional chat/model details. Run can then show
                # “chat input not ready” instead of falsely claiming no browser.
                logger.debug("AI Studio DOM details are temporarily unavailable: %s", exc)
                url = page.url or ""
                state = dict(empty)
                state.update({
                    "url": url,
                    "title": "",
                    "is_ai_studio": _is_studio_url(url),
                    "requires_login": _is_studio_login_url(url),
                })
            state["connected"] = True
            requested, landed = self._target_redirects.get(session_id, ("", ""))
            # Bind the account slot Studio actually opened after Google sign-in.
            if requested and _is_studio_login_url(landed) and not state.get("requires_login"):
                if self._matches_target(session_id, requested, state["url"]):
                    self._target_redirects[session_id] = (requested, state["url"])
            telemetry = w.usage_state.get(session_id, {})
            state["submitted"] = telemetry.get("submitted", 0)
            state["quota_switches"] = telemetry.get("quota_switches", 0)
            state["last_model"] = telemetry.get("last_model", "")
            return state

        try:
            return self._execute(_read, timeout=10.0)
        except Exception as exc:
            logger.debug("Could not finish reading AI Studio DOM state: %s", exc)
            return empty

    def _auto_click_proceed(self, page, status_callback=None) -> bool:
        """
        Clicks the explicit Proceed action on AI Studio's App Builder plan card.
        Other Continue/Approve controls (for example, account or billing dialogs)
        are intentionally not treated as plan approval.
        Returns True if a Proceed button was found and clicked.
        """
        try:
            clicked = page.evaluate("""() => {
                const bodyText = document.body ? document.body.innerText || '' : '';
                if (!/here(?:'|’)s a plan to build your app/i.test(bodyText)) {
                    return {clicked: false};
                }
                const allBtns = document.querySelectorAll('button, [role="button"]');
                for (const btn of allBtns) {
                    if (btn.disabled) continue;
                    const text = (btn.textContent || '').trim().toLowerCase();
                    const label = (btn.getAttribute('aria-label') || '').toLowerCase();
                    if (text === 'proceed' || label === 'proceed') {
                        // Make sure it's visible (not hidden or off-screen)
                        const rect = btn.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0) {
                            btn.click();
                            return {clicked: true, label: btn.textContent.trim()};
                        }
                    }
                }
                return {clicked: false};
            }""")
            if clicked and clicked.get("clicked"):
                label = clicked.get("label", "Proceed")
                logger.info(f"Auto-clicked plan action button: '{label}'")
                if status_callback:
                    status_callback("waiting", f"🔵 Clicked '{label}' — waiting for AI to implement...")
                time.sleep(1.5)  # Let the new generation start
                return True
        except Exception as e:
            logger.debug(f"_auto_click_proceed error: {e}")
        return False

    def continue_pending_plan(self, status_callback=None) -> bool:
        """Advance an already-visible App Builder plan card before a new step."""
        if not self.is_connected():
            return False

        def _continue(w: PlaywrightWorker) -> bool:
            if not w.active_page:
                return False
            return self._auto_click_proceed(w.active_page, status_callback)

        try:
            return bool(self._execute(_continue, timeout=5.0))
        except Exception as exc:
            logger.debug("Could not inspect an existing AI Studio plan card: %s", exc)
            return False

    def is_generating(self) -> Dict[str, Any]:
        """
        Read only the active turn header and composer controls for status polling.
        This stays lightweight even when Studio has a long conversation history.
        """
        def _check(w: PlaywrightWorker) -> Dict[str, Any]:
            page = w.active_page
            res = {
                "is_generating": False,
                "is_finished": False,
                "status_text": "",
                "has_stop_btn": False,
                "has_send_btn": False,
                "chat_ready": False,
                "chat_changed": False,
                "model": "",
                "usage_text": "",
            }
            if not page:
                return res
            try:
                res.update(self._inspect_generation_state(page))
            except Exception as e:
                logger.debug(f"is_generating DOM check error: {e}")

            return res

        if not self.is_connected():
            return {"is_generating": False, "status_text": "", "has_stop_btn": False, "has_send_btn": False}
        # The worker is shared with the GUI's browser monitor. Give queued status
        # reads time to run instead of failing a completed AI step after 4s.
        return self._execute(_check, timeout=15.0)

    @staticmethod
    def _inspect_generation_state(page) -> Dict[str, Any]:
        """Use one small DOM evaluation for the response status and composer state."""
        return page.evaluate("""() => {
          const visible = el => {
            if (!el) return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility !== 'hidden';
          };
          const headers = Array.from(document.querySelectorAll('.turn-header'));
          const hasHeaders = headers.length > 0;
          const latestHeader = hasHeaders ? headers[headers.length - 1] : null;
          const statusText = latestHeader
            ? (visible(latestHeader) ? (latestHeader.innerText || '').trim().slice(0, 160) : '')
            : ((document.querySelector('[aria-label*="Running for" i], [aria-label*="Ran for" i], .model-status')?.innerText || '').trim().slice(0, 160));

          const inputSelectors = [
            'textarea[placeholder*="Make changes" i]',
            'textarea[placeholder*="ask for anything" i]',
            '[contenteditable="true"][aria-label*="Make changes" i]',
            '[contenteditable="true"][placeholder*="Make changes" i]'
          ];
          let input = null;
          for (const selector of inputSelectors) {
            input = Array.from(document.querySelectorAll(selector)).find(el => visible(el) && !el.disabled) || null;
            if (input) break;
          }

          let composer = input;
          for (let depth = 0; composer && depth < 8; depth++, composer = composer.parentElement) {
            if (composer.matches('form, [role="form"], ms-prompt-input, ms-autosize-textarea, '
              + '[data-testid*="composer" i], [data-testid*="prompt" i], [class*="composer" i], '
              + '[class*="prompt-input" i], [class*="input-container" i]')) break;
          }
          if (composer && !composer.matches('form, [role="form"], ms-prompt-input, ms-autosize-textarea, '
            + '[data-testid*="composer" i], [data-testid*="prompt" i], [class*="composer" i], '
            + '[class*="prompt-input" i], [class*="input-container" i]')) composer = null;

          let hasSend = false;
          let hasStop = false;
          if (composer) {
            for (const button of composer.querySelectorAll('button, [role="button"]')) {
              if (!visible(button)) continue;
              const label = (button.getAttribute('aria-label') || button.title || '').trim().toLowerCase();
              const text = (button.innerText || button.textContent || '').trim().toLowerCase();
              const icons = Array.from(button.querySelectorAll(
                'mat-icon, [data-mat-icon-name], .material-symbols-outlined, .material-icons'
              )).map(el => (el.getAttribute('data-mat-icon-name') || el.innerText || el.textContent || '')
                .trim().toLowerCase()).join(' ');
              const values = `${label} ${text} ${icons}`;
              if (/^(send|send message|submit|submit prompt)$/.test(label)
                || /(^|\\s)arrow_upward(?:_alt)?($|\\s)/.test(values)) hasSend = true;
              if (!button.disabled && (/^(stop|stop generation|stop generating(?: response)?|stop response)$/.test(label)
                || /(^|\\s)(stop|stop_circle|stop_circle_filled|stop_circle_outline)($|\\s)/.test(values))) hasStop = true;
            }
          }

          const lower = statusText.toLowerCase();
          const isCancelled = /\\bcancel(?:ed|led)\\b/.test(lower);
          const isTimedOut = /\\b(?:timed?\\s*out|timeout)\\b/.test(lower);
          const isGenerating = !isCancelled && !isTimedOut
            && (/\\b(running\\s+for|working|generating|loading|thinking)\\b/.test(lower) || hasStop);
          return {
            status_text: statusText,
            turn_header_count: headers.length,
            chat_ready: !!input,
            has_send_btn: hasSend,
            has_stop_btn: hasStop,
            is_generating: isGenerating,
            is_cancelled: isCancelled,
            is_timed_out: isTimedOut,
            is_finished: /\\bran\\s+for\\b/.test(lower),
            chat_changed: false
          };
        }""")

    def wait_for_completion(
        self,
        timeout_s: float = 2700.0,
        status_callback: Optional[Callable[[str, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        auto_rotate: bool = True,
    ) -> str:
        """
        Waits dynamically for the AI generation to finish using native DOM event/state tracking.
        Resolves instantly the exact millisecond the AI finishes or pre-ends.
        """
        start_time = time.time()
        last_progress_at = start_time
        last_error_check_at = start_time - 3.0
        stable_idle_count = 0
        completion_warning_sent = False
        session_id = self._session_id()

        try:
            submission = self._execute(lambda w: dict(w.submission_state.get(session_id) or {}), timeout=15.0)
        except Exception as exc:
            # A queued GUI status read can briefly delay this lookup. Retry the
            # read only; never resend the prompt during completion recovery.
            submission_error = exc
            for retry in range(2):
                if cancel_event and cancel_event.is_set():
                    return "cancelled"
                if status_callback:
                    status_callback(
                        "waiting",
                        f"Studio status is busy; checking the same submission again ({retry + 1}/2). The prompt will not be resent.",
                    )
                if cancel_event:
                    cancel_event.wait(timeout=1.0)
                else:
                    time.sleep(1.0)
                try:
                    submission = self._execute(
                        lambda w: dict(w.submission_state.get(session_id) or {}), timeout=15.0
                    )
                    break
                except Exception as retry_error:
                    submission_error = retry_error
            else:
                message = f"Could not read the active AI Studio submission state after retries; the prompt was not resent: {submission_error}"
                if status_callback:
                    status_callback("error", message)
                return f"error: {message}"

        if status_callback:
            status_callback("waiting", "🔵 AI processing: Monitoring generation status via DOM...")

        # Grace period for initial submission
        if cancel_event and cancel_event.wait(timeout=1.0):
            return "cancelled"
        elif not cancel_event:
            time.sleep(1.0)

        while True:
            if cancel_event and cancel_event.is_set():
                return "cancelled"

            elapsed = time.time() - start_time
            if elapsed >= timeout_s:
                logger.warning(f"Playwright DOM wait timed out after {timeout_s}s")
                return "timeout"
            if status_callback and time.time() - last_progress_at >= 15:
                remaining = max(0, int(timeout_s - elapsed))
                status_callback(
                    "waiting",
                    f"Waiting for Google AI Studio to confirm completion. {int(elapsed)}s elapsed; "
                    f"{remaining}s until timeout. Page was left in place; no prompt was resent.",
                )
                last_progress_at = time.time()

            # Error scans read visible chat text, so run them every few seconds
            # rather than every status poll. This keeps the shared CDP worker
            # available for generation-state checks on large conversations.
            errors = []
            if time.time() - last_error_check_at >= 3.0:
                errors = self.detect_errors(submission.get("baseline_body", ""))
                last_error_check_at = time.time()
            if errors:
                err_msg = " | ".join(errors)
                is_quota = is_google_ai_studio_quota_error(err_msg)
                if is_quota:
                    if auto_rotate:
                        if status_callback:
                            status_callback(
                                "typing",
                                "Google AI Studio reported a usage limit. Checking for a lower available Gemini model...",
                            )
                        rotated = self.rotate_model()
                        if rotated:
                            chat = self.get_chat_status()
                            switched_model = chat.get("last_model") or chat.get("model") or "a lower model"
                            if status_callback:
                                status_callback(
                                    "typing",
                                    f"Quota detected; switched to {switched_model}. Retrying this step without refreshing the page.",
                                )
                            return "retry_with_new_model"
                        rotation_error = getattr(self, "_model_rotation_errors", {}).get(
                            self._session_id(), ""
                        )
                        reason = f" Details: {rotation_error.rstrip('.')}." if rotation_error else ""
                        message = (
                            "Google AI Studio reported a daily or model usage limit, but the runner could not "
                            "select and verify a lower Gemini model."
                            f"{reason} The prompt was not retried, and this workflow step remains pending. "
                            "In Studio, open Settings and look for Select the model for chat. "
                            "Choose an available model or wait for the quota to reset, then click Resume."
                        )
                        if status_callback:
                            status_callback("error", message)
                        return f"error: {message}"
                    message = "Quota detected. Auto-Switch Model is disabled, so this prompt was not retried."
                    if status_callback:
                        status_callback("error", message)
                    return f"error: {message}"
                if status_callback:
                    status_callback("error", f"❌ AI Studio Error: {err_msg}")
                return f"error: {err_msg}"

            # Check generation state. A changed body is not enough: it may only
            # mean Studio added the user's prompt. Advancing requires a finished
            # status on a new assistant turn and a ready Send control.
            try:
                gen_state = self.is_generating()
            except TimeoutError as exc:
                # A single delayed status read must not fail a step whose prompt
                # has already been accepted. Keep monitoring the same turn.
                if status_callback and time.time() - last_progress_at >= 5:
                    status_callback(
                        "waiting",
                        f"Studio's browser status read is delayed ({exc}); the same response is still being tracked and no prompt was resent.",
                    )
                    last_progress_at = time.time()
                if cancel_event and cancel_event.wait(timeout=1.0):
                    return "cancelled"
                elif not cancel_event:
                    time.sleep(1.0)
                continue
            is_gen = gen_state.get("is_generating", False)
            status_text = gen_state.get("status_text") or (
                "generation active" if is_gen else "waiting for Studio to mark this response complete"
            )
            status_is_new = bool(
                status_text
                and (
                    status_text.strip() != (submission.get("baseline_status") or "").strip()
                    or int(gen_state.get("turn_header_count") or 0)
                    > int(submission.get("baseline_turn_count") or 0)
                )
            )
            canceled_status = gen_state.get("is_cancelled") or re.search(
                r"\bcancel(?:ed|led)\b", status_text, re.I
            )
            timed_out_status = gen_state.get("is_timed_out") or re.search(
                r"\b(?:timed?\s*out|timeout)\b", status_text, re.I
            )
            if status_is_new and (canceled_status or timed_out_status):
                outcome = "timed out" if timed_out_status else "was canceled"
                message = (
                    f"Google AI Studio marked the new response {outcome}. The response is incomplete; "
                    "the prompt was not resent and this workflow step remains pending. Review the Studio "
                    "result, then Resume the step if appropriate."
                )
                if status_callback:
                    status_callback("error", message)
                return f"error: {message}"
            submitted_at = submission.get("started_at")
            submission_elapsed = time.time() - submitted_at if submitted_at else elapsed
            new_finish_status = self._has_new_finished_response(gen_state, submission)

            if is_gen:
                stable_idle_count = 0
                if status_callback:
                    status_callback("waiting", f"🔵 AI is generating ({status_text})")
            else:
                if new_finish_status:
                    stable_idle_count += 1
                else:
                    stable_idle_count = 0

                # Require two consecutive reads of a new completed turn. If the
                # visible status is missing or uncertain, wait or fail closed;
                # never advance just because the prompt changed the page body.
                if new_finish_status and stable_idle_count >= 2:
                    if "ran for 0s" in status_text.lower() or "ran for 0 s" in status_text.lower():
                        errors = self.detect_errors(submission.get("baseline_body", ""))
                        if errors:
                            err_msg = " | ".join(errors)
                            if status_callback:
                                status_callback("error", f"❌ AI Studio Error: {err_msg}")
                            return f"error: {err_msg}"

                    # A completed plan can require a user-visible Proceed action;
                    # click it only after the new turn is confirmed finished.
                    def _check_proceed(w: PlaywrightWorker) -> bool:
                        return self._auto_click_proceed(w.active_page, status_callback)
                    try:
                        proceed_clicked = self._execute(_check_proceed, timeout=5.0)
                    except Exception:
                        proceed_clicked = False

                    if proceed_clicked:
                        stable_idle_count = 0
                        completion_warning_sent = False
                        try:
                            def _snapshot_after_proceed(w: PlaywrightWorker):
                                page = w.active_page
                                if not page:
                                    return "", "", 0
                                try:
                                    body = page.locator("body").inner_text(timeout=1000)
                                except Exception:
                                    body = ""
                                state = self._inspect_page(page)
                                return body, state.get("status_text", ""), state.get("turn_header_count", 0)

                            new_body, new_status, new_turn_count = self._execute(
                                _snapshot_after_proceed, timeout=4.0
                            )
                            if new_body:
                                submission["baseline_body"] = new_body
                            submission["baseline_status"] = new_status
                            submission["baseline_turn_count"] = new_turn_count
                            submission["started_at"] = time.time()
                            self._execute(
                                lambda w: w.submission_state.__setitem__(session_id, dict(submission)),
                                timeout=3.0,
                            )
                        except Exception:
                            pass
                        continue

                    if status_callback:
                        status_callback("waiting", "✅ AI Studio confirmed this response is finished.")
                    return "done"

                if submitted_at and submission_elapsed >= 30.0 and not new_finish_status and not completion_warning_sent:
                    completion_warning_sent = True
                    if status_callback:
                        status_callback(
                            "waiting",
                            "Studio has not marked this response complete yet. The next workflow step is blocked.",
                        )

            if cancel_event and cancel_event.wait(timeout=1.0):
                return "cancelled"
            elif not cancel_event:
                time.sleep(1.0)

    def detect_errors(self, baseline_body: str = "") -> List[str]:
        """Detect new visible errors, including quota notices rendered inside the chat."""
        def _get_errors(w: PlaywrightWorker) -> List[str]:
            page = w.active_page
            if not page:
                return []
            try:
                body = page.locator("body").inner_text(timeout=750)
            except Exception:
                body = ""
            baseline_lines = Counter(
                " ".join(line.casefold().split())
                for line in (baseline_body or "").splitlines()
                if line.strip()
            )
            current_lines = Counter(
                " ".join(line.casefold().split())
                for line in (body or "").splitlines()
                if line.strip()
            )
            error_selectors = [
                '.error-text',
                'mat-error',
                '.banner-error',
                '[role="alert"]',
                '.error-container',
                'snack-bar-container',
            ]
            found = []

            def add_if_new(message):
                lines = [" ".join(line.casefold().split()) for line in (message or "").splitlines() if line.strip()]
                new_lines = [line for line in lines if current_lines[line] > baseline_lines[line]]
                rendered = " | ".join(dict.fromkeys(new_lines))
                if rendered and rendered not in found:
                    found.append(rendered)

            for sel in error_selectors:
                try:
                    locs = page.locator(sel).all()
                    for loc in locs:
                        if loc.is_visible(timeout=100):
                            add_if_new(loc.inner_text(timeout=100))
                except Exception:
                    pass

            for line in (line.strip() for line in body.splitlines()):
                if is_google_ai_studio_quota_error(line):
                    add_if_new(line)

            # Also detect general API/model errors (Invalid argument, unexpected error, etc.)
            general_error_pattern = re.compile(
                r"(?:invalid argument|invalid request|bad request|permission denied|"
                r"unexpected error|internal error|failed to generate|something went wrong|"
                r"(?:task|response|generation|request) timed?\s*out|response cancel(?:ed|led))",
                re.I,
            )
            # Only match lines near error indicators (e.g. warning icon, "Ran for 0s")
            error_context_lines = [
                line.strip() for line in body.splitlines()
                if general_error_pattern.search(line.strip())
            ]
            for line in error_context_lines:
                add_if_new(line)

            return found

        if not self.is_connected():
            return []
        try:
            return self._execute(_get_errors, timeout=8.0)
        except Exception:
            return []

    def rotate_model(self) -> bool:
        """Move only downward to the next enabled Gemini fallback and verify it."""
        session_id = self._session_id()
        rotation_errors = getattr(self, "_model_rotation_errors", None)
        if rotation_errors is None:
            rotation_errors = {}
            self._model_rotation_errors = rotation_errors
        rotation_errors[session_id] = ""
        deadline = time.monotonic() + 35.0

        def fail(reason: str) -> bool:
            rotation_errors[session_id] = reason
            logger.warning("AI Studio model auto-switch stopped: %s", reason)
            return False

        def _rotate(w: PlaywrightWorker) -> bool:
            page = w.active_page
            if not page:
                return fail("the connected AI Studio tab is unavailable")

            settings_picker = page.locator(
                'ms-settings-chat-panel mat-select[aria-label="Select the model for chat" i]:visible'
            ).first
            close_settings = page.locator(
                '.mat-mdc-dialog-surface:has(ms-settings-chat-panel) '
                '.panel-header button[aria-label="Close panel" i]:visible'
            ).first
            opened_settings = False
            model_dropdown = None

            def remaining_ms(cap: int) -> float:
                left = (deadline - time.monotonic()) * 1000
                if left <= 0:
                    raise TimeoutError("the model-switch deadline expired")
                return min(cap, left)

            def click(control, effect):
                return self._click_and_verify_control(
                    control,
                    effect,
                    click_timeout_ms=remaining_ms(1000),
                    settle_timeout_s=2.5,
                    fallback_timeout_s=2.0,
                )

            try:
                model_dropdown, before = self._visible_model_selector(page)
                if model_dropdown is None:
                    # Build workspaces expose the model in the Settings panel,
                    # separate from the model labels on completed turns.
                    for selector in (
                        'ms-settings-toggle-button button[aria-label="Settings" i]',
                        'button[aria-label*="Chat settings" i]',
                        'button[title*="Chat settings" i]',
                        'button[aria-label="Settings" i]',
                    ):
                        settings_button = page.locator(f"{selector}:visible").first
                        if settings_button.is_visible():
                            click(settings_button, settings_picker.is_visible)
                            opened_settings = True
                            if selector in (
                                'ms-settings-toggle-button button[aria-label="Settings" i]',
                                'button[aria-label="Settings" i]',
                            ):
                                try:
                                    settings_picker.wait_for(state="visible", timeout=remaining_ms(1800))
                                except Exception:
                                    pass  # Older layouts use a different selector.
                            break
                    if opened_settings and not settings_picker.is_visible():
                        # A legacy Chat settings control can mount a different
                        # picker on the next browser frame.
                        time.sleep(0.1)
                    model_dropdown, before = self._visible_model_selector(page)

                if model_dropdown is None:
                    return fail("Settings did not expose a model picker in the connected Studio tab")

                in_build_settings = settings_picker.is_visible()
                native_select = model_dropdown.evaluate("control => control.tagName === 'SELECT'", timeout=200)
                if not native_select and model_dropdown.get_attribute("aria-expanded", timeout=200) != "true":
                    click(model_dropdown, lambda: model_dropdown.get_attribute("aria-expanded", timeout=200) == "true")

                # Angular links the picker to its overlay by ID. On older
                # layouts only the model menu's option roles/classes are present.
                option_selector = ", ".join((
                    "mat-option",
                    '[role="option"]',
                    '[role="menuitem"]',
                    '[role="radio"]',
                    "mat-radio-button",
                    '[role="listbox"] button',
                    '[role="listbox"] [role="button"]',
                    '[role="menu"] button',
                    '[role="menu"] [role="button"]',
                    '[role="radiogroup"] button',
                    ".cdk-overlay-pane button",
                    '.cdk-overlay-pane [role="button"]',
                    "ms-model-selector button",
                    "ms-model-selector-item",
                    '[class*="model-selector" i] button',
                    '[class*="model-menu" i] button',
                ))
                if native_select:
                    option_nodes = model_dropdown.locator("option")
                else:
                    menu_id = model_dropdown.get_attribute("aria-controls", timeout=200)
                    scope = page.locator(f"[id={json.dumps(menu_id)}]") if menu_id else page
                    option_nodes = scope.locator(f":is({option_selector}):visible")
                    try:
                        option_nodes.first.wait_for(state="visible", timeout=remaining_ms(1500))
                    except Exception:
                        pass
                options = []
                selected_name = ""
                for option in option_nodes.all():
                    try:
                        labels = self._exact_control_label(option)
                        if native_select:
                            labels.append((option.text_content(timeout=100) or "").casefold())
                        name = next((
                            model_name
                            for label in labels
                            if (model_name := self._gemini_model_name(label))
                        ), "")
                        if not name:
                            continue
                        if option.evaluate("""item => item.selected === true
                            || ['aria-selected', 'aria-checked', 'data-selected'].some(
                                key => item.getAttribute(key) === 'true')
                            || item.classList.contains('selected')""", timeout=200):
                            selected_name = name
                        if not option.is_enabled(timeout=200) or re.search(
                            r"\b(?:paid|unavailable|not available|upgrade|coming soon)\b",
                            " ".join(labels),
                            re.I,
                        ):
                            continue
                        options.append((name, option))
                    except Exception:
                        continue

                current_name = selected_name or before
                if not current_name:
                    current_name = self._inspect_page(page).get("model", "")
                if not options:
                    return fail(
                        "the picker opened but exposed no enabled Gemini model choices without a Paid requirement"
                    )
                if not current_name:
                    return fail("the selected model could not be identified; no fallback was guessed")
                enabled_models = list(dict.fromkeys(name for name, _ in options))
                expected = self._next_lower_model_name(enabled_models, current_name)
                if not expected:
                    available = ", ".join(enabled_models)
                    return fail(
                        f"no lower Gemini model is available after {current_name}. Available choices: {available}"
                    )

                def picker_changed() -> bool:
                    return self._model_picker_label(model_dropdown).casefold() == expected.casefold()

                target = next(option for name, option in options if name == expected)
                if native_select:
                    index = target.evaluate("item => item.index", timeout=remaining_ms(200))
                    model_dropdown.select_option(index=index, timeout=remaining_ms(2000))
                else:
                    option_id = target.get_attribute("id", timeout=remaining_ms(200))
                    if option_id:
                        target = scope.locator(f"[id={json.dumps(option_id)}]")
                    click(target, picker_changed)

                verify_until = min(deadline, time.monotonic() + 2.0)
                while time.monotonic() < verify_until and not picker_changed():
                    time.sleep(0.1)
                if not picker_changed():
                    return fail(
                        f"AI Studio did not confirm the model changed from {current_name} to {expected}"
                    )

                if in_build_settings:
                    if close_settings.is_visible():
                        click(close_settings, lambda: not settings_picker.is_visible())
                    if settings_picker.is_visible():
                        try:
                            settings_picker.wait_for(state="hidden", timeout=remaining_ms(1500))
                        except Exception:
                            return fail(f"the model changed to {expected}, but the Settings panel is still open")

                telemetry = w.usage_state.setdefault(
                    session_id, {"submitted": 0, "quota_switches": 0, "last_model": ""}
                )
                telemetry["quota_switches"] += 1
                telemetry["last_model"] = expected
                logger.info("AI Studio downgraded model from %s to %s", current_name, expected)
                return True
            except Exception as exc:
                logger.error("Playwright model downgrade failed: %s", exc)
                return fail(f"the model picker interaction failed ({self._exception_detail(exc)})")
            finally:
                try:
                    if (
                        model_dropdown is not None
                        and model_dropdown.get_attribute("aria-expanded", timeout=remaining_ms(100)) == "true"
                    ):
                        page.keyboard.press("Escape")
                    if opened_settings and close_settings.is_visible():
                        click(close_settings, lambda: not settings_picker.is_visible())
                except Exception:
                    pass

        if not self.is_connected():
            return fail("the Playwright connection to AI Studio is not active")
        try:
            return bool(self._execute(_rotate, timeout=38.0))
        except Exception as exc:
            logger.error("Could not switch the AI Studio model: %s", exc)
            return fail(f"the browser DOM did not respond to the model-switch check ({exc})")

    def refresh_page(self) -> bool:
        """Reloads the active Google AI Studio tab cleanly via DOM."""
        def _reload(w: PlaywrightWorker) -> bool:
            page = w.active_page
            if not page:
                return False
            page.reload(wait_until="domcontentloaded")
            return True

        if not self.is_connected():
            return False
        try:
            return bool(self._execute(_reload, timeout=15.0))
        except Exception:
            return False

    def republish_and_test(self, status_callback: Optional[Callable[[str, str], None]] = None) -> bool:
        """Publish or republish through controls inside AI Studio's publish panel."""
        republish_pattern = re.compile(r"^republish(?:\s*&\s*test|\s+and\s+test)?$", re.I)
        publish_app_pattern = re.compile(r"^publish\s+(?:your\s+)?app$", re.I)
        publish_pattern = re.compile(r"^publish$", re.I)
        continue_pattern = re.compile(r"^continue$", re.I)
        visit_pattern = re.compile(r"^visit$", re.I)

        def panel_for(page):
            # Scope actions to AI Studio's publish panel. This excludes the toolbar
            # Publish button, chat history, and controls inside the app preview.
            for selector in ("ms-settings-publish-panel", "[role='dialog']", "mat-dialog-container"):
                try:
                    candidates = page.locator(selector)
                    count = candidates.count()
                    for index in range(count - 1, max(-1, count - 4), -1):
                        candidate = candidates.nth(index)
                        if candidate.is_visible(timeout=150):
                            return candidate
                except Exception:
                    continue
            return None

        def controls(root, pattern, hint):
            if root is None:
                return []
            found, seen = [], set()

            def consider(candidates):
                try:
                    count = min(candidates.count(), 12)
                except Exception:
                    return
                for index in range(count):
                    locator = candidates.nth(index)
                    try:
                        if not locator.is_visible(timeout=150) or not locator.is_enabled(timeout=150):
                            continue
                        if not self._control_matches_exact_pattern(locator, pattern):
                            continue
                        identity = locator.evaluate(
                            "el => [el.tagName, el.id, el.getAttribute('aria-label') || '', "
                            "(el.innerText || '').trim()].join('|')",
                            timeout=150,
                        )
                        if identity not in seen:
                            seen.add(identity)
                            found.append(locator)
                    except Exception:
                        continue

            # Role locators include accessible-name-only controls. The CSS fallback
            # supports Studio's custom buttons and its Republish <a> element.
            for role in ("link", "button"):
                try:
                    consider(root.get_by_role(role, name=re.compile(hint, re.I)))
                except Exception:
                    pass
            try:
                consider(root.locator('button, a, [role="button"], [role="link"]').filter(
                    has_text=re.compile(hint, re.I)
                ))
            except Exception:
                pass
            return found

        def panel_text(root):
            if root is None:
                return ""
            try:
                return " ".join(root.inner_text(timeout=600).split())[:1200]
            except Exception:
                return ""

        def error_detail(text):
            lowered = text.casefold()
            markers = (
                "failed to publish app", "deployment failed", "publish failed",
                "build failed", "permission denied", "quota exceeded",
            )
            if any(marker in lowered for marker in markers):
                return text[:600] or "Google AI Studio reported a publishing error."
            return ""

        def open_panel(page):
            # This opens Studio's settings panel only; it is never a publish action.
            for selector in ('button[aria-label="Open publish settings" i]', "#publish-button-tour-anchor"):
                try:
                    control = page.locator(selector).last
                    if control.is_visible(timeout=200) and control.is_enabled(timeout=200):
                        control.click(timeout=1200)
                        return True
                except Exception:
                    continue
            return False

        def _start(w: PlaywrightWorker):
            page = w.active_page
            if not page or not _is_studio_url(page.url):
                return "invalid_page"
            try:
                page.bring_to_front()
            except Exception:
                pass
            root = panel_for(page)
            if root is None:
                return "panel_opened" if open_panel(page) else "missing_publish_panel"

            text = panel_text(root)
            error = error_detail(text)
            if error:
                return f"publish_error:{error}"

            republish = controls(root, republish_pattern, r"republish")
            if republish:
                republish[-1].click(timeout=1200)
                return "republish_clicked"

            if "control gemini api usage" in text.casefold():
                continue_controls = controls(root, continue_pattern, r"continue")
                if continue_controls:
                    continue_controls[-1].click(timeout=1200)
                    return "continued"
                return "panel_ready"

            publish_app = controls(root, publish_app_pattern, r"publish")
            if publish_app:
                publish_app[-1].click(timeout=1200)
                return "publish_submitted"

            # Bare Publish is actionable only inside the publish panel. The toolbar
            # action is outside this root and is treated solely as navigation.
            publish = controls(root, publish_pattern, r"publish")
            if publish:
                publish[-1].click(timeout=1200)
                return "publish_submitted"
            return "panel_ready"

        continued_phases = set()

        def advance(w: PlaywrightWorker, allow_submit: bool):
            page = w.active_page
            root = panel_for(page) if page else None
            if root is None:
                return {"action": "", "phase": "Publish panel", "error": ""}
            text = panel_text(root)
            error = error_detail(text)
            phase_text = text.casefold()
            phase = (
                "Control Gemini API usage" if "control gemini api usage" in phase_text else
                "Final touches" if "final touches" in phase_text else
                "Publishing" if re.search(r"\b(?:in progress|building|deploying|publishing)\b", phase_text) else
                "Publish panel"
            )
            if error:
                return {"action": "", "phase": phase, "error": error}

            if "control gemini api usage" in phase_text and phase not in continued_phases:
                continue_controls = controls(root, continue_pattern, r"continue")
                if continue_controls:
                    continue_controls[-1].click(timeout=1200)
                    continued_phases.add(phase)
                    return {"action": "continued", "phase": phase, "error": ""}

            if not allow_submit:
                return {"action": "", "phase": phase, "error": ""}

            republish = controls(root, republish_pattern, r"republish")
            if republish:
                republish[-1].click(timeout=1200)
                return {"action": "republish_clicked", "phase": phase, "error": ""}

            publish_app = controls(root, publish_app_pattern, r"publish")
            if publish_app:
                publish_app[-1].click(timeout=1200)
                return {"action": "publish_submitted", "phase": phase, "error": ""}

            publish = controls(root, publish_pattern, r"publish")
            if publish:
                publish[-1].click(timeout=1200)
                return {"action": "publish_submitted", "phase": phase, "error": ""}
            return {"action": "", "phase": phase, "error": ""}

        def deployment_state(w: PlaywrightWorker) -> Dict[str, Any]:
            page = w.active_page
            root = panel_for(page) if page else None
            if root is None:
                return {
                    "visit": False, "republish": False, "in_progress": False,
                    "wizard": False, "failed": False, "phase": "Publish panel", "error": "",
                }
            text = panel_text(root)
            lowered = text.casefold()
            visit = bool(controls(root, visit_pattern, r"visit"))
            republish = bool(controls(root, republish_pattern, r"republish"))
            phase = (
                "Published" if visit and republish else
                "Control Gemini API usage" if "control gemini api usage" in lowered else
                "Final touches" if "final touches" in lowered else
                "Publishing" if re.search(r"\b(?:in progress|building|deploying|publishing)\b", lowered) else
                "Publish panel"
            )
            return {
                # Visit is a readiness signal only. The runner never follows it.
                "visit": visit,
                "republish": republish,
                "in_progress": bool(re.search(r"\b(?:in progress|building|deploying|publishing)\b", lowered)),
                "wizard": any(marker in lowered for marker in ("control gemini api usage", "final touches")),
                "failed": bool(error_detail(text)),
                "error": error_detail(text),
                "phase": phase,
            }

        if not self.is_connected():
            return False
        try:
            action_state = self._execute(_start, timeout=12.0)
            if action_state in ("invalid_page", "missing_publish_panel"):
                logger.warning("AI Studio publish action could not start: %s", action_state)
                return False
            if action_state.startswith("publish_error:"):
                detail = action_state.partition(":")[2]
                if status_callback:
                    status_callback("error", f"Google AI Studio blocked publishing: {detail}")
                logger.warning("AI Studio blocked publishing: %s", detail)
                return False
            if status_callback:
                status_callback("waiting", f"Google AI Studio publish panel is ready ({action_state.replace('_', ' ')}).")

            publish_started = action_state in ("republish_clicked", "publish_submitted")
            panel_open = action_state == "panel_opened"
            clicked_at = time.time()
            deadline = clicked_at + 180
            stable_ready = 0
            last_phase = ""
            last_progress_at = clicked_at

            while time.time() < deadline:
                advance_state = self._execute(
                    lambda w, allow=not publish_started: advance(w, allow), timeout=7.0
                )
                action = advance_state.get("action", "")
                if action in ("republish_clicked", "publish_submitted"):
                    publish_started = True
                elif action == "continued":
                    panel_open = True

                state = self._execute(deployment_state, timeout=7.0)
                phase = state.get("phase", "Publish panel")
                if state.get("failed"):
                    detail = state.get("error") or "Google AI Studio reported a publish failure."
                    if status_callback:
                        status_callback("error", f"Google AI Studio blocked publishing: {detail}")
                    logger.error("AI Studio reported a publish/deployment failure: %s", detail)
                    return False

                if phase != last_phase:
                    last_phase = phase
                    if status_callback:
                        details = {
                            "Control Gemini API usage": "Publish step 2: confirming the existing Gemini API usage setting.",
                            "Final touches": "Publish step 3: submitting the app's final touches.",
                            "Publishing": "Google AI Studio is deploying the app; waiting for its status to settle.",
                            "Published": "Checking that Visit and Republish are both visible and deployment is complete.",
                            "Publish panel": "Waiting for an actionable Publish or Republish control in the Studio panel.",
                        }
                        status_callback("waiting", details.get(phase, "Waiting for Google AI Studio."))

                if status_callback and time.time() - last_progress_at >= 15:
                    elapsed = int(time.time() - clicked_at)
                    remaining = max(0, int(deadline - time.time()))
                    status_callback(
                        "waiting",
                        f"Google AI Studio publish flow is on {phase}. {elapsed}s elapsed; "
                        f"{remaining}s until the 180s timeout.",
                    )
                    last_progress_at = time.time()

                ready = bool(
                    publish_started and state.get("visit") and state.get("republish")
                    and not state.get("in_progress") and not state.get("wizard")
                    and time.time() - clicked_at >= 4
                )
                if ready:
                    stable_ready += 1
                    if stable_ready >= 2:
                        logger.info("AI Studio publish/republish completed; left the page on the publish panel")
                        return True
                else:
                    stable_ready = 0

                time.sleep(0.4 if panel_open and not action else 0.8)

            logger.warning("AI Studio did not confirm publish completion before the 180-second timeout")
            return False
        except Exception as exc:
            logger.error("AI Studio publish/republish failed: %s", exc)
            return False


class PlaywrightBrowserSession:
    """Workflow-scoped view over the shared Playwright worker and browser context."""
    def __init__(self, manager: PlaywrightBrowserManager, session_id: str):
        self._manager = manager
        self._session_id = session_id or "default"

    def __getattr__(self, name):
        value = getattr(self._manager, name)
        if not callable(value):
            return value

        def _bound(*args, **kwargs):
            token = self._manager._session_context.set(self._session_id)
            try:
                return value(*args, **kwargs)
            finally:
                self._manager._session_context.reset(token)
        return _bound


# Global singleton instance helper
_manager_instance: Optional[PlaywrightBrowserManager] = None
_manager_instance_lock = threading.Lock()

def get_playwright_manager(session_id: Optional[str] = None):
    global _manager_instance
    with _manager_instance_lock:
        if _manager_instance is None:
            _manager_instance = PlaywrightBrowserManager()
        manager = _manager_instance
    if session_id:
        return PlaywrightBrowserSession(manager, str(session_id))
    return manager
