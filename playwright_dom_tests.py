import json
import re
import threading
import time
import unittest
import contextvars
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path

from playwright.sync_api import sync_playwright

from playwright_browser_manager import (
    PlaywrightBrowserManager,
    PlaywrightBrowserSession,
    PlaywrightWorker,
    is_google_ai_studio_quota_error,
)
from editor_bridge import EditorBridge
from workflow_engine import Workflow, WorkflowEngine, WorkflowStep


class PlaywrightDomTests(unittest.TestCase):
    class Control:
        def __init__(self, text):
            self.text = text

        def get_attribute(self, name):
            return None

        def inner_text(self, timeout=None):
            return self.text

    def test_workflow_sessions_execute_browser_calls_on_separate_workers(self):
        class FakePage:
            def __init__(self, url):
                self.url = url

            def set_default_timeout(self, _timeout):
                return None

            def set_default_navigation_timeout(self, _timeout):
                return None

        slow_id, fast_id = "workflow:slow", "workflow:fast"
        slow_page = FakePage("https://aistudio.google.com/apps/slow")
        fast_page = FakePage("https://gemini.google.com/app/fast")
        slow_worker, fast_worker = PlaywrightWorker(), PlaywrightWorker()
        slow_worker.name = "PlaywrightWorker:test-slow"
        fast_worker.name = "PlaywrightWorker:test-fast"
        slow_worker.start()
        fast_worker.start()
        self.assertTrue(slow_worker._ready_event.wait(5.0))
        self.assertTrue(fast_worker._ready_event.wait(5.0))
        slow_worker.pages[slow_id] = slow_page
        fast_worker.pages[fast_id] = fast_page
        manager = object.__new__(PlaywrightBrowserManager)
        manager._worker = None
        manager._workers = {slow_id: slow_worker, fast_id: fast_worker}
        manager._workers_lock = threading.RLock()
        manager._session_state_lock = threading.RLock()
        manager._session_heartbeats = {}
        manager._session_targets = {}
        manager._session_active_calls = {}
        manager._session_context = contextvars.ContextVar("parallel_workflow_test", default="default")

        slow_started = threading.Event()
        def send_for(session_id, page, *, delay=0.0):
            def send(_prompt):
                token = manager._session_context.set(session_id)
                try:
                    def operation(worker):
                        self.assertIs(worker.active_page, page)
                        if session_id == slow_id:
                            slow_started.set()
                        time.sleep(delay)
                        return worker.active_page.url

                    return manager._execute(operation, timeout=2.0)
                finally:
                    manager._session_context.reset(token)

            return send

        slow_engine = WorkflowEngine()
        fast_engine = WorkflowEngine()
        slow_engine.send_and_wait_fn = send_for(slow_id, slow_page, delay=0.5)
        fast_engine.send_and_wait_fn = send_for(fast_id, fast_page)
        slow_workflow = Workflow("slow", steps=[WorkflowStep("slow", "slow prompt", delay_after=0)])
        fast_workflow = Workflow("fast", steps=[WorkflowStep("fast", "fast prompt", delay_after=0)])

        try:
            self.assertIsNot(slow_worker, fast_worker)
            slow_engine.start(slow_workflow)
            self.assertTrue(slow_started.wait(2.0))
            fast_engine.start(fast_workflow)
            fast_engine._thread.join(2.0)
            self.assertFalse(fast_engine.is_running, "the fast workflow queued behind the slow workflow")
            self.assertTrue(slow_engine.is_running, "the fast workflow should finish while the slow one is still waiting")
            self.assertEqual(fast_workflow.steps[0].result, fast_page.url)
            slow_engine._thread.join(2.0)
            self.assertFalse(slow_engine.is_running)
            self.assertEqual(slow_workflow.steps[0].result, slow_page.url)
        finally:
            for engine in (slow_engine, fast_engine):
                if engine.is_running:
                    engine.cancel()
                if engine._thread is not None:
                    engine._thread.join(timeout=2.0)
            slow_worker._q.put(None)
            fast_worker._q.put(None)
            slow_worker.join(timeout=5.0)
            fast_worker.join(timeout=5.0)

    def test_managed_gemini_connections_keep_workflow_context_on_worker_thread(self):
        class FakePage:
            def __init__(self, url, context):
                self.url = url
                self.context = context
                self.closed = False

            def is_closed(self):
                return self.closed

            def bring_to_front(self):
                return None

        class FakeBrowser:
            def __init__(self, context):
                self.contexts = [context]

            def is_connected(self):
                return True

        class FakeContext:
            def __init__(self):
                self.pages = []

        session_id = "workflow:Gemini Single Video Test"
        target = "https://gemini.google.com/app/example-chat?pli=1"
        context = FakeContext()
        page = FakePage(target, context)
        context.pages.append(page)
        browser = FakeBrowser(context)
        worker = SimpleNamespace(
            browser=browser,
            contexts=browser.contexts,
            pages={session_id: page},
            active_page=page,
            active_session_id=session_id,
            context=context,
            _connected=True,
            media_page_conflicts={},
            media_session_heartbeats={session_id: time.monotonic()},
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("managed_gemini_session_test", default="default")
        manager._worker = worker
        manager._workers = {"default": worker}
        manager._workers_lock = threading.RLock()
        manager._session_state_lock = threading.RLock()
        manager._session_heartbeats = {}
        manager._session_targets = {}
        manager._session_active_calls = {}
        manager._browser_launch_lock = threading.Lock()
        manager._page_assignment_lock = threading.Lock()
        manager._existing_browser = lambda *args, **kwargs: browser

        def execute_on_worker_thread(fn, timeout=60.0, progress=None):
            result = {}

            def invoke():
                try:
                    result["value"] = fn(worker)
                except BaseException as exc:
                    result["error"] = exc

            thread = threading.Thread(target=invoke)
            thread.start()
            thread.join(timeout=timeout)
            self.assertFalse(thread.is_alive(), "fake Playwright worker did not finish")
            if "error" in result:
                raise result["error"]
            return result.get("value")

        manager._execute = execute_on_worker_thread
        session = PlaywrightBrowserSession(manager, session_id)

        self.assertTrue(session.connect_managed_url(target, browser="Chrome"))
        self.assertIs(worker.pages[session_id], page)
        self.assertFalse(session.media_page_conflict())

        # The generic CDP variant must also use the caller's context instead of
        # looking for a non-existent page under the worker thread's "default".
        self.assertTrue(session.connect_cdp_url(target, create_if_missing=False, browser="Chrome"))
        self.assertIs(worker.pages[session_id], page)

        other_session_id = "workflow:Other Workflow"
        other_page = FakePage(target, context)
        context.pages.append(other_page)
        worker.pages[other_session_id] = other_page
        worker.media_session_heartbeats[other_session_id] = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "already assigned to active workflow session"):
            session.connect_managed_url(target, browser="Chrome")
        self.assertEqual(len(context.pages), 2, "a collision must not create another Gemini tab")

    def test_managed_gemini_connections_detect_cross_worker_chat_collision(self):
        class FakePage:
            def __init__(self, url, context):
                self.url = url
                self.context = context

            def is_closed(self):
                return False

            def bring_to_front(self):
                return None

        class FakeContext:
            def __init__(self):
                self.pages = []

            def new_page(self):
                raise AssertionError("a duplicate Gemini chat tab must not be created")

        class FakeBrowser:
            def __init__(self, context):
                self.contexts = [context]

            def is_connected(self):
                return True

        session_a = "workflow:Gemini A"
        session_b = "workflow:Gemini B"
        target = "https://gemini.google.com/app/shared-chat?pli=1"
        context = FakeContext()
        page = FakePage(target, context)
        context.pages.append(page)
        browser = FakeBrowser(context)
        worker = SimpleNamespace(
            browser=browser,
            pages={},
            active_page=None,
            active_session_id="default",
            context=context,
            _connected=True,
            media_page_conflicts={},
            media_session_heartbeats={},
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("cross_worker_collision_test", default=session_b)
        manager._session_state_lock = threading.RLock()
        manager._browser_launch_lock = threading.Lock()
        manager._session_targets = {session_a: target}
        manager._session_heartbeats = {session_a: 0.0}
        manager._session_active_calls = {session_a: 1}
        manager._page_assignment_lock = threading.Lock()
        manager._worker = worker
        manager._workers = {session_b: worker}
        manager._workers_lock = threading.RLock()

        def execute_on_session_worker(fn, timeout=60.0, progress=None):
            worker.active_session_id = session_b
            worker.active_page = worker.pages.get(session_b)
            return fn(worker)

        manager._execute = execute_on_session_worker
        with self.assertRaisesRegex(RuntimeError, "already assigned to active workflow session"):
            manager.connect_managed_url(target, browser="Chrome")

    def test_ai_studio_workflow_opens_its_own_tab_instead_of_adopting_another_session(self):
        class FakePage:
            def __init__(self, url, context):
                self.url = url
                self.context = context

            def is_closed(self):
                return False

            def bring_to_front(self):
                return None

            def goto(self, url, **_kwargs):
                self.url = url

        class FakeContext:
            def __init__(self):
                self.pages = []

            def new_page(self):
                page = FakePage("about:blank", self)
                self.pages.append(page)
                return page

        session_a, session_b = "workflow:Studio A", "workflow:Studio B"
        context = FakeContext()
        owner_page = FakePage("https://aistudio.google.com/apps/owner", context)
        context.pages.append(owner_page)
        worker = SimpleNamespace(
            active_session_id=session_b,
            active_page=None,
            pages={},
            context=None,
            _connected=False,
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._target_redirects = {}
        manager._session_state_lock = threading.RLock()
        manager._session_targets = {session_a: owner_page.url}
        manager._session_heartbeats = {session_a: time.monotonic()}
        manager._session_active_calls = {}

        result = manager._open_studio_page(
            worker,
            SimpleNamespace(contexts=[context]),
            "https://aistudio.google.com/",
            create=True,
        )

        self.assertTrue(result)
        self.assertIsNot(worker.active_page, owner_page)
        self.assertEqual(len(context.pages), 2)
        self.assertEqual(worker.active_page.url, "https://aistudio.google.com/")

    def test_ai_studio_workflow_rejects_the_same_active_chat_in_another_session(self):
        class FakePage:
            def __init__(self, url, context):
                self.url = url
                self.context = context

            def is_closed(self):
                return False

            def bring_to_front(self):
                return None

        class FakeContext:
            def __init__(self, page):
                self.pages = [page]

            def new_page(self):
                raise AssertionError("a duplicate active Studio chat tab must not be created")

        session_a, session_b = "workflow:Studio A", "workflow:Studio B"
        target = "https://aistudio.google.com/apps/shared-chat?pli=1"
        context = FakeContext(None)
        owner_page = FakePage(target, context)
        context.pages[0] = owner_page
        worker = SimpleNamespace(
            active_session_id=session_b,
            active_page=None,
            pages={},
            context=None,
            _connected=False,
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._target_redirects = {}
        manager._session_state_lock = threading.RLock()
        manager._session_targets = {session_a: target}
        manager._session_heartbeats = {session_a: time.monotonic()}
        manager._session_active_calls = {}
        manager._page_assignment_lock = threading.Lock()
        manager._session_context = contextvars.ContextVar("studio_collision_test", default=session_b)
        manager._connection_errors = {}
        manager.cdp_port = 9222
        manager._existing_browser = lambda *_args, **_kwargs: SimpleNamespace(contexts=[context])
        manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)

        self.assertFalse(manager.connect_cdp(create_if_missing=True, url=target))
        self.assertIn("Google AI Studio chat collision", manager.get_connection_error())
        self.assertEqual(len(context.pages), 1)

    def test_send_prompt_verifies_text_after_fill_timeout_before_one_send(self):
        prompt = "First line\n\nSecond line with Unicode: कालदृष्टि"

        class FakeInput:
            def __init__(self):
                self.value = ""
                self.fill_calls = 0

            def wait_for(self, state=None, timeout=None):
                return None

            def is_enabled(self, timeout=None):
                return True

            def is_editable(self, timeout=None):
                return True

            def fill(self, text, timeout=None):
                self.fill_calls += 1
                self.value = text
                raise TimeoutError("simulated delayed editor acknowledgment")

            def input_value(self, timeout=None):
                raise RuntimeError("contenteditable has no input_value")

            def inner_text(self, timeout=None):
                return self.value.replace("\n\n", "\n\n") + "\n\n"

        class FakeBody:
            def __init__(self, page):
                self.page = page

            def inner_text(self, timeout=None):
                return self.page.body

        class FakePage:
            url = "https://aistudio.google.com/apps/test-project"

            def __init__(self):
                self.body = "Previous completed response"

            def locator(self, selector):
                if selector == "body":
                    return FakeBody(self)
                raise AssertionError(f"Unexpected locator: {selector}")

        class FakeSendButton:
            def __init__(self, page, composer):
                self.page = page
                self.composer = composer
                self.click_calls = 0

            def click(self, timeout=None):
                self.click_calls += 1
                self.page.body += "\n" + self.composer.value
                self.composer.value = ""
                raise TimeoutError("simulated delayed Send acknowledgment after delivery")

        page = FakePage()
        composer = FakeInput()
        send_button = FakeSendButton(page, composer)
        worker = SimpleNamespace(
            active_page=page,
            submission_state={},
            usage_state={},
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("verified_fill_timeout_test", default="test")
        manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)
        manager._visible_chat_input = lambda _page: composer
        manager._visible_send_button = lambda _page, _input: send_button
        manager._inspect_page = lambda _page, baseline_body="", quick=False: {
            "is_generating": False,
            "is_finished": False,
            "status_text": "",
            "turn_header_count": 0,
        }

        result = manager.send_prompt(
            prompt,
            state={"connected": True, "is_ai_studio": True, "chat_ready": True},
        )

        self.assertIn("Prompt submitted via Playwright DOM", result)
        self.assertEqual(composer.fill_calls, 1)
        self.assertEqual(send_button.click_calls, 1)
        self.assertEqual(worker.usage_state["test"]["submitted"], 1)

    def test_chat_input_skips_visible_noneditable_duplicate(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div role="textbox" aria-label="Make changes, ask for anything"
                         contenteditable="false">stale composer</div>
                    <div role="textbox" aria-label="Make changes, ask for anything"
                         contenteditable="plaintext-only"></div>
                ''')
                input_box = PlaywrightBrowserManager._visible_chat_input(page)
                self.assertIsNotNone(input_box)
                self.assertTrue(input_box.is_editable())
                input_box.fill("current prompt")
                self.assertEqual(input_box.inner_text(), "current prompt")
            finally:
                browser.close()

    def test_chat_composer_waits_for_replaced_editor_to_become_editable(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div role="textbox" aria-label="Make changes, ask for anything"
                         contenteditable="false">loading</div>
                    <script>
                      setTimeout(() => {
                        const old = document.querySelector('[role="textbox"]');
                        const live = document.createElement('div');
                        live.setAttribute('role', 'textbox');
                        live.setAttribute('aria-label', 'Make changes, ask for anything');
                        live.setAttribute('contenteditable', 'plaintext-only');
                        old.replaceWith(live);
                      }, 350);
                    </script>
                ''')
                worker = SimpleNamespace(active_page=page)
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("live_composer_retry_test", default="test")
                manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)
                composer = manager._fill_chat_composer(page, "waited prompt", timeout=3.0)
                self.assertEqual(composer.inner_text(), "waited prompt")
            finally:
                browser.close()

    def test_send_prompt_uses_guarded_dom_fallback_when_timed_out_click_did_not_send(self):
        prompt = "The prompt must be sent once, even with a delayed Studio button."

        class FakeInput:
            def __init__(self):
                self.value = ""

            def wait_for(self, state=None, timeout=None):
                return None

            def is_enabled(self, timeout=None):
                return True

            def is_editable(self, timeout=None):
                return True

            def fill(self, text, timeout=None):
                self.value = text

            def input_value(self, timeout=None):
                return self.value

            def inner_text(self, timeout=None):
                return self.value

        class FakeBody:
            def __init__(self, page):
                self.page = page

            def inner_text(self, timeout=None):
                return self.page.body

        class FakePage:
            url = "https://aistudio.google.com/apps/test-project"

            def __init__(self):
                self.body = "Previous completed response"

            def locator(self, selector):
                if selector == "body":
                    return FakeBody(self)
                raise AssertionError(f"Unexpected locator: {selector}")

        class FakeSendButton:
            def __init__(self, page, composer):
                self.page = page
                self.composer = composer
                self.click_calls = 0
                self.fallback_calls = 0

            def click(self, timeout=None):
                self.click_calls += 1
                raise TimeoutError("simulated click did not reach the button")

            def is_visible(self, timeout=None):
                return True

            def is_enabled(self, timeout=None):
                return True

            def evaluate(self, _script, timeout=None):
                self.fallback_calls += 1
                self.page.body += "\n" + self.composer.value
                self.composer.value = ""

        page = FakePage()
        composer = FakeInput()
        send_button = FakeSendButton(page, composer)
        worker = SimpleNamespace(active_page=page, submission_state={}, usage_state={})
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("guarded_send_fallback_test", default="test")
        manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)
        manager._visible_chat_input = lambda _page: composer
        manager._visible_send_button = lambda _page, _input: send_button
        manager._inspect_page = lambda _page, baseline_body="", quick=False: {
            "is_generating": False,
            "is_finished": False,
            "status_text": "",
            "turn_header_count": 0,
        }

        fake_clock = [0.0]

        def monotonic():
            return fake_clock[0]

        def advance(seconds):
            fake_clock[0] += seconds

        with patch("playwright_browser_manager.time.monotonic", side_effect=monotonic), patch(
            "playwright_browser_manager.time.sleep", side_effect=advance
        ):
            result = manager.send_prompt(
                prompt,
                state={"connected": True, "is_ai_studio": True, "chat_ready": True},
            )

        self.assertIn("Prompt submitted", result)
        self.assertEqual(send_button.click_calls, 1)
        self.assertEqual(send_button.fallback_calls, 1)
        self.assertEqual(worker.usage_state["test"]["submitted"], 1)

    def test_publish_matching_does_not_confuse_visit_with_republish(self):
        republish = re.compile(r"^republish(?:\s*&\s*test|\s+and\s+test)?$", re.I)

        self.assertTrue(PlaywrightBrowserManager._control_matches_exact_pattern(self.Control("Republish"), republish))
        self.assertFalse(PlaywrightBrowserManager._control_matches_exact_pattern(self.Control("Visit\nRepublish"), republish))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('<button><mat-icon>refresh</mat-icon>Republish</button>')
                self.assertTrue(
                    PlaywrightBrowserManager._control_matches_exact_pattern(page.locator("button"), republish)
                )
            finally:
                browser.close()

    def test_target_url_compares_project_and_ignores_account_slot(self):
        first = "https://aistudio.google.com/u/0/apps/portfolio?showPreview=true"
        second = "https://aistudio.google.com/u/1/apps/portfolio?showAssistant=true"
        other = "https://aistudio.google.com/u/1/apps/another-project"

        self.assertTrue(PlaywrightBrowserManager._same_ai_studio_app(first, second))
        self.assertFalse(PlaywrightBrowserManager._same_ai_studio_app(first, other))

    def test_usage_detection_ignores_unrelated_remaining_text(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div contenteditable="true" aria-label="Make changes, ask for anything"></div>
                    <p>3 tasks remaining in the workflow</p>
                ''')
                state = PlaywrightBrowserManager._inspect_page(page)
                self.assertEqual(state["usage_text"], "")
                self.assertIsNone(state["usage_remaining"])
            finally:
                browser.close()

    def test_build_chat_detects_accessible_name_only_composer(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <textarea aria-label="Make changes, add new features, ask for anything"></textarea>
                    <button aria-label="Send">arrow_upward</button>
                ''')

                composer = PlaywrightBrowserManager._visible_chat_input(page)
                state = PlaywrightBrowserManager._inspect_page(page)

                self.assertIsNotNone(composer)
                self.assertTrue(state["composer_present"])
                self.assertTrue(state["composer_enabled"])
                self.assertTrue(state["chat_ready"])
            finally:
                browser.close()

    def test_build_chat_reports_environment_variable_dialog_as_composer_blocker(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div role="dialog">
                      <h2>Enter your environment variable to continue</h2>
                      <button>Close</button>
                    </div>
                    <textarea aria-label="Make changes, add new features, ask for anything" disabled></textarea>
                    <button aria-label="Send" disabled>arrow_upward</button>
                ''')

                self.assertIsNone(PlaywrightBrowserManager._visible_chat_input(page))
                state = PlaywrightBrowserManager._inspect_page(page)

                self.assertTrue(state["composer_present"])
                self.assertFalse(state["composer_enabled"])
                self.assertFalse(state["chat_ready"])
                self.assertEqual(state["composer_blocker"], "environment_variables")
            finally:
                browser.close()

    def test_quota_classifier_recognizes_studio_daily_limit_banner(self):
        for message in (
            "Upgrade to continue your flow",
            "You've reached your limit for the day, you can wait for it to reset",
            "Daily usage limit reached",
            "Quota limits exceeded",
            "429 Too Many Requests",
        ):
            with self.subTest(message=message):
                self.assertTrue(is_google_ai_studio_quota_error(message))

        self.assertFalse(is_google_ai_studio_quota_error("The workflow has 3 tasks remaining"))

    def test_dom_error_scan_detects_daily_limit_from_studio_banner(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div role="alert">
                      <h2>Upgrade to continue your flow</h2>
                      <p>You've reached your limit for the day, you can wait for it to reset.</p>
                    </div>
                ''')
                worker = SimpleNamespace(active_page=page)
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("daily_quota_scan_test", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)

                errors = manager.detect_errors("previous response")
                self.assertTrue(errors)
                self.assertTrue(any(is_google_ai_studio_quota_error(error) for error in errors))
            finally:
                browser.close()

    def test_latest_ai_studio_turn_controls_generation_and_completion(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div class="turn-header" role="heading">Gemini 3.8 Flash Ran for 1m 6s</div>
                    <div class="turn-header" role="heading">Gemini 3.1 Flash Lite Working</div>
                    <div class="input-container">
                      <textarea placeholder="Make changes, ask for anything"></textarea>
                      <button aria-label="Stop generating">stop_circle</button>
                    </div>
                ''')

                state = PlaywrightBrowserManager._inspect_page(page)
                self.assertEqual(state["turn_header_count"], 2)
                self.assertEqual(state["status_text"], "Gemini 3.1 Flash Lite Working")
                self.assertTrue(state["is_generating"])
                self.assertFalse(state["is_finished"])
                self.assertTrue(state["has_stop_btn"])
                self.assertFalse(state["has_send_btn"])

                fast_state = PlaywrightBrowserManager._inspect_generation_state(page)
                self.assertEqual(fast_state["status_text"], "Gemini 3.1 Flash Lite Working")
                self.assertTrue(fast_state["is_generating"])
                self.assertTrue(fast_state["has_stop_btn"])

                baseline = {
                    "baseline_status": "Gemini 3.8 Flash Ran for 1m 6s",
                    "baseline_turn_count": 1,
                }
                # A submitted prompt changes the body, but that alone is not
                # evidence that the model's response has completed.
                self.assertFalse(PlaywrightBrowserManager._has_new_finished_response(state, baseline))

                finished = dict(state)
                finished.update({
                    "is_generating": False,
                    "is_finished": True,
                    "has_stop_btn": False,
                    "has_send_btn": True,
                    "status_text": "Gemini 3.1 Flash Lite Ran for 22s",
                })
                self.assertTrue(PlaywrightBrowserManager._has_new_finished_response(finished, baseline))
            finally:
                browser.close()

    def test_disabled_empty_composer_send_control_confirms_finished_response(self):
        """Studio disables Send after a completed turn when the composer is empty."""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div class="turn-header" role="heading">Gemini 4 Hydrogen • Ran for 36m 9s</div>
                    <div class="input-container">
                      <textarea placeholder="Make changes, ask for anything"></textarea>
                      <button aria-label="Send" disabled><span>arrow_upward</span></button>
                    </div>
                    <button aria-label="Copy response">Copy</button>
                    <button aria-label="Good response">Like</button>
                    <button aria-label="Bad response">Dislike</button>
                ''')

                state = PlaywrightBrowserManager._inspect_page(page)
                fast_state = PlaywrightBrowserManager._inspect_generation_state(page)
                baseline = {
                    "baseline_status": "Gemini 4 Hydrogen • Ran for 12s",
                    "baseline_turn_count": 4,
                }

                self.assertTrue(state["is_finished"])
                self.assertTrue(state["has_send_btn"])
                self.assertTrue(fast_state["is_finished"])
                self.assertTrue(fast_state["has_send_btn"])
                self.assertFalse(fast_state["has_stop_btn"])
                self.assertTrue(PlaywrightBrowserManager._has_new_finished_response(fast_state, baseline))
                # A disabled Send is a completion/readiness signal only; it must
                # never be returned to send_prompt as a clickable submission target.
                self.assertIsNone(
                    PlaywrightBrowserManager._visible_send_button(page, page.locator("textarea"))
                )
            finally:
                browser.close()

    def test_finished_turn_does_not_require_composer_dom_to_be_detected(self):
        # The live Build page can expose the turn header while the composer is
        # inside a shadow root, so the fast DOM probe may have no Send control.
        finished = {
            "status_text": "Gemini 4 Hydrogen Ran for 57s",
            "turn_header_count": 11,
            "is_generating": False,
            "is_finished": True,
            "has_send_btn": False,
            "has_stop_btn": False,
        }
        baseline = {
            "baseline_status": "Gemini 4 Hydrogen Ran for 2m 45s",
            "baseline_turn_count": 10,
        }
        self.assertTrue(PlaywrightBrowserManager._has_new_finished_response(finished, baseline))

        # A prior completed response is still not enough to advance.
        stale = dict(finished, status_text=baseline["baseline_status"], turn_header_count=10)
        self.assertFalse(PlaywrightBrowserManager._has_new_finished_response(stale, baseline))

        # A live Stop control always blocks advancement, even if the status text
        # briefly reports the previous response as complete during a rerender.
        active = dict(finished, has_stop_btn=True)
        self.assertFalse(PlaywrightBrowserManager._has_new_finished_response(active, baseline))

    def test_canceled_turn_and_task_timeout_are_detected_as_terminal(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div class="turn-header" role="heading">Gemini 3.8 Flash • Canceled</div>
                    <div class="input-container">
                      <textarea placeholder="Make changes, add new features, ask for anything"></textarea>
                      <button aria-label="Send" onclick="window.sent = true">arrow_upward</button>
                    </div>
                    <div role="alert">The task timed out.</div>
                ''')

                state = PlaywrightBrowserManager._inspect_page(page)
                self.assertTrue(state["is_cancelled"])
                self.assertFalse(state["is_generating"])
                self.assertFalse(state["is_finished"])

                fast_state = PlaywrightBrowserManager._inspect_generation_state(page)
                self.assertTrue(fast_state["is_cancelled"])
                self.assertFalse(fast_state["is_generating"])

                worker = SimpleNamespace(active_page=page)
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("canceled_turn_error_test", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)
                errors = manager.detect_errors("previous response")
                self.assertTrue(any("task timed out" in error.casefold() for error in errors))
            finally:
                browser.close()

    def test_wait_stops_promptly_when_new_studio_turn_is_canceled(self):
        worker = SimpleNamespace(submission_state={
            "portfolio": {
                "started_at": 100.0,
                "baseline_body": "previous response",
                "baseline_status": "Gemini 3.8 Flash Ran for 20s",
                "baseline_turn_count": 4,
            },
        })
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("canceled_turn_wait_test", default="portfolio")
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.is_connected = lambda: True
        manager.detect_errors = lambda _baseline="": []
        manager.is_generating = lambda: {
            "is_generating": False,
            "is_finished": False,
            "is_cancelled": True,
            "status_text": "Gemini 3.8 Flash • Canceled",
            "turn_header_count": 5,
            "has_send_btn": True,
            "has_stop_btn": False,
        }
        statuses = []

        with patch("playwright_browser_manager.time.sleep", return_value=None):
            result = manager.wait_for_completion(
                timeout_s=2700.0,
                status_callback=lambda status, message: statuses.append((status, message)),
            )

        self.assertIn("was canceled", result)
        self.assertIn("prompt was not resent", result)
        self.assertIn("remains pending", result)
        self.assertNotIn("2700", result)
        self.assertEqual(statuses[-1][0], "error")

    def test_changed_prompt_alone_never_advances_to_the_next_step(self):
        now = [100.0]
        worker = SimpleNamespace(submission_state={
            "portfolio": {
                "started_at": now[0],
                "baseline_body": "old conversation",
                "baseline_status": "Gemini 3.8 Flash Ran for 1m 6s",
                "baseline_turn_count": 4,
            },
        })
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("unfinished_response_test", default="portfolio")
        manager.is_connected = lambda: True
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.detect_errors = lambda _baseline="": []
        manager.is_generating = lambda: {
            # This mirrors the bug: the user prompt made the body change, but
            # Studio has not reported a new finished assistant turn.
            "is_generating": False,
            "is_finished": True,
            "status_text": "Gemini 3.8 Flash Ran for 1m 6s",
            "turn_header_count": 4,
            "chat_changed": True,
            "has_send_btn": True,
            "has_stop_btn": False,
        }

        def advance_clock(seconds):
            now[0] += seconds

        with patch("playwright_browser_manager.time.time", side_effect=lambda: now[0]):
            with patch("playwright_browser_manager.time.sleep", side_effect=advance_clock):
                result = manager.wait_for_completion(timeout_s=12.0)

        self.assertEqual(result, "timeout")

    def test_long_studio_response_can_complete_after_old_15_minute_limit(self):
        now = [100.0]
        worker = SimpleNamespace(
            submission_state={
                "portfolio": {
                    "started_at": now[0],
                    "baseline_body": "previous response",
                    "baseline_status": "Gemini Flash Ran for 4s",
                    "baseline_turn_count": 4,
                },
            },
            active_page=object(),
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("long_response_test", default="portfolio")
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.detect_errors = lambda _baseline="": []
        manager._auto_click_proceed = lambda *_args: False
        manager.is_generating = lambda: {
            "is_generating": now[0] - 100.0 < 905.0,
            "is_finished": now[0] - 100.0 >= 905.0,
            "status_text": (
                "Gemini Flash Latest Working"
                if now[0] - 100.0 < 905.0
                else "Gemini Flash Latest Ran for 17m 26s"
            ),
            "turn_header_count": 5,
            "has_send_btn": now[0] - 100.0 >= 905.0,
            "has_stop_btn": now[0] - 100.0 < 905.0,
        }

        def advance_clock(seconds):
            now[0] += seconds

        with patch("playwright_browser_manager.time.time", side_effect=lambda: now[0]):
            with patch("playwright_browser_manager.time.sleep", side_effect=advance_clock):
                result = manager.wait_for_completion(timeout_s=2700.0)

        self.assertEqual(result, "done")
        self.assertGreaterEqual(now[0] - 100.0, 905.0)

    def test_browser_manager_has_no_force_terminate_fallback(self):
        source = Path(__file__).with_name("playwright_browser_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("taskkill", source.casefold())
        self.assertNotIn("kill_chrome_processes", source)

    def test_managed_chrome_uses_a_non_default_profile_for_cdp(self):
        source = Path(__file__).with_name("playwright_browser_manager.py").read_text(encoding="utf-8")
        profiles = {name: profile for name, _, profile in PlaywrightBrowserManager._managed_profiles()}
        self.assertEqual(profiles["Chrome"], Path.home() / ".ai_studio_chrome_profile")
        self.assertIn("--user-data-dir={profile_dir}", source)
        self.assertIn("Chrome 136+ ignores remote-debugging flags for the default user-data", source)

    def test_passive_cdp_detection_does_not_create_or_navigate_a_tab(self):
        class Context:
            pages = []

            def new_page(self):
                raise AssertionError("passive detection must not create a tab")

        context = Context()
        browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
        worker = SimpleNamespace(
            browser=browser, context=None, active_page=None, pages={},
            active_session_id="portfolio", _connected=False,
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager.cdp_port = 9222
        manager._session_context = contextvars.ContextVar("passive_cdp_test", default="portfolio")
        manager._page_assignment_lock = threading.Lock()
        manager._session_state_lock = threading.RLock()
        manager._session_heartbeats = {}
        manager._session_targets = {}
        manager._session_active_calls = {}
        manager._connection_errors = {}
        manager._execute = lambda fn, timeout=60.0: fn(worker)

        self.assertFalse(manager.connect_cdp(create_if_missing=False))
        self.assertEqual(worker.pages, {})

    def test_passive_cdp_detection_adopts_existing_studio_tab(self):
        class Page:
            url = "https://aistudio.google.com/u/0/apps/portfolio"

            @staticmethod
            def is_closed():
                return False

        page = Page()
        context = SimpleNamespace(pages=[page])
        page.context = context
        browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
        worker = SimpleNamespace(
            browser=browser, context=None, active_page=None, pages={},
            active_session_id="portfolio", _connected=False,
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager.cdp_port = 9222
        manager._session_context = contextvars.ContextVar("adopt_cdp_test", default="portfolio")
        manager._page_assignment_lock = threading.Lock()
        manager._session_state_lock = threading.RLock()
        manager._session_heartbeats = {}
        manager._session_targets = {}
        manager._session_active_calls = {}
        manager._connection_errors = {}
        manager._execute = lambda fn, timeout=60.0: fn(worker)

        self.assertTrue(manager.connect_cdp(create_if_missing=False))
        self.assertIs(worker.pages["portfolio"], page)
        self.assertIs(worker.active_page, page)

    def test_busy_playwright_queue_preserves_a_known_session(self):
        class Worker:
            pages = {"portfolio": object()}

            @staticmethod
            def is_alive():
                return True

        manager = object.__new__(PlaywrightBrowserManager)
        manager._worker = Worker()
        manager._workers = {"portfolio": manager._worker}
        manager._workers_lock = threading.RLock()
        manager._session_context = contextvars.ContextVar("busy_connection_test", default="portfolio")

        def busy_execute(_fn, timeout=60.0):
            raise TimeoutError(f"queued past {timeout}s")

        manager._execute = busy_execute
        self.assertTrue(manager.is_connected())

    def test_wait_does_not_advance_when_submission_state_read_times_out(self):
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("submission_timeout_test", default="portfolio")
        manager.is_connected = lambda: True
        manager._execute = lambda _fn, timeout=60.0: (_ for _ in ()).throw(TimeoutError("worker busy"))
        statuses = []

        result = manager.wait_for_completion(status_callback=lambda status, message: statuses.append((status, message)))

        self.assertTrue(result.startswith("error:"))
        self.assertIn("after retries", result)
        self.assertEqual(statuses[-1][0], "error")

    def test_timed_out_queued_browser_check_is_discarded(self):
        worker = PlaywrightWorker()
        worker._ready_event.set()
        worker.is_alive = lambda: True

        with self.assertRaisesRegex(TimeoutError, "pending check was discarded"):
            worker.execute(lambda _worker: self.fail("a timed-out queued check must not run"), timeout=0)

        _fn, future = worker._q.get_nowait()
        self.assertTrue(future["cancelled"])

    def test_temporary_browser_status_timeout_keeps_tracking_same_submission(self):
        now = [100.0]
        worker = SimpleNamespace(submission_state={
            "portfolio": {
                "started_at": now[0],
                "baseline_status": "Gemini Flash Ran for 1m",
                "baseline_turn_count": 3,
                "baseline_body": "previous response",
            },
        })
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar(
            "transient_status_timeout_test", default="portfolio"
        )
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.is_connected = lambda: True
        manager.detect_errors = lambda _baseline="": []
        manager._auto_click_proceed = lambda *_args: False
        states = [
            TimeoutError("worker queue stayed busy"),
            {
                "is_generating": True, "is_finished": False,
                "status_text": "Gemini Flash Working", "turn_header_count": 4,
                "has_send_btn": False, "has_stop_btn": True,
            },
            {
                "is_generating": False, "is_finished": True,
                "status_text": "Gemini Flash Ran for 12s", "turn_header_count": 4,
                "has_send_btn": True, "has_stop_btn": False,
            },
            {
                "is_generating": False, "is_finished": True,
                "status_text": "Gemini Flash Ran for 12s", "turn_header_count": 4,
                "has_send_btn": True, "has_stop_btn": False,
            },
        ]

        def get_state():
            value = states.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        manager.is_generating = get_state
        statuses = []

        def advance_clock(_seconds):
            now[0] += 6.0

        with patch("playwright_browser_manager.time.time", side_effect=lambda: now[0]), \
             patch("playwright_browser_manager.time.sleep", side_effect=advance_clock):
            result = manager.wait_for_completion(
                timeout_s=60.0,
                status_callback=lambda status, message: statuses.append((status, message)),
            )

        self.assertEqual(result, "done")
        self.assertTrue(any("no prompt was resent" in message for _, message in statuses))

    def test_completion_wait_reattaches_to_existing_tab_without_relaunching(self):
        class Session:
            def __init__(self):
                self.connected = False
                self.attach_args = None
                self.wait_args = None

            def is_connected(self):
                return self.connected

            def connect_cdp(self, **kwargs):
                self.attach_args = kwargs
                self.connected = True
                return True

            def wait_for_completion(self, **kwargs):
                self.wait_args = kwargs
                return "done"

        session = Session()
        bridge = EditorBridge(editor="google_ai_studio", browser_session_id="portfolio-test")
        bridge.configured_browser_url = "https://aistudio.google.com/u/0/apps/portfolio"
        with patch("editor_bridge.get_playwright_manager", return_value=session):
            result = bridge._wait_for_google_ai_studio_completion()

        self.assertEqual(result, "done")
        self.assertEqual(session.attach_args, {"create_if_missing": False, "url": bridge.configured_browser_url})
        self.assertEqual(session.wait_args["timeout_s"], 2700)

    def test_chat_status_preserves_browser_attachment_when_optional_dom_read_fails(self):
        worker = SimpleNamespace(
            active_page=SimpleNamespace(url="https://aistudio.google.com/u/0/apps/portfolio"),
            submission_state={},
            usage_state={},
        )
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("partial_status_test", default="portfolio")
        manager._target_redirects = {}
        manager.is_connected = lambda: True
        manager._execute = lambda fn, timeout=60.0: fn(worker)

        def unavailable_inspection(page, baseline=""):
            raise TimeoutError("temporary Studio DOM delay")

        manager._inspect_page = unavailable_inspection
        state = manager.get_chat_status()

        self.assertTrue(state["connected"])
        self.assertTrue(state["is_ai_studio"])
        self.assertFalse(state["chat_ready"])

    def test_quota_fallback_only_moves_from_stronger_to_lower_models(self):
        models = [
            "Gemini 2.5 Flash Lite",
            "Gemini 3.8 Flash",
            "Gemini 2.5 Pro",
            "Gemini 3.7 Flash",
        ]

        self.assertEqual(
            PlaywrightBrowserManager._next_lower_model_name(models, "Gemini 2.5 Pro"),
            "Gemini 3.8 Flash",
        )
        self.assertEqual(
            PlaywrightBrowserManager._next_lower_model_name(models, "Gemini 3.8 Flash"),
            "Gemini 3.7 Flash",
        )
        self.assertEqual(
            PlaywrightBrowserManager._next_lower_model_name(models, "Gemini 2.5 Flash Lite"),
            None,
        )
        self.assertEqual(
            PlaywrightBrowserManager._next_lower_model_name(
                ["Gemini Flash Latest", "Gemini 3.8 Flash", "Gemini 3.7 Flash", "Gemini 2.5 Flash Lite"],
                "Gemini Flash Latest",
            ),
            "Gemini 3.7 Flash",
        )
        self.assertEqual(
            PlaywrightBrowserManager._next_lower_model_name(
                ["Gemini Pro Latest", "Gemini 2.5 Pro", "Gemini 2.0 Flash"],
                "Gemini Pro Latest",
            ),
            "Gemini 2.0 Flash",
        )

    def test_model_picker_can_switch_from_flash_to_flash_lite_button_option(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <button id="model" role="combobox" aria-label="Model" aria-expanded="false"
                            onclick="document.querySelector('.cdk-overlay-pane').hidden = false; this.setAttribute('aria-expanded', 'true')">Gemini 3.8 Flash</button>
                    <div class="cdk-overlay-pane" hidden>
                      <button aria-selected="true" onclick="selectModel(this)">Gemini 3.8 Flash</button>
                      <button aria-selected="false" onclick="selectModel(this)">Gemini 3.1 Flash Lite</button>
                    </div>
                    <script>
                      function selectModel(option) {
                        document.querySelectorAll('.cdk-overlay-pane button').forEach(item => item.setAttribute('aria-selected', 'false'));
                        option.setAttribute('aria-selected', 'true');
                        document.getElementById('model').innerText = option.innerText;
                        document.getElementById('model').setAttribute('aria-expanded', 'false');
                        document.querySelector('.cdk-overlay-pane').hidden = true;
                      }
                    </script>
                ''')
                worker = SimpleNamespace(active_page=page, usage_state={})
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("flash_lite_rotation_test", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)

                self.assertTrue(manager.rotate_model())
                self.assertEqual(page.locator("#model").inner_text(), "Gemini 3.1 Flash Lite")
                self.assertEqual(worker.usage_state["portfolio"]["last_model"], "gemini 3.1 flash lite")
            finally:
                browser.close()

    def test_model_picker_timeout_waits_for_delayed_effect_before_retrying(self):
        class DelayedControl:
            def __init__(self):
                self.click_calls = 0
                self.dom_click_calls = 0
                self.effect_at = None

            def click(self, timeout=None):
                self.click_calls += 1
                self.effect_at = time.monotonic() + 0.12
                raise TimeoutError("simulated slow click acknowledgment")

            def is_visible(self, timeout=None):
                return True

            def is_enabled(self, timeout=None):
                return True

            def evaluate(self, _script, timeout=None):
                self.dom_click_calls += 1

        control = DelayedControl()
        effect = lambda: control.effect_at is not None and time.monotonic() >= control.effect_at

        self.assertTrue(
            PlaywrightBrowserManager._click_and_verify_control(
                control,
                effect,
                click_timeout_ms=100,
                settle_timeout_s=0.5,
                fallback_timeout_s=0.5,
            )
        )
        self.assertEqual(control.click_calls, 1)
        self.assertEqual(control.dom_click_calls, 0)

    def test_model_picker_timeout_uses_one_verified_dom_fallback(self):
        class FallbackControl:
            def __init__(self):
                self.click_calls = 0
                self.dom_click_calls = 0
                self.changed = False

            def click(self, timeout=None):
                self.click_calls += 1
                raise TimeoutError("simulated blocked actionability wait")

            def is_visible(self, timeout=None):
                return True

            def is_enabled(self, timeout=None):
                return True

            def evaluate(self, _script, timeout=None):
                self.dom_click_calls += 1
                self.changed = True

        control = FallbackControl()
        self.assertTrue(
            PlaywrightBrowserManager._click_and_verify_control(
                control,
                lambda: control.changed,
                click_timeout_ms=100,
                settle_timeout_s=0.1,
                fallback_timeout_s=0.3,
            )
        )
        self.assertEqual(control.click_calls, 1)
        self.assertEqual(control.dom_click_calls, 1)

    def test_quota_rotation_failure_explains_that_prompt_was_not_retried(self):
        worker = SimpleNamespace(submission_state={
            "portfolio": {"baseline_body": "old conversation"},
        })
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("quota_rotation_failure_test", default="portfolio")
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.is_connected = lambda: True
        manager.detect_errors = lambda _baseline="": ["Quota limits exceeded"]
        manager.rotate_model = lambda: False
        statuses = []

        result = manager.wait_for_completion(status_callback=lambda status, message: statuses.append((status, message)))

        self.assertIn("could not select and verify a lower Gemini model", result)
        self.assertIn("prompt was not retried", result)
        self.assertEqual(statuses[-1][0], "error")

    def test_quota_detection_switches_model_and_requests_same_step_retry(self):
        worker = SimpleNamespace(submission_state={
            "portfolio": {"baseline_body": "old conversation"},
        })
        manager = object.__new__(PlaywrightBrowserManager)
        manager._session_context = contextvars.ContextVar("quota_rotation_success_test", default="portfolio")
        manager._execute = lambda fn, timeout=60.0: fn(worker)
        manager.is_connected = lambda: True
        manager.detect_errors = lambda _baseline="": ["Quota limits exceeded"]
        manager.rotate_model = lambda: True
        manager.get_chat_status = lambda: {"model": "Gemini 3.7 Flash"}
        statuses = []

        result = manager.wait_for_completion(status_callback=lambda status, message: statuses.append((status, message)))

        self.assertEqual(result, "retry_with_new_model")
        self.assertTrue(any("switched to Gemini 3.7 Flash" in message for _, message in statuses))

    def test_rotate_model_selects_lower_model_from_latest_alias(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <button id="model" role="combobox" aria-label="Model" aria-expanded="false"
                            onclick="document.getElementById('options').hidden = false; this.setAttribute('aria-expanded', 'true')">Gemini Flash Latest</button>
                    <div id="options" hidden>
                      <div role="option" aria-selected="true" onclick="selectModel(this)">Gemini Flash Latest</div>
                      <div role="option" aria-selected="false" onclick="selectModel(this)">Gemini 3.8 Flash</div>
                      <div role="option" aria-selected="false" onclick="selectModel(this)">Gemini 3.7 Flash</div>
                    </div>
                    <script>
                      function selectModel(option) {
                        document.querySelectorAll('[role="option"]').forEach(item => item.setAttribute('aria-selected', 'false'));
                        option.setAttribute('aria-selected', 'true');
                        document.getElementById('model').innerText = option.innerText;
                        document.getElementById('model').setAttribute('aria-expanded', 'false');
                      }
                    </script>
                ''')
                worker = SimpleNamespace(active_page=page, usage_state={})
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("latest_alias_rotation_test", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)

                self.assertTrue(manager.rotate_model())
                self.assertEqual(page.locator("#model").inner_text(), "Gemini 3.7 Flash")
                self.assertEqual(worker.usage_state["portfolio"]["last_model"].casefold(), "gemini 3.7 flash")
            finally:
                browser.close()

    def test_chat_input_and_send_control_are_scoped_and_unicode_safe(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content("""
                    <textarea aria-label="Project name"></textarea>
                    <section id="chat">
                      <div class="input-container">
                        <textarea placeholder="Make changes, add new features, ask for anything"></textarea>
                        <button aria-label="Insert files">add_circle</button>
                        <button>Build keyboard_arrow_down</button>
                        <button aria-label="Speech to text">mic</button>
                        <button aria-label="Send" onclick="window.sent = true">arrow_upward_alt</button>
                      </div>
                    </section>
                    <button aria-label="Send" onclick="window.wrongSent = true">Unrelated</button>
                """)
                # Studio project pages can render hundreds of unrelated controls.
                # Status inspection must stay scoped to the prompt composer.
                page.evaluate("""() => {
                  const host = document.createElement('div');
                  host.innerHTML = Array.from({length: 140}, (_, i) => `<button>Unrelated ${i}</button>`).join('');
                  document.body.appendChild(host);
                }""")
                inspect_started = time.monotonic()

                editor = PlaywrightBrowserManager._visible_chat_input(page)
                self.assertIsNotNone(editor)
                prompt = "नमस्ते 日本語 مرحبا\nKeep all scripts unchanged."
                editor.fill(prompt)
                actual = editor.evaluate("el => el.matches('textarea, input') ? el.value : el.innerText")
                self.assertEqual(actual, prompt)

                send_button = PlaywrightBrowserManager._visible_send_button(page, editor)
                self.assertIsNotNone(send_button)
                self.assertTrue(PlaywrightBrowserManager._has_visible_send_button(page, editor))
                state = PlaywrightBrowserManager._inspect_page(page)
                self.assertLess(time.monotonic() - inspect_started, 6.0)
                self.assertTrue(state["chat_ready"])
                self.assertTrue(state["has_send_btn"])
                send_button.click()
                self.assertTrue(page.evaluate("window.sent === true"))
                self.assertFalse(page.evaluate("window.wrongSent === true"))
            finally:
                browser.close()

    def test_send_prompt_fills_and_verifies_the_live_composer(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <section class="input-container">
                      <textarea placeholder="Make changes, ask for anything"></textarea>
                      <button aria-label="Insert files">add_circle</button>
                      <button>Build keyboard_arrow_down</button>
                      <button aria-label="Speech to text">mic</button>
                      <button aria-label="Send" onclick="
                        const input = document.querySelector('textarea');
                        const response = document.createElement('p');
                        response.innerText = input.value;
                        document.body.appendChild(response);
                        input.value = '';
                        window.sent = true;
                      ">
                        arrow_upward_alt
                      </button>
                    </section>
                ''')
                class AIStudioPage:
                    url = "https://aistudio.google.com/u/1/apps/portfolio"

                    def __init__(self, wrapped_page):
                        self._page = wrapped_page

                    def __getattr__(self, name):
                        return getattr(self._page, name)

                worker = SimpleNamespace(
                    active_page=AIStudioPage(page),
                    submission_state={},
                    usage_state={},
                )
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("test_session", default="portfolio")
                manager._target_redirects = {}
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)

                prompt = "नमस्ते 日本語 مرحبا\nKeep all scripts unchanged."
                result = manager.send_prompt(prompt)

                self.assertIn("Prompt submitted", result)
                self.assertTrue(page.evaluate("window.sent === true"))
                self.assertEqual(worker.usage_state["portfolio"]["submitted"], 1)
                self.assertEqual(worker.submission_state["portfolio"]["prompt_length"], len(prompt))
            finally:
                browser.close()

    def test_stale_quota_banner_does_not_make_an_unsent_prompt_look_accepted(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <div role="alert">Quota exceeded. Please try again later.</div>
                    <section data-testid="prompt-composer">
                      <div contenteditable="true" role="textbox"
                           aria-label="Make changes, ask for anything"></div>
                      <button aria-label="Send"><mat-icon>arrow_upward</mat-icon></button>
                    </section>
                ''')

                class AIStudioPage:
                    url = "https://aistudio.google.com/u/1/apps/portfolio"

                    def __init__(self, wrapped_page):
                        self._page = wrapped_page

                    def __getattr__(self, name):
                        return getattr(self._page, name)

                worker = SimpleNamespace(
                    active_page=AIStudioPage(page),
                    submission_state={},
                    usage_state={},
                )
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("test_session", default="portfolio")
                manager._target_redirects = {}
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0, progress=None: fn(worker)

                with self.assertRaisesRegex(RuntimeError, "did not confirm the prompt submission"):
                    manager.send_prompt("Do not send this prompt.")
                self.assertNotIn("portfolio", worker.usage_state)
                self.assertNotIn("portfolio", worker.submission_state)
            finally:
                browser.close()

    def test_stop_generation_clicks_the_studio_stop_control_only(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content('''
                    <button aria-label="Stop recording" onclick="window.wrongStop = true">Stop</button>
                    <button aria-label="Stop generating" onclick="window.generationStopped = true">Stop</button>
                ''')
                worker = SimpleNamespace(active_page=page)
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("test_session", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)

                self.assertTrue(manager.stop_generation())
                self.assertTrue(page.evaluate("window.generationStopped === true"))
                self.assertFalse(page.evaluate("window.wrongStop === true"))
            finally:
                browser.close()

    def test_auto_proceed_is_scoped_to_the_app_builder_plan(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                worker = SimpleNamespace(active_page=page)
                manager = object.__new__(PlaywrightBrowserManager)
                manager._session_context = contextvars.ContextVar("test_session", default="portfolio")
                manager.is_connected = lambda: True
                manager._execute = lambda fn, timeout=60.0: fn(worker)

                page.set_content('''
                    <p>Gemini API spend cap has been set for Default Gemini Project.</p>
                    <button onclick="window.billingContinued = true">Continue</button>
                ''')
                self.assertFalse(manager.continue_pending_plan())
                self.assertFalse(page.evaluate("window.billingContinued === true"))

                page.set_content('''
                    <p>Here's a plan to build your app</p>
                    <button onclick="window.planProceeded = true">Proceed</button>
                    <button onclick="window.planRejected = true">Reject</button>
                ''')
                self.assertTrue(manager.continue_pending_plan())
                self.assertTrue(page.evaluate("window.planProceeded === true"))
                self.assertFalse(page.evaluate("window.planRejected === true"))
            finally:
                browser.close()

    def test_workflow_done_callback_observes_stopped_engine(self):
        engine = WorkflowEngine()
        workflow = Workflow("Stop callback", steps=[WorkflowStep("one", "prompt", delay_after=0)])
        entered_send = threading.Event()
        release_send = threading.Event()
        observed = []

        def send_and_wait(_prompt):
            entered_send.set()
            release_send.wait(timeout=2)
            return "done"

        engine.send_and_wait_fn = send_and_wait
        engine.on_workflow_done = lambda _workflow, status: observed.append((engine.is_running, status))
        engine.start(workflow)
        self.assertTrue(entered_send.wait(timeout=2))
        engine.cancel()
        release_send.set()
        engine._thread.join(timeout=3)

        self.assertFalse(engine.is_running)
        self.assertEqual(observed, [(False, "cancelled")])
        self.assertEqual(workflow.steps[0].status, "skipped")

    def test_workflow_json_round_trips_non_latin_prompts(self):
        prompt = "नेपाली, 日本語, العربية"
        workflow = Workflow("Unicode", steps=[WorkflowStep("Prompt", prompt)])
        encoded = json.dumps(workflow.to_dict(), ensure_ascii=False)
        restored = Workflow.from_dict(json.loads(encoded))
        self.assertEqual(restored.steps[0].prompt, prompt)

    def test_gui_source_has_no_replacement_or_c1_characters(self):
        source = Path(__file__).with_name("auto_prompt_gui.py").read_text(encoding="utf-8")
        self.assertNotIn("\ufffd", source)
        self.assertFalse(any(0x80 <= ord(char) <= 0x9f for char in source))
        self.assertIn("[Quota & Timeout Fix]", source)


if __name__ == "__main__":
    unittest.main()
