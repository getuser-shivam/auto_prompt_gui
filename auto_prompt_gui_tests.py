import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from auto_prompt_gui import AutoPromptGUI
from editor_bridge import EditorBridge


class ValueVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class WorkflowProjectMappingTests(unittest.TestCase):
    def make_runner(self, project_path, *, is_running=False, editor="antigravity"):
        runner = AutoPromptGUI.__new__(AutoPromptGUI)
        workflow = SimpleNamespace(name="Mapped workflow", variables={})
        bridge = SimpleNamespace(project_path=Path.cwd())
        legacy_bridge = SimpleNamespace(project_path=Path.cwd())
        runner._active_workflow = workflow
        runner._workflow_target_settings = {workflow.name: {}}
        runner.engines = {workflow.name: SimpleNamespace(is_running=is_running)}
        runner._project_var = ValueVar(project_path)
        runner.bridge = legacy_bridge
        runner._get_selected_editor_key = lambda: editor
        runner._get_bridge = lambda _name=None: bridge
        runner._save_settings = lambda: True
        runner._github_lookup_generation = 0
        runner._github_url_var = ValueVar("old remote")
        runner._update_ui_state = lambda: None
        runner._refresh_github_remote_url = lambda: setattr(runner, "remote_lookup_requested", True)
        runner.remote_lookup_requested = False
        return runner, workflow, bridge, legacy_bridge

    def test_editing_project_updates_saved_target_bridge_variables_and_remote_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            runner, workflow, bridge, legacy_bridge = self.make_runner(directory)

            runner._on_project_path_change()

            expected = Path(directory).resolve()
            self.assertEqual(runner._workflow_target_settings[workflow.name]["project_path"], directory)
            self.assertEqual(bridge.project_path, expected)
            self.assertEqual(legacy_bridge.project_path, expected)
            self.assertEqual(workflow.variables["project_path"], directory)
            self.assertEqual(runner._github_url_var.get(), "")
            self.assertTrue(runner.remote_lookup_requested)

    def test_edit_while_running_keeps_current_bridge_target_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            runner, workflow, bridge, legacy_bridge = self.make_runner(directory, is_running=True)
            original_bridge_path = bridge.project_path
            original_legacy_path = legacy_bridge.project_path

            runner._on_project_path_change()

            self.assertEqual(runner._workflow_target_settings[workflow.name]["project_path"], directory)
            self.assertEqual(bridge.project_path, original_bridge_path)
            self.assertEqual(legacy_bridge.project_path, original_legacy_path)
            self.assertNotIn("project_path", workflow.variables)

    def test_workflow_start_binds_the_workflow_specific_bridge_to_selected_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            runner, workflow, bridge, legacy_bridge = self.make_runner(directory)
            bridge.project_path = Path(directory) / "stale-target"
            legacy_bridge.project_path = Path(directory) / "legacy-target"

            runner._bind_workflow_project_target(
                bridge, workflow, "antigravity", Path(directory)
            )

            expected = Path(directory).resolve()
            self.assertEqual(bridge.project_path, expected)
            self.assertEqual(workflow.variables["project_path"], str(expected))
            self.assertEqual(legacy_bridge.project_path, Path(directory) / "legacy-target")

    def test_antigravity_workflow_sends_authored_steps_without_project_context_wrapper(self):
        runner = AutoPromptGUI.__new__(AutoPromptGUI)
        runner._context_agent_var = ValueVar(True)
        runner._log_entries = []
        runner._log = lambda message, status: runner._log_entries.append((message, status))
        bridge = SimpleNamespace(use_autopilot_context=True)

        runner._configure_workflow_context(bridge, "antigravity")

        self.assertFalse(bridge.use_autopilot_context)
        self.assertFalse(runner._context_agent_var.get())
        self.assertIn("each authored step will be sent by itself", runner._log_entries[0][0])

    def test_blank_local_project_does_not_fall_back_to_global_default(self):
        runner = AutoPromptGUI.__new__(AutoPromptGUI)
        runner._active_workflow = SimpleNamespace(name="Mapped workflow", variables={})
        runner._git_operation_active = False
        runner._project_var = ValueVar("")
        runner._default_project_path = str(Path.cwd())
        runner._get_selected_editor_key = lambda: "antigravity"
        runner._get_engine = lambda *_args: SimpleNamespace(is_running=False, resume_step_index=None)
        runner._get_bridge = lambda *_args: SimpleNamespace(editor="antigravity")
        runner._studio_target_busy = lambda *_args: False
        runner._log = lambda *_args: None

        with patch("auto_prompt_gui.messagebox.showerror") as show_error:
            runner._start_selected_workflow()

        show_error.assert_called_once()
        self.assertIn("Choose a project folder", show_error.call_args.args[1])

    def test_antigravity_window_match_uses_a_complete_project_name(self):
        self.assertTrue(EditorBridge._window_title_matches_project(
            "MagSafe Cloud — Antigravity", Path("C:/Projects/MagSafe Cloud")
        ))
        self.assertFalse(EditorBridge._window_title_matches_project(
            "iCampus_Website — Antigravity", Path("C:/Projects/iCampus")
        ))

    def test_antigravity_provisionally_selects_only_one_unassigned_generic_window(self):
        project = Path("C:/Projects/iCampus_Website")
        candidates = [(101, "Antigravity")]

        selected, used_fallback = EditorBridge._select_antigravity_windows(
            candidates, project, set()
        )

        self.assertEqual(selected, candidates)
        self.assertTrue(used_fallback)

        selected, used_fallback = EditorBridge._select_antigravity_windows(
            candidates, project, {101}
        )
        self.assertEqual(selected, [])
        self.assertFalse(used_fallback)

        selected, used_fallback = EditorBridge._select_antigravity_windows(
            [(101, "Antigravity"), (102, "Antigravity")], project, set()
        )
        self.assertEqual(selected, [])
        self.assertFalse(used_fallback)

    def test_antigravity_exact_project_title_wins_over_generic_fallback(self):
        candidates = [
            (101, "iCampus_Website — Antigravity"),
            (102, "Antigravity"),
        ]

        selected, used_fallback = EditorBridge._select_antigravity_windows(
            candidates, Path("C:/Projects/iCampus_Website"), set()
        )

        self.assertEqual(selected, [candidates[0]])
        self.assertFalse(used_fallback)

    def test_antigravity_project_route_finds_sibling_link_in_current_ui_layout(self):
        class FakeControl:
            def __init__(self, name, control_type, children=(), value=""):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)
                self._value = value

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

        project_id = "8bb9d32b-581e-48af-a6df-2663a3710168"
        document = FakeControl("Antigravity", "DocumentControl", children=[
            FakeControl("iCampus_Website", "TextControl"),
            FakeControl(
                "New Conversation in Project",
                "HyperlinkControl",
                value=f"http://127.0.0.1:2446/?project={project_id}",
            ),
        ])
        bridge = object.__new__(EditorBridge)

        link, actual_project_id = bridge._find_antigravity_project_link(
            document, "iCampus_Website", selected_project="iCampus_Website"
        )

        self.assertEqual(link.Name, "New Conversation in Project")
        self.assertEqual(actual_project_id, project_id)

    def test_antigravity_project_route_uses_nearest_project_container_when_tree_has_many_routes(self):
        class FakeControl:
            def __init__(self, name, control_type, children=(), value=""):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)
                self._value = value

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

        def project_section(name, project_id):
            return FakeControl(name, "PaneControl", children=[
                FakeControl(name, "TextControl"),
                FakeControl(
                    "New Conversation in Project",
                    "HyperlinkControl",
                    value=f"http://127.0.0.1:14364/?project={project_id}",
                ),
            ])

        document = FakeControl("Antigravity", "DocumentControl", children=[
            FakeControl("Sidebar", "PaneControl", children=[
                project_section("iCampus_Website", "icampus-project"),
                project_section("OtherProjectOne", "other-project-one"),
                project_section("OtherProjectTwo", "other-project-two"),
            ])
        ])
        bridge = object.__new__(EditorBridge)

        link, actual_project_id = bridge._find_antigravity_project_link(
            document, "iCampus_Website", selected_project="iCampus_Website"
        )

        self.assertEqual(link.Name, "New Conversation in Project")
        self.assertEqual(actual_project_id, "icampus-project")

    def test_antigravity_project_route_retries_after_account_refresh(self):
        class FakeControl:
            def __init__(self, name, control_type, children=(), value=""):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)
                self._value = value
                self.clicked = False

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

            def Click(self, waitTime=0):
                self.clicked = True

        old_document = FakeControl("Antigravity", "DocumentControl")
        fresh_link = FakeControl(
            "New Conversation in Project",
            "HyperlinkControl",
            value="http://127.0.0.1:4590/?project=icampus-project",
        )
        fresh_document = FakeControl(
            "Antigravity",
            "DocumentControl",
            children=[
                FakeControl("iCampus_Website", "TextControl"),
                fresh_link,
            ],
        )
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._antigravity_document_calls = 0
        bridge._page_state_calls = 0
        bridge._emit_status = lambda *_args: None
        bridge._log = lambda *_args: None
        bridge._antigravity_document = lambda _hwnd: (
            setattr(bridge, "_antigravity_document_calls", bridge._antigravity_document_calls + 1)
            or (old_document if bridge._antigravity_document_calls == 1 else fresh_document)
        )

        def page_state(_hwnd):
            bridge._page_state_calls += 1
            if bridge._page_state_calls == 1:
                return {
                    "is_home": False,
                    "selected_project": "OtherProject",
                    "project_id": "other-project",
                    "conversation_id": "old-chat",
                    "message_input": None,
                }
            return {
                "is_home": False,
                "selected_project": "iCampus_Website",
                "project_id": "icampus-project",
                "conversation_id": "old-chat",
                "message_input": object(),
            }

        bridge._antigravity_page_state = page_state
        bridge._wait_for_antigravity_target = lambda _hwnd, project_id, **_kwargs: {
            "project_id": project_id,
            "conversation_id": "new-chat",
            "message_input": object(),
            "user_message_count": 0,
        }

        with patch("editor_bridge.time.sleep", return_value=None):
            bridge._open_antigravity_workflow_chat(1)

        self.assertTrue(fresh_link.clicked)
        self.assertEqual(bridge._antigravity_project_id, "icampus-project")
        self.assertEqual(bridge._antigravity_conversation_id, "new-chat")

    def test_antigravity_foreground_focus_retries_transient_windows_rejection(self):
        class FakeUser32:
            def __init__(self):
                self.foreground_attempts = 0

            def ShowWindow(self, _hwnd, _command):
                pass

            def BringWindowToTop(self, _hwnd):
                pass

            def SetForegroundWindow(self, _hwnd):
                self.foreground_attempts += 1

            def GetForegroundWindow(self):
                return 123 if self.foreground_attempts >= 3 else 99

        with patch("editor_bridge.time.sleep", return_value=None):
            focused = EditorBridge._bring_window_to_foreground(
                123, FakeUser32(), attempts=4
            )

        self.assertTrue(focused)

    def test_antigravity_foreground_restores_minimized_window_before_focus(self):
        class FakeUser32:
            def __init__(self):
                self.minimized = True
                self.restored = False
                self.foreground = 99

            def IsIconic(self, _hwnd):
                return self.minimized

            def ShowWindow(self, _hwnd, command):
                if command == 9:
                    self.minimized = False
                    self.restored = True

            def BringWindowToTop(self, _hwnd):
                pass

            def SetForegroundWindow(self, hwnd):
                self.foreground = hwnd

            def GetForegroundWindow(self):
                return self.foreground

        user32 = FakeUser32()
        with patch("editor_bridge.time.sleep", return_value=None):
            focused = EditorBridge._bring_window_to_foreground(123, user32)

        self.assertTrue(focused)
        self.assertTrue(user32.restored)

    def test_antigravity_composer_focus_can_recover_and_verifies_target_window(self):
        class FakeUser32:
            foreground = 99

            def GetForegroundWindow(self):
                return self.foreground

        user32 = FakeUser32()

        class FakeComposer:
            HasKeyboardFocus = True

            def SetFocus(self):
                user32.foreground = 123

        bridge = EditorBridge.__new__(EditorBridge)
        bridge._antigravity_message_input = FakeComposer()

        with patch("editor_bridge.time.sleep", return_value=None):
            self.assertTrue(bridge._focus_antigravity_message_input(123, user32))

        user32.foreground = 99
        bridge._antigravity_message_input.SetFocus = lambda: None
        with patch("editor_bridge.time.sleep", return_value=None):
            self.assertFalse(bridge._focus_antigravity_message_input(123, user32))

    def test_antigravity_existing_project_chat_uses_verified_new_conversation_control(self):
        class FakeControl:
            def __init__(self, name, control_type, children=(), value=""):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)
                self._value = value
                self.clicked = False

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

            def Click(self, waitTime=0):
                self.clicked = True

        new_chat = FakeControl("New Conversation", "ButtonControl")
        document = FakeControl("Antigravity", "DocumentControl", children=[new_chat])
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_conversation_id = "old-chat"
        bridge._antigravity_project_id = "old-project-route"
        bridge._antigravity_expected_user_message_count = 3
        bridge._antigravity_message_input = object()
        bridge._antigravity_new_conversation_required = True
        bridge._log = lambda *_args: None
        bridge._antigravity_document = lambda _hwnd: document
        bridge._antigravity_page_state = lambda _hwnd: {
            "is_home": False,
            "selected_project": "iCampus_Website",
            "project_id": "icampus-project-route",
            "conversation_id": "old-chat",
            "message_input": object(),
            "user_message_count": 3,
        }
        bridge._find_antigravity_project_link = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("No project list links are exposed")
        )
        bridge._wait_for_antigravity_target = lambda _hwnd, project_id, **kwargs: {
            "project_id": project_id,
            "conversation_id": "new-chat",
            "message_input": object(),
            "user_message_count": 0,
        }

        bridge._open_antigravity_workflow_chat(1)

        self.assertTrue(new_chat.clicked)
        self.assertEqual(bridge._antigravity_project_id, "icampus-project-route")
        self.assertEqual(bridge._antigravity_conversation_id, "new-chat")
        self.assertEqual(bridge._antigravity_expected_user_message_count, 0)

    def test_antigravity_resume_reopens_only_the_exact_saved_iCampus_chat(self):
        class FakeControl:
            def __init__(self, name, control_type, value="", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self._value = value
                self._children = list(children)
                self.clicked = False

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

            def Click(self, waitTime=0):
                self.clicked = True

        saved_chat = FakeControl(
            "Git Main Branch Cleanup",
            "HyperlinkControl",
            "http://127.0.0.1:9936/c/saved-chat",
        )
        project_picker = FakeControl(
            "Select project, current: iCampus_Website", "ButtonControl"
        )
        composer = FakeControl("Message input", "ComboBoxControl")
        document = FakeControl(
            "Antigravity", "DocumentControl", children=[project_picker, composer, saved_chat]
        )
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "saved-chat"
        bridge._antigravity_expected_user_message_count = 8
        bridge._antigravity_message_input = None
        bridge._antigravity_resume_mode = True
        bridge._antigravity_new_conversation_required = False
        bridge._antigravity_target_lock = threading.RLock()
        bridge._find_editor_window = lambda: 123
        bridge._antigravity_document = lambda _hwnd: document
        bridge._antigravity_project_matches = lambda _hwnd, name: name == "iCampus_Website"
        bridge._antigravity_page_state = lambda _hwnd: {
            "url": "http://127.0.0.1:9936/",
            "project_id": "",
            "conversation_id": "",
            "selected_project": "iCampus_Website",
            "message_input": composer,
            "user_message_count": 0,
            "is_home": True,
        }
        bridge._wait_for_antigravity_target = lambda *_args, **_kwargs: {
            "project_id": "icampus-project",
            "conversation_id": "saved-chat",
            "selected_project": "iCampus_Website",
            "message_input": composer,
            "user_message_count": 8,
        }
        bridge._log = lambda *_args: None

        result = bridge._ensure_antigravity_workflow_target()

        self.assertEqual(result, 123)
        self.assertTrue(saved_chat.clicked)
        self.assertEqual(bridge._antigravity_conversation_id, "saved-chat")
        self.assertEqual(bridge._antigravity_expected_user_message_count, 8)

    def test_antigravity_existing_chat_does_not_use_new_chat_fallback_for_wrong_project(self):
        class FakeControl:
            Name = "New Conversation"
            ControlTypeName = "ButtonControl"
            clicked = False

            def GetChildren(self):
                return []

            def Click(self, waitTime=0):
                self.clicked = True

        new_chat = FakeControl()
        document = type("FakeDocument", (), {"Name": "Antigravity", "ControlTypeName": "DocumentControl", "GetChildren": lambda self: [new_chat]})()
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_document = lambda _hwnd: document
        bridge._antigravity_page_state = lambda _hwnd: {
            "is_home": False,
            "selected_project": "OtherProject",
            "project_id": "other-project-route",
            "conversation_id": "other-chat",
            "message_input": object(),
        }
        bridge._find_antigravity_project_link = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("No route")
        )

        with self.assertRaisesRegex(RuntimeError, "No route"):
            bridge._open_antigravity_workflow_chat(1)
        self.assertFalse(new_chat.clicked)

    def test_antigravity_project_route_fallback_rejects_wrong_or_ambiguous_selection(self):
        class FakeControl:
            def __init__(self, name, control_type, value=""):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = []
                self._value = value

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return SimpleNamespace(Value=self._value)

        document = FakeControl("Antigravity", "DocumentControl")
        document._children = [
            FakeControl("iCampus_Website", "TextControl"),
            FakeControl(
                "New Conversation in Project", "HyperlinkControl",
                "http://127.0.0.1:2446/?project=project-one",
            ),
            FakeControl(
                "New Conversation in Project", "HyperlinkControl",
                "http://127.0.0.1:2446/?project=project-two",
            ),
        ]
        bridge = object.__new__(EditorBridge)

        with self.assertRaisesRegex(RuntimeError, "No prompt was sent"):
            bridge._find_antigravity_project_link(
                document, "iCampus_Website", selected_project="Another_Project"
            )
        with self.assertRaisesRegex(RuntimeError, "No prompt was sent"):
            bridge._find_antigravity_project_link(
                document, "iCampus_Website", selected_project="iCampus_Website"
            )

    def test_changing_project_clears_the_workflow_window_assignment(self):
        session = "workflow:mapping-test"
        with tempfile.TemporaryDirectory() as directory:
            old_path = Path(directory) / "old"
            new_path = Path(directory) / "new"
            bridge = EditorBridge(project_path=old_path, browser_session_id=session)
            EditorBridge._window_assignments[session] = 1234
            EditorBridge._window_assignment_paths[session] = str(old_path.resolve())
            try:
                bridge.project_path = new_path
                self.assertNotIn(session, EditorBridge._window_assignments)
                self.assertNotIn(session, EditorBridge._window_assignment_paths)
            finally:
                EditorBridge._window_assignments.pop(session, None)
                EditorBridge._window_assignment_paths.pop(session, None)

    def test_antigravity_launch_requests_a_new_window_for_the_mapped_folder(self):
        project = Path("C:/Projects/MagSafe Cloud")
        executable = "C:/Program Files/Antigravity/Antigravity.exe"
        bridge = EditorBridge(project_path=project, editor="antigravity")

        with patch("editor_bridge.shutil.which", return_value=executable), patch("editor_bridge.subprocess.Popen") as popen:
            self.assertTrue(bridge.launch_editor())

        self.assertEqual(popen.call_args.args[0], [
            executable,
            "--new-window",
            "--force-renderer-accessibility",
            str(project.resolve()),
        ])


class LoadStepsParsingTests(unittest.TestCase):
    def setUp(self):
        self.runner = AutoPromptGUI.__new__(AutoPromptGUI)

    def test_single_numbered_step_is_detected(self):
        steps = self.runner._extract_steps_from_text(
            "Steps:\n1. Inspect the project and report its state."
        )
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["prompt"], "Inspect the project and report its state.")

    def test_multiline_numbered_step_keeps_continuation_lines(self):
        steps = self.runner._extract_steps_from_text(
            "Steps:\n1. Inspect the project.\n   Include files and\n   note missing tests.\n2. Summarize findings."
        )
        self.assertEqual(len(steps), 2)
        self.assertEqual(
            steps[0]["prompt"], "Inspect the project.\nInclude files and\nnote missing tests."
        )
        self.assertEqual(steps[1]["prompt"], "Summarize findings.")


class WorkflowOptionAvailabilityTests(unittest.TestCase):
    def test_ocr_is_unchecked_and_disabled_for_antigravity(self):
        class FakeCheckbox:
            def configure(self, **kwargs):
                self.options = kwargs

        runner = AutoPromptGUI.__new__(AutoPromptGUI)
        runner._use_ocr_var = ValueVar(True)
        runner._mode_var = ValueVar("auto_interact")
        runner._use_ocr_cb = FakeCheckbox()
        runner._get_selected_editor_key = lambda: "antigravity"
        runner._update_workflow_option_availability()

        self.assertFalse(runner._use_ocr_var.get())
        self.assertEqual(runner._use_ocr_cb.options["state"], "disabled")
        self.assertIn("not used by Antigravity", runner._use_ocr_cb.options["text"])


class GoogleAIStudioReadinessTests(unittest.TestCase):
    def test_disabled_build_composer_reports_environment_variable_dialog(self):
        issue = AutoPromptGUI._studio_chat_readiness_issue({
            "composer_present": True,
            "composer_enabled": False,
            "composer_blocker": "environment_variables",
        })

        self.assertIn("Build chat is open", issue)
        self.assertIn("environment-variable dialog", issue)
        self.assertNotIn("Open the Build chat", issue)

    def test_absent_composer_still_requests_build_chat(self):
        issue = AutoPromptGUI._studio_chat_readiness_issue({
            "composer_present": False,
            "chat_ready": False,
        })

        self.assertIn("Open the Build chat", issue)


class AntigravityUIAValueTests(unittest.TestCase):
    def test_url_read_falls_back_to_legacy_accessibility_value(self):
        class FakeControl:
            def GetValuePattern(self):
                return SimpleNamespace(Value="")

            def GetLegacyIAccessiblePattern(self):
                return SimpleNamespace(Value="http://127.0.0.1:7441/?project=icampus")

        self.assertEqual(
            EditorBridge._uia_value(FakeControl()),
            "http://127.0.0.1:7441/?project=icampus",
        )

    def test_transient_com_property_failure_returns_a_safe_default(self):
        class BrokenControl:
            @property
            def Name(self):
                raise RuntimeError("event subscriber temporarily unavailable")

        self.assertEqual(EditorBridge._uia_attr(BrokenControl(), "Name", ""), "")


class AntigravityVisualStopDetectionTests(unittest.TestCase):
    def test_detects_red_stop_cluster_in_bottom_right_composer(self):
        from PIL import Image, ImageDraw
        from visual_detector import AntigravityVisualDetector

        image = Image.new("RGB", (200, 120), (22, 22, 22))
        ImageDraw.Draw(image).rectangle((183, 105, 195, 117), fill=(220, 72, 72))

        self.assertTrue(AntigravityVisualDetector._red_stop_button_visible(image))

    def test_ignores_red_status_icon_outside_composer_area(self):
        from PIL import Image, ImageDraw
        from visual_detector import AntigravityVisualDetector

        image = Image.new("RGB", (200, 120), (22, 22, 22))
        ImageDraw.Draw(image).rectangle((20, 105, 32, 117), fill=(220, 72, 72))

        self.assertFalse(AntigravityVisualDetector._red_stop_button_visible(image))


class AntigravityCompletionGateTests(unittest.TestCase):
    baseline = {"user_count": 4}

    def test_workflow_send_never_prepends_project_context(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._mode = "auto_interact"
        bridge._project_path = Path.cwd()
        bridge.use_autopilot_context = True  # Legacy saved setting must not wrap workflow steps.
        bridge._cancel_wait = SimpleNamespace(
            is_set=lambda: False,
            wait=lambda timeout=0: False,
        )
        bridge._post_completion_delay = 0
        bridge._context_analyzer = SimpleNamespace(
            enhance_prompt=lambda prompt: f"<project_context>{prompt}</project_context>"
        )
        submitted = []
        bridge._send_via_auto_interact = lambda prompt, **_kwargs: (
            submitted.append(prompt) or "Prompt submitted"
        )
        bridge._wait_for_completion = lambda: "done"
        bridge._emit_status = lambda *_args: None

        result = bridge._send_and_wait_locked("Authored workflow step")

        self.assertEqual(submitted, ["Authored workflow step"])
        self.assertNotIn("<project_context>", submitted[0])
        self.assertIn("AI conversation completed", result)

    def test_snapshot_detects_turn_boundaries_from_heading_controls(self):
        class FakeControl:
            def __init__(self, name, control_type="CustomControl", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)

            def GetChildren(self):
                return self._children

        document = FakeControl("document", children=[
            FakeControl("You said", "HeadingControl"),
            FakeControl("Evaluate the iCampus architecture.", "TextControl"),
            FakeControl("Agent said", "HeadingControl"),
            FakeControl("Worked for 2m", "ButtonControl"),
            FakeControl("The review is complete and all checks passed.", "TextControl"),
            FakeControl("Message input", "ComboBoxControl"),
        ])
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        snapshot = bridge._antigravity_conversation_snapshot(1)
        can_advance, reason = EditorBridge._antigravity_completion_gate(
            {"user_count": 0}, snapshot
        )

        self.assertEqual(snapshot["user_count"], 1)
        self.assertTrue(snapshot["agent_after_latest_user"])
        self.assertTrue(snapshot["composer_available"])
        self.assertTrue(can_advance, reason)

    def test_snapshot_uses_current_reply_copy_feedback_and_ready_send_controls(self):
        class FakeControl:
            def __init__(self, name, control_type="CustomControl", children=(), enabled=True):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)
                self.IsEnabled = enabled

            def GetChildren(self):
                return self._children

        document = FakeControl("document", children=[
            FakeControl("You said", "HeadingControl"),
            FakeControl("Read-only check", "TextControl"),
            FakeControl("Agent said", "HeadingControl"),
            FakeControl("STEP 1 COMPLETE", "TextControl"),
            FakeControl("content_copy", "ButtonControl"),
            FakeControl("thumb_up", "ButtonControl"),
            FakeControl("thumb_down", "ButtonControl"),
            FakeControl("arrow_upward", "ButtonControl", enabled=True),
            FakeControl("Message input", "ComboBoxControl"),
        ])
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        snapshot = bridge._antigravity_conversation_snapshot(1)
        can_advance, reason = EditorBridge._antigravity_completion_gate(
            {"user_count": 0, "response_action_count": 0}, snapshot
        )

        self.assertTrue(snapshot["response_actions_visible"])
        self.assertTrue(snapshot["send_button_ready"])
        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response controls confirm completion")

    def test_snapshot_captures_active_task_count_from_current_reply(self):
        class FakeControl:
            def __init__(self, name, control_type="CustomControl", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)

            def GetChildren(self):
                return self._children

        document = FakeControl("document", children=[
            FakeControl("You said", "HeadingControl"),
            FakeControl("Run checks", "TextControl"),
            FakeControl("Agent said", "HeadingControl"),
            FakeControl("The checks are still running.", "TextControl"),
            FakeControl("2 tasks running", "ButtonControl"),
            FakeControl("Message input", "ComboBoxControl"),
        ])
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        snapshot = bridge._antigravity_conversation_snapshot(1)

        self.assertIn("2 tasks running", snapshot["response_text"])
        self.assertTrue(EditorBridge._antigravity_reports_pending_work(snapshot["response_text"]))

    def test_snapshot_captures_latest_user_text_for_safe_resume(self):
        class FakeControl:
            def __init__(self, name, control_type="TextControl", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)

            def GetChildren(self):
                return self._children

        document = FakeControl("document", "PaneControl", children=[
            FakeControl("You said", "HeadingControl"),
            FakeControl("Generate the campus visual assets."),
            FakeControl("Agent said", "HeadingControl"),
            FakeControl("The assets are ready."),
            FakeControl("content_copy", "ButtonControl"),
            FakeControl("thumb_up", "ButtonControl"),
            FakeControl("Message input", "ComboBoxControl"),
        ])
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        snapshot = bridge._antigravity_conversation_snapshot(1)

        self.assertEqual(snapshot["latest_user_text"], "Generate the campus visual assets.")
        self.assertEqual(
            EditorBridge._normalize_antigravity_prompt(
                "Generate high-resolution optimized images, videos, and visual assets that "
                "significantly boost the product's aesthetic appeal and deliver a consistent "
                "engaging user experience across all platforms."
            ),
            EditorBridge._normalize_antigravity_prompt(
                "Generate high‑resolution, optimized images, videos, and visual assets that "
                "significantly boost the product’s aesthetic appeal and deliver a consistent, "
                "engaging user experience across all platforms."
            ),
        )

    def test_resume_attaches_to_matching_submitted_antigravity_turn(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._antigravity_resume_mode = True
        bridge._antigravity_expected_user_message_count = 4
        bridge._antigravity_wait_baseline = {
            "user_count": 4,
            "response_action_count": 0,
            "background_task_count": 14,
        }
        def ensure_target():
            if bridge._antigravity_expected_user_message_count is not None:
                raise AssertionError("Resume must accept the already-submitted user turn")
            bridge._antigravity_expected_user_message_count = 5
            return 123

        bridge._ensure_antigravity_workflow_target = ensure_target
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 5,
            "latest_user_text": "Generate the campus visual assets.",
            "agent_after_latest_user": True,
            "status": "Worked for 2m",
            "response_text": "The assets are ready.",
            "background_task_count": 29,
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "response_action_count": 3,
            "send_button_ready": True,
        }
        bridge._wait_for_completion = lambda: "done"
        bridge._emit_status = lambda *_args: None
        bridge._log = lambda *_args: None

        result = bridge._resume_matching_antigravity_turn(
            "Generate the campus visual assets."
        )

        self.assertEqual(result[1], "done")
        self.assertIn("without resending", result[0])
        self.assertEqual(bridge._antigravity_expected_user_message_count, 5)

    def test_resume_workflow_reuses_exact_live_step_without_submitting_it_again(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._mode = "auto_interact"
        bridge._antigravity_resume_mode = True
        bridge._antigravity_expected_user_message_count = 4
        bridge._antigravity_wait_baseline = {
            "user_count": 4,
            "response_action_count": 12,
        }
        bridge._cancel_wait = SimpleNamespace(
            is_set=lambda: False,
            wait=lambda **_kwargs: False,
        )
        bridge._post_completion_delay = 0
        bridge._ensure_antigravity_workflow_target = lambda: 123
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 5,
            "latest_user_text": (
                "Generate high‑resolution, optimized images, videos, and visual assets "
                "that significantly boost the product’s aesthetic appeal and deliver a "
                "consistent, engaging user experience across all platforms."
            ),
            "agent_after_latest_user": True,
            "status": "Worked for 6m",
            "response_text": "5/5 steps. Verify clean tree and commit history scan finished.",
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "response_action_count": 15,
            "send_button_ready": True,
        }
        bridge._wait_for_completion = lambda: "done"
        bridge._emit_status = lambda *_args: None
        bridge._log = lambda *_args: None
        submitted = []
        bridge._send_via_auto_interact = lambda prompt, **_kwargs: submitted.append(prompt)

        result = bridge._send_and_wait_locked(
            "Generate high-resolution optimized images, videos, and visual assets "
            "that significantly boost the product's aesthetic appeal and deliver a "
            "consistent engaging user experience across all platforms."
        )

        self.assertIn("without resending", result)
        self.assertIn("AI conversation completed", result)
        self.assertEqual(submitted, [])

    def test_resume_does_not_claim_a_different_latest_antigravity_prompt(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._antigravity_resume_mode = True
        bridge._ensure_antigravity_workflow_target = lambda: 123
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 5,
            "latest_user_text": "A different workflow prompt.",
        }

        self.assertIsNone(
            bridge._resume_matching_antigravity_turn("Generate the campus visual assets.")
        )

    def test_wait_returns_immediately_when_current_reply_has_response_actions(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 60
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._find_editor_window = lambda: 1
        bridge._check_and_allow = lambda: False
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 1,
            "agent_after_latest_user": True,
            "status": "",
            "response_text": "STEP 1 COMPLETE",
            "composer_available": True,
            "generation_active": False,
            "send_button_ready": False,
            "response_action_count": 3,
            "response_actions_visible": True,
        }
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="unknown",
        )

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_completion()

        self.assertEqual(result, "done")

    def test_wait_fails_fast_when_antigravity_leaves_the_verified_chat(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 2700
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "expected-chat"
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._antigravity_page_state = lambda _hwnd: {
            "project_id": "icampus-project",
            "conversation_id": "different-chat",
            "is_home": False,
        }
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 1,
            "agent_after_latest_user": False,
            "status": "",
            "response_text": "",
            "composer_available": True,
            "generation_active": False,
        }
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="ready_empty",
        )
        bridge._emit_status = lambda *_args: None

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_antigravity_completion(1, time.time())

        self.assertIn("left the verified chat", result)
        self.assertIn("prompt was already submitted", result)
        self.assertIn("no later step was sent", result)

    def test_wait_checks_route_even_when_transcript_tree_is_unreadable(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 2700
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "expected-chat"
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._antigravity_page_state = lambda _hwnd: {
            "project_id": "icampus-project",
            "conversation_id": "different-chat",
            "is_home": False,
        }
        bridge._antigravity_conversation_snapshot = lambda _hwnd: None
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="unknown",
        )
        bridge._emit_status = lambda *_args: None

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_antigravity_completion(1, time.time())

        self.assertIn("left the verified chat", result)
        self.assertIn("no later step was sent", result)

    def test_wait_fails_fast_when_antigravity_response_tree_stays_unreadable(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 2700
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "expected-chat"
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._antigravity_page_state = lambda _hwnd: {
            "project_id": "icampus-project",
            "conversation_id": "expected-chat",
            "is_home": False,
        }
        bridge._antigravity_conversation_snapshot = lambda _hwnd: None
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="unknown",
        )
        bridge._emit_status = lambda *_args: None

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_antigravity_completion(1, time.time())

        self.assertIn("response controls stayed unreadable for 15 checks", result)
        self.assertIn("no later step was sent", result)

    def test_wait_never_advances_from_a_completed_snapshot_if_route_is_unverified(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 2700
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "expected-chat"
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._antigravity_page_state = lambda _hwnd: (_ for _ in ()).throw(
            RuntimeError("Antigravity route tree unavailable")
        )
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 1,
            "agent_after_latest_user": True,
            "status": "Worked for 2m",
            "response_text": "Step finished.",
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
        }
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="ready_blue",
        )
        bridge._emit_status = lambda *_args: None

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_antigravity_completion(1, time.time())

        self.assertIn("project/chat route stayed unreadable for 15 checks", result)
        self.assertIn("no later step was sent", result)

    def test_wait_fails_fast_when_submitted_prompt_never_appears(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 2700
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._project_path = Path("C:/Projects/iCampus_Website")
        bridge._antigravity_project_id = "icampus-project"
        bridge._antigravity_conversation_id = "expected-chat"
        bridge._antigravity_wait_baseline = {"user_count": 1, "response_action_count": 0}
        bridge._antigravity_page_state = lambda _hwnd: {
            "project_id": "icampus-project",
            "conversation_id": "expected-chat",
            "is_home": False,
        }
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 1,
            "agent_after_latest_user": False,
            "status": "",
            "response_text": "",
            "composer_available": True,
            "generation_active": False,
        }
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="ready_empty",
        )
        bridge._emit_status = lambda *_args: None

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_antigravity_completion(1, time.time() - 31)

        self.assertIn("did not show the submitted prompt", result)
        self.assertIn("no later step was sent", result)

    def test_wait_returns_immediately_when_current_reply_send_control_is_ready(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 60
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False)
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._find_editor_window = lambda: 1
        bridge._check_and_allow = lambda: False
        bridge._antigravity_conversation_snapshot = lambda _hwnd: {
            "user_count": 1,
            "agent_after_latest_user": True,
            "status": "Worked for 1m",
            "response_text": "STEP 2 COMPLETE",
            "composer_available": True,
            "generation_active": False,
            "send_button_ready": True,
            "response_action_count": 0,
            "response_actions_visible": False,
        }
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="unknown",
        )

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_completion()

        self.assertEqual(result, "done")

    def test_active_stop_control_blocks_otherwise_ready_response_controls(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "",
            "response_text": "The answer is still being generated.",
            "composer_available": True,
            "generation_active": True,
            "response_actions_visible": True,
            "send_button_ready": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("stop control", reason)

    def test_idle_completed_turn_controls_override_stale_pending_narration(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 6m",
            "response_text": "Still waiting for the background scan to finish.",
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "send_button_ready": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response controls confirm completion")

    def test_workspace_task_badge_does_not_block_completed_response(self):
        baseline = {"user_count": 4, "background_task_count": 2}
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 2m",
            "response_text": "The requested changes are ready.",
            "background_task_count": 3,
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "send_button_ready": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(baseline, snapshot)

        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response controls confirm completion")

    def test_completed_asset_work_clears_stale_wait_updates_and_workspace_badge(self):
        response = (
            "Saved optimized campus-utilities-desk variants and am waiting for the updated "
            "Open Graph share card and remaining 3 ambient video encodes (task-694) to complete. "
            "I have finished wiring the ambient motion loops and updated Open Graph social preview tags. "
            "Generated and encoded the final 3 ambient video loops. The verification suite is running "
            "in the background; I will continue with verify:clean once it completes. npm run lint, "
            "all tests, build, and verify:clean passed. Cloud Functions checks and tests passed. "
            "Worked for 6m. 5/5 steps. Commit succeeded. Verify clean tree and commit history scan finished. "
            "I have completed and committed the remaining visual assets and ambient video loops."
        )
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 6m",
            "response_text": response,
            "background_task_count": 29,
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "send_button_ready": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(
            {"user_count": 4, "background_task_count": 14}, snapshot
        )

        self.assertFalse(EditorBridge._antigravity_reports_pending_work(response))
        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response controls confirm completion")

    def test_completed_pending_work_allows_ready_response_controls(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 2m",
            "response_text": (
                "Still waiting for 2 tasks to finish. All 2 tasks completed; "
                "the requested changes are ready."
            ),
            "composer_available": True,
            "generation_active": False,
            "response_actions_visible": True,
            "send_button_ready": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response controls confirm completion")

    def test_transient_uia_com_error_is_retried_until_current_reply_is_ready(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._completion_timeout = 60
        bridge._poll_interval = 0.001
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._find_editor_window = lambda: 1
        bridge._get_window_title = lambda _hwnd: "Antigravity"
        bridge._check_and_allow = lambda: False
        bridge._emit_status = lambda *_args: None
        bridge._is_editor_cpu_busy = lambda: False
        bridge._antigravity_page_state = lambda _hwnd: {"conversation_id": "chat-1"}
        bridge._visual_detector = SimpleNamespace(
            is_generating=lambda _hwnd: False,
            _last_state="ready_empty",
        )
        observations = iter([
            RuntimeError("transient UIA COM subscriber error"),
            {
                "user_count": 1,
                "agent_after_latest_user": True,
                "status": "Worked for 1m",
                "response_text": "The step is complete.",
                "generation_active": False,
                "response_actions_visible": True,
                "response_action_count": 3,
            },
        ])

        def read_snapshot(_hwnd):
            result = next(observations)
            if isinstance(result, Exception):
                raise result
            return result

        bridge._antigravity_conversation_snapshot = read_snapshot

        with patch("editor_bridge.time.sleep", return_value=None):
            result = bridge._wait_for_completion()

        self.assertEqual(result, "done")

    def test_transient_uia_error_after_submit_retries_observation_without_resending_step(self):
        bridge = object.__new__(EditorBridge)
        bridge._editor = "antigravity"
        bridge._mode = "auto_interact"
        bridge._project_path = Path.cwd()
        bridge._completion_timeout = 60
        bridge._poll_interval = 0.001
        bridge._post_completion_delay = 0
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False, wait=lambda **_kwargs: False)
        bridge._antigravity_wait_baseline = {"user_count": 0, "response_action_count": 0}
        bridge._antigravity_expected_user_message_count = 0
        bridge._antigravity_conversation_id = "chat-1"
        bridge._find_editor_window = lambda: 1
        bridge._antigravity_page_state = lambda _hwnd: {"conversation_id": "chat-1"}
        bridge._visual_detector = SimpleNamespace(is_generating=lambda _hwnd: False, _last_state="ready_empty")
        bridge._emit_status = lambda *_args: None

        submissions = []
        bridge._send_via_auto_interact = lambda prompt, **_kwargs: (
            submissions.append(prompt) or "Prompt submitted"
        )
        observations = iter([
            RuntimeError("(-2147220991, 'An event was unable to invoke any of the subscribers')"),
            {
                "user_count": 1,
                "agent_after_latest_user": True,
                "status": "Worked for 1m",
                "response_text": "The requested step is complete.",
                "composer_available": True,
                "generation_active": False,
                "send_button_ready": True,
                "response_action_count": 3,
                "response_actions_visible": True,
            },
        ])

        def read_snapshot(_hwnd):
            result = next(observations)
            if isinstance(result, Exception):
                raise result
            return result

        bridge._antigravity_conversation_snapshot = read_snapshot

        result = bridge._send_and_wait_locked("Authored step 2")

        self.assertIn("AI conversation completed", result)
        self.assertEqual(submissions, ["Authored step 2"])

    def test_later_final_results_clear_stale_pending_progress_for_same_work(self):
        response = (
            "Still waiting for the Git blob history scan to finish. "
            "Waiting for the test, lint, and build suite to finish. "
            "Run full verification, tests, lint, and build finished. "
            "npm run verify:history: Passed (6 history commits). "
            "npm test: Passed (95 passed, 0 failed). "
            "npm run lint: Passed. npm run build: Passed. "
            "Verified the full repository history and future-commit guards."
        )

        self.assertFalse(EditorBridge._antigravity_reports_pending_work(response))

    def test_later_history_result_clears_generic_command_wait_after_plan_completion(self):
        response = (
            "5/6 steps. Committing the verified updates on main and running the full "
            "repository history check. Waiting for the command to finish. "
            "Worked for 8m. 6/6 steps. The product changes are committed on main. "
            "Verification passed. npm run verify:history: Clean repository check "
            "passed (11 history commits / 401 blobs)."
        )

        self.assertFalse(EditorBridge._antigravity_reports_pending_work(response))

    def test_unrelated_completion_does_not_clear_a_pending_scan(self):
        response = (
            "Still waiting for the Git blob history scan to finish. "
            "npm test: Passed (95 passed, 0 failed)."
        )

        self.assertTrue(EditorBridge._antigravity_reports_pending_work(response))

    def test_waiting_for_background_scan_blocks_next_step(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 12s",
            "response_text": "Still waiting for the full Git blob history scan (task-16) to finish.",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("unfinished background work", reason)

    def test_pending_work_still_blocks_when_background_counter_returns_to_baseline(self):
        baseline = {"user_count": 4, "background_task_count": 14}
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 12s",
            "response_text": "Still waiting for the full Git blob history scan (task-16) to finish.",
            "background_task_count": 14,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("unfinished background work", reason)

    def test_incomplete_antigravity_plan_blocks_next_step(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 1m",
            "response_text": "1/4 steps",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("unfinished background work", reason)

    def test_incomplete_plan_blocks_even_when_background_counter_is_unchanged(self):
        baseline = {"user_count": 4, "background_task_count": 14}
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 1m",
            "response_text": "1/4 steps",
            "background_task_count": 14,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("unfinished background work", reason)

    def test_snapshot_keeps_plan_progress_from_non_button_uia_control(self):
        class FakeControl:
            def __init__(self, name, control_type="GroupControl", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self._children = list(children)

            def GetChildren(self):
                return self._children

        history = []
        for index in range(4):
            history.extend((
                FakeControl("You said", "TextControl"),
                FakeControl(f"Earlier workflow step {index + 1}", "TextControl"),
            ))
        history.extend((
            FakeControl("You said", "TextControl"),
            FakeControl("Workflow step 5", "TextControl"),
            FakeControl("Agent said", "TextControl"),
            FakeControl("Worked for 1m"),
            FakeControl("1/4 steps", "GroupControl"),
        ))
        document = FakeControl("document", children=history)
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        snapshot = bridge._antigravity_conversation_snapshot(1)
        can_advance, reason = EditorBridge._antigravity_completion_gate(
            self.baseline, snapshot
        )

        self.assertIn("1/4 steps", snapshot["response_text"])
        self.assertFalse(can_advance)
        self.assertIn("unfinished background work", reason)

    def test_project_home_route_is_fresh_even_with_stale_conversation_button(self):
        class FakeControl:
            def __init__(self, name, control_type="GroupControl", value="", children=()):
                self.Name = name
                self.ControlTypeName = control_type
                self.Value = value
                self._children = list(children)

            def GetChildren(self):
                return self._children

            def GetValuePattern(self):
                return type("ValuePattern", (), {"Value": self.Value})()

        document = FakeControl(
            "Antigravity",
            "DocumentControl",
            value="http://127.0.0.1:2496/?project=project-123",
            children=[
                FakeControl("Conversation: Previous chat", "ButtonControl"),
                FakeControl("Select project, current: iCampus_Website", "ButtonControl"),
                FakeControl("Project: iCampus_Website", "HyperlinkControl"),
                FakeControl("Message input", "ComboBoxControl"),
            ],
        )
        bridge = object.__new__(EditorBridge)
        bridge._antigravity_document = lambda _hwnd: document

        state = bridge._antigravity_page_state(1)

        self.assertEqual(state["project_id"], "project-123")
        self.assertEqual(state["conversation_id"], "")
        self.assertTrue(state["is_home"])

    def test_url_less_project_home_is_fresh_only_before_any_message(self):
        state = {"url": "", "is_home": True, "conversation_id": "", "user_message_count": 0}
        self.assertTrue(EditorBridge._antigravity_route_is_fresh(state))
        self.assertFalse(EditorBridge._antigravity_route_is_fresh(
            {**state, "user_message_count": 1}
        ))

    def test_url_less_project_target_uses_explicit_project_selection(self):
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Users/test/Projects/iCampus_Website")
        bridge._antigravity_project_matches = lambda _hwnd, name: name == "iCampus_Website"
        state = {"url": "", "project_id": "", "message_input": object()}

        self.assertTrue(bridge._antigravity_state_matches_project(1, state, "project-123"))
        bridge._antigravity_project_matches = lambda *_args: False
        self.assertFalse(bridge._antigravity_state_matches_project(1, state, "project-123"))

    def test_route_id_change_is_accepted_only_for_same_named_project_and_conversation(self):
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Users/test/Projects/iCampus_Website")
        bridge._antigravity_conversation_id = "chat-123"
        bridge._antigravity_expected_user_message_count = 3
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False)
        message_input = object()
        state = {
            "url": "http://127.0.0.1:13829/c/chat-123?project=route-id-rotated",
            "project_id": "route-id-rotated",
            "conversation_id": "chat-123",
            "selected_project": "iCampus_Website",
            "project_breadcrumb": "iCampus_Website",
            "message_input": message_input,
            "user_message_count": 3,
        }
        bridge._antigravity_page_state = lambda _hwnd: state
        bridge._antigravity_project_matches = lambda _hwnd, name: name == "iCampus_Website"

        result = bridge._wait_for_antigravity_target(
            1, "original-route-id", require_new_chat=False
        )
        self.assertIs(result["message_input"], message_input)

        self.assertFalse(EditorBridge._antigravity_same_verified_chat(
            {**state, "conversation_id": "different-chat"},
            "iCampus_Website", "chat-123",
        ))
        self.assertFalse(EditorBridge._antigravity_same_verified_chat(
            {**state, "selected_project": "another-project"},
            "iCampus_Website", "chat-123",
        ))

    def test_url_less_project_home_opens_when_exact_project_control_is_visible(self):
        class FakeInput:
            def SetFocus(self):
                self.focused = True

        fake_input = FakeInput()
        state = {
            "url": "",
            "project_id": "",
            "conversation_id": "",
            "is_home": True,
            "user_message_count": 0,
            "selected_project": "",
            "project_breadcrumb": "",
            "message_input": fake_input,
        }
        bridge = object.__new__(EditorBridge)
        bridge._project_path = Path("C:/Users/test/Projects/iCampus_Website")
        bridge._cancel_wait = SimpleNamespace(is_set=lambda: False)
        bridge._antigravity_expected_user_message_count = None
        bridge._antigravity_page_state = lambda _hwnd: state
        bridge._antigravity_project_matches = lambda _hwnd, name: name == "iCampus_Website"

        result = bridge._wait_for_antigravity_target(
            1, "project-123", require_new_chat=True
        )

        self.assertIs(result["message_input"], fake_input)
        self.assertFalse(getattr(fake_input, "focused", False))

    def test_new_empty_conversation_route_is_fresh_after_project_link_click(self):
        state = {
            "conversation_id": "new-chat-456",
            "is_home": False,
            "user_message_count": 0,
        }

        self.assertTrue(EditorBridge._antigravity_route_is_fresh(state, "old-chat-123"))
        self.assertFalse(EditorBridge._antigravity_route_is_fresh(state, "new-chat-456"))
        self.assertFalse(EditorBridge._antigravity_route_is_fresh(
            {**state, "user_message_count": 1}, "old-chat-123"
        ))

    def test_completed_plan_with_failed_step_fails_instead_of_waiting(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 6m",
            "response_text": (
                "4/5 steps · 1 failed. Show plan. Blocked Step — Commit on main. "
                "fatal: unable to write loose object file: No space left on device."
            ),
            "background_task_count": 3,
        }
        baseline = {"user_count": 4, "background_task_count": 2}

        can_advance, reason = EditorBridge._antigravity_completion_gate(baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("1 failed plan step", reason)
        self.assertIn("no free disk space", reason)

    def test_old_answer_cannot_complete_new_prompt(self):
        snapshot = {
            "user_count": 4,
            "agent_after_latest_user": True,
            "status": "Worked for 1m",
            "response_text": "Earlier task completed.",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("receive this step", reason)

    def test_only_new_finished_non_pending_answer_allows_next_step(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 2m",
            "response_text": "The scan finished; I reviewed the results and completed the requested changes.",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response completed")

    def test_markerless_completed_reply_uses_stability_path(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "",
            "response_text": "STEP 2 COMPLETE",
            "composer_available": True,
            "generation_active": False,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertTrue(can_advance)
        self.assertEqual(reason, "Antigravity response present without a duration marker")

    def test_markerless_reply_is_blocked_while_generation_control_is_visible(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "",
            "response_text": "I am still working on the request.",
            "composer_available": True,
            "generation_active": True,
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("stop control", reason)

    def test_markerless_reply_requires_four_unchanged_polls(self):
        snapshot = {
            "status": "",
            "response_text": "STEP 2 COMPLETE",
            "composer_available": True,
            "generation_active": False,
        }
        previous = ""
        stable_count = 0

        for expected_stable in (False, False, False, True):
            previous, stable_count, is_stable = EditorBridge._antigravity_markerless_response_stability(
                snapshot, previous, stable_count
            )
            self.assertEqual(is_stable, expected_stable)

        changed = {**snapshot, "response_text": "STEP 2 COMPLETE. Done."}
        previous, stable_count, is_stable = EditorBridge._antigravity_markerless_response_stability(
            changed, previous, stable_count
        )
        self.assertEqual(stable_count, 1)
        self.assertFalse(is_stable)

    def test_markerless_reply_ignores_changing_message_age_labels(self):
        snapshot = {
            "status": "",
            "response_text": "STEP 2 COMPLETE just now",
            "composer_available": True,
            "generation_active": False,
        }
        previous = ""
        stable_count = 0

        for age, expected_stable in zip(
            ("just now", "12 seconds ago", "1m ago", "2m ago"),
            (False, False, False, True),
        ):
            current = {**snapshot, "response_text": f"STEP 2 COMPLETE {age}"}
            previous, stable_count, is_stable = EditorBridge._antigravity_markerless_response_stability(
                current, previous, stable_count
            )
            self.assertEqual(is_stable, expected_stable)
            self.assertEqual(previous, "STEP 2 COMPLETE")

    def test_running_response_does_not_allow_next_step(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Running for 2m",
            "response_text": "Applying the changes now.",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertIn("still reports this response as running", reason)

    def test_cancelled_response_does_not_allow_next_step(self):
        snapshot = {
            "user_count": 5,
            "agent_after_latest_user": True,
            "status": "Worked for 1m",
            "response_text": "User cancelled agent execution.",
        }

        can_advance, reason = EditorBridge._antigravity_completion_gate(self.baseline, snapshot)

        self.assertFalse(can_advance)
        self.assertEqual(reason, "Antigravity cancelled this step")


if __name__ == "__main__":
    unittest.main()
