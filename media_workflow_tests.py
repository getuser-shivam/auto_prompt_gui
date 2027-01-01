"""Isolated media lifecycle tests using local, synthetic browser pages."""

import base64
import io
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

from media_workflow import MediaWorkflow, channel_id, infer_media_step, media_url, parse_metadata
from workflow_engine import Workflow, WorkflowEngine, WorkflowStep


CHANNEL = "UC" + "a" * 22
YOUTUBE = "https://studio.youtube.com/channel/" + CHANNEL
GEMINI = "https://gemini.google.com/app/mock"


class LocalMediaWorkflow(MediaWorkflow):
    def _call(self, fn, timeout=90, service="gemini"):
        # Mirror the small part of PlaywrightWorker used by media upload:
        # the production path searches authenticated contexts for a Studio
        # draft editor before falling back to the remembered page.
        context = next(iter(self.test_pages.values())).context
        browser = SimpleNamespace(contexts=[context])
        return fn(SimpleNamespace(pages=self.test_pages, browser=browser))

    def _page(self, worker, service, open_page=False):
        return worker.pages[service]


class MediaTests(unittest.TestCase):
    def test_parse_metadata_recovers_unescaped_quotes_in_description(self):
        malformed_gemini_json = (
            'Gemini said\n{"title":"Exoplanets: 51 Pegasi b",'
            '"description":"A Hindi documentary about the \\"Hot Jupiter\\" '
            'discovery. The channel slogan is "हर रहस्य की एक कहानी।"\\n\\n'
            'No external links.","tags":["Exoplanets","51 Pegasi b"]}'
        )
        recovered = parse_metadata(malformed_gemini_json)
        self.assertEqual(recovered["title"], "Exoplanets: 51 Pegasi b")
        self.assertIn('slogan is "हर रहस्य की एक कहानी।"', recovered["description"])
        self.assertEqual(recovered["tags"], ["Exoplanets", "51 Pegasi b"])

    def test_saved_private_draft_is_ready_for_metadata(self):
        self.assertTrue(MediaWorkflow._studio_editor_ready(
            "Saved as private\nChecks complete. No issues found.",
            title_ready=True,
            transfer_active=True,
            progress=True,
        ))
        self.assertFalse(MediaWorkflow._studio_editor_ready(
            "Uploading 42%\nSaved as private",
            title_ready=True,
            transfer_active=True,
            progress=True,
        ))

    def test_visual_checkpoint_plan_is_text_not_image(self):
        prompt = (
            "Step 18: Generate 20 chronological visual production checkpoints – "
            "for each checkpoint list the exact narration segment with start/end "
            "timestamps, visual objective, cinematic image-generation prompt, "
            "camera angle, lighting, and composition."
        )
        self.assertEqual(infer_media_step(prompt), "prompt")

    def test_wait_refreshes_gemini_state_without_resubmitting(self):
        class Composer:
            def __init__(self):
                self.fills = []
                self.presses = []
                self.value = ""

            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

            def inner_text(self, **kwargs):
                return self.value

            def fill(self, value):
                self.fills.append(value)
                self.value = value

            def press(self, key):
                self.presses.append(key)
                self.value = ""

        class Page:
            def __init__(self):
                self.reloads = 0

            def get_by_role(self, *args, **kwargs):
                return object()

            def get_by_text(self, *args, **kwargs):
                return Locator()

            def locator(self, *args, **kwargs):
                return object()

            def reload(self, **kwargs):
                self.reloads += 1

            @property
            def url(self):
                return GEMINI

        class Locator:
            def all(self):
                return []

        with tempfile.TemporaryDirectory() as folder, mock.patch(
            "media_workflow.MEDIA_REFRESH_INTERVAL", 0
        ):
            workflow = MediaWorkflow("refresh", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.begin()
            page = Page()
            composer = Composer()
            calls = []
            worker = SimpleNamespace(pages={"refresh:media:gemini": page}, browser=None)

            workflow._page = lambda current, service, open_page=False: page
            workflow._composer = lambda current: composer
            workflow._stop_visible = lambda current: False
            workflow._select_model = lambda current: None
            workflow._snapshot = lambda current: {"text": "", "media": [], "count": 0}
            workflow._artifact_count = lambda current, kind: 0
            workflow._elicitation_visible = lambda current: False
            workflow._visible = lambda locator: None

            def call(fn, timeout=90, service="gemini"):
                if fn.__name__ == "refresh_state":
                    calls.append("refresh")
                    result = fn(worker)
                    workflow.cancel.set()
                    return result
                return fn(worker)

            workflow._call = call
            with self.assertRaisesRegex(RuntimeError, "cancelled or timed out"):
                workflow._send("Create the images")
            self.assertEqual(calls, ["refresh"])
            self.assertEqual(page.reloads, 1)
            self.assertEqual(composer.fills, ["Create the images"])

    def test_prompt_injection_validator_rejects_unchanged_composer(self):
        class Composer:
            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

            def inner_text(self, **kwargs):
                return "Create the images"

        workflow = MediaWorkflow("inject-fail", gemini=GEMINI, youtube=YOUTUBE)
        workflow.cancel.set()
        workflow._composer = lambda page: Composer()
        workflow._snapshot = lambda page: {"text": "", "media": [], "count": 0}
        workflow._stop_visible = lambda page: False
        with self.assertRaisesRegex(RuntimeError, "injection was not confirmed"):
            workflow._validate_prompt_injection(
                object(), "Create the images", {"text": "", "media": [], "count": 0}
            )

    def test_prompt_injection_validator_accepts_active_generation(self):
        class Composer:
            def get_attribute(self, name):
                return "true" if name == "contenteditable" else None

            def inner_text(self, **kwargs):
                return "Create the images"

        workflow = MediaWorkflow("inject-ok", gemini=GEMINI, youtube=YOUTUBE)
        workflow._composer = lambda page: Composer()
        workflow._snapshot = lambda page: {"text": "", "media": [], "count": 0}
        workflow._stop_visible = lambda page: object()
        result = workflow._validate_prompt_injection(
            object(), "Create the images", {"text": "", "media": [], "count": 0}
        )
        self.assertTrue(result["verified"])

    def test_latest_user_turn_reads_submitted_gemini_prompt(self):
        class Locator:
            def evaluate_all(self, script):
                return [{
                    "prompt": "Create exactly one definitive YouTube thumbnail",
                    "has_response": True,
                    "response_text": "Generated the definitive YouTube thumbnail",
                    "turn_count": 12,
                }]

        class Page:
            def locator(self, selector):
                return Locator()

        turn = MediaWorkflow._latest_user_turn(Page())
        self.assertEqual(turn["prompt"], "Create exactly one definitive YouTube thumbnail")
        self.assertTrue(turn["has_response"])
        self.assertEqual(turn["turn_count"], 12)

    def test_media_browser_selection(self):
        edge = MediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, browser="Edge")
        chrome = MediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, browser="Chrome")
        self.assertEqual(edge.browser, "Edge")
        self.assertEqual(chrome.browser, "Chrome")
        self.assertEqual(chrome.visibility, "public")
        self.assertEqual(MediaWorkflow("test", visibility="unlisted").visibility, "unlisted")
        with self.assertRaises(ValueError):
            MediaWorkflow("test", browser="Unknown")
        with self.assertRaises(ValueError):
            MediaWorkflow("test", visibility="invalid")

    def test_quota_banner_is_not_treated_as_an_active_generation(self):
        class Notice:
            def inner_text(self):
                return "Limit reached · Resets 4:37 PM"

        class Page:
            def get_by_text(self, *args, **kwargs):
                return object()

        with mock.patch.object(MediaWorkflow, "_visible", staticmethod(lambda locator: Notice())):
            self.assertEqual(
                MediaWorkflow._quota_notice(Page()),
                "Limit reached · Resets 4:37 PM",
            )
        self.assertFalse(MediaWorkflow._quota_applies(None))
        self.assertFalse(MediaWorkflow._quota_applies("prompt"))
        self.assertTrue(MediaWorkflow._quota_applies("image"))
        self.assertTrue(MediaWorkflow._quota_applies("video"))
        self.assertTrue(MediaWorkflow._quota_applies("image", "Image Generation Limit"))
        self.assertFalse(MediaWorkflow._quota_applies("video", "Image Generation Limit"))
        self.assertTrue(MediaWorkflow._quota_applies("video", "Limit reached · Resets 4:37 PM"))

    def test_workspace_full_notice_uses_only_newest_response(self):
        class Response:
            def __init__(self, text):
                self.text = text

            def inner_text(self, **kwargs):
                return self.text

        class Locator:
            def __init__(self, response):
                self.response = response

            def count(self):
                return 1

            @property
            def last(self):
                return self.response

        class Page:
            def __init__(self, text):
                self.response = Response(text)

            def locator(self, selector):
                return Locator(self.response)

        notice = MediaWorkflow._workspace_full_notice(Page(
            "This chat thread's cloud workspace is still locked at full capacity (20 GB / 20 GB)."
        ))
        self.assertIn("20 GB / 20 GB", notice)
        self.assertEqual(
            MediaWorkflow._workspace_full_notice(Page("The export is complete and ready to download.")),
            "",
        )

    def test_next_series_chat_title_increments_existing_series(self):
        class Locator:
            def evaluate_all(self, script):
                return ["कालदृष्टि Documentary 1", "कालदृष्टि Documentary 4"]

        class Page:
            def locator(self, selector):
                return Locator()

            def title(self):
                return "कालदृष्टि Documentary 4 - Google Gemini"

        workflow = MediaWorkflow("series", gemini=GEMINI, youtube=YOUTUBE)
        self.assertEqual(workflow._next_series_chat_title(Page()), "कालदृष्टि Documentary 5")

    def test_resume_adopts_persisted_rollover_chat_url(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / "20261226-000000-test"
            run.mkdir()
            saved = "https://gemini.google.com/app/fresh123?pli=1"
            old = "https://gemini.google.com/app/old123?pli=1"
            (run / "manifest.json").write_text(json.dumps({
                "gemini_url": saved,
                "youtube_url": YOUTUBE,
                "workspace_rollover": {"from_url": old, "to_url": saved},
            }), encoding="utf-8")
            (root / "latest.json").write_text(json.dumps({"run": run.name}), encoding="utf-8")
            workflow = MediaWorkflow("resume-rollover", gemini=old, youtube=YOUTUBE, output=root)
            workflow.begin(resume=True)
            self.assertEqual(workflow.gemini, saved)

    def test_validation_and_serialization(self):
        self.assertEqual(media_url(GEMINI, "gemini"), GEMINI)
        self.assertEqual(channel_id(YOUTUBE), CHANNEL)
        with self.assertRaises(ValueError):
            media_url("https://example.com/app", "gemini")
        with self.assertRaises(ValueError):
            parse_metadata('{"title":"","description":"text"}')
        step = WorkflowStep("Save", "Create video")
        self.assertEqual(WorkflowStep.from_dict(step.to_dict()).prompt, "Create video")
        self.assertEqual(infer_media_step("Create a script for a new video"), "script")
        self.assertEqual(infer_media_step("Create the images"), "image")
        self.assertEqual(infer_media_step("Create the video and thumbnail"), "video")
        self.assertEqual(
            infer_media_step(
                "Step 10: Export the final documentary – render highest available with polished sound design."
            ),
            "video",
        )
        self.assertEqual(infer_media_step("Upload the video"), "upload")
        self.assertEqual(infer_media_step("Review shaky frames and suggest image effects"), "prompt")
        self.assertEqual(
            infer_media_step(
                "Conduct full video validation: verify complete narration, synchronized visuals, "
                "and no black or frozen frames."
            ),
            "prompt",
        )
        self.assertEqual(
            infer_media_step(
                "Step 4: Apply cinematic motion to each static image – assign appropriate camera moves."
            ),
            "prompt",
        )
        self.assertTrue(
            MediaWorkflow._same_gemini_chat(
                "https://gemini.google.com/app/7351b2a64d283bd0?pli=1",
                "https://gemini.google.com/app/7351b2a64d283bd0",
            )
        )
        self.assertTrue(
            MediaWorkflow._same_gemini_chat(
                "https://gemini.google.com/app/7351b2a64d283bd0",
                "https://gemini.google.com/u/0/app/7351b2a64d283bd0?pli=1",
            )
        )
        self.assertTrue(
            MediaWorkflow._same_media_url(
                "https://studio.youtube.com/",
                "https://studio.youtube.com/channel/UC" + "a" * 22,
                "youtube",
            )
        )
        self.assertFalse(
            MediaWorkflow._same_media_url(
                "https://studio.youtube.com/channel/UC" + "a" * 22,
                "https://studio.youtube.com/channel/UC" + "b" * 22,
                "youtube",
            )
        )
        self.assertEqual(MediaWorkflow._model_alias("Neon"), "Neon")
        self.assertEqual(MediaWorkflow._model_alias("Deeper analysis · Limit resets 4:37 PM"), "Neon")
        self.assertEqual(MediaWorkflow._model_alias("Everyday help · Helium"), "Helium")

    def test_engine_dispatches_actions_in_order(self):
        engine = WorkflowEngine()
        seen = []
        engine.step_execute_fn = lambda step, prompt: seen.append((step.name, prompt)) or "done"
        workflow = Workflow("media", steps=[
            WorkflowStep("Script", "write", delay_after=0),
            WorkflowStep("Video", "render", delay_after=0),
        ])
        engine.start(workflow)
        engine._thread.join(10)
        self.assertFalse(engine.is_running)
        self.assertEqual(seen, [("Script", "write"), ("Video", "render")])

    def test_resume_migrates_generic_youtube_home_to_configured_channel(self):
        channel_url = "https://studio.youtube.com/channel/UC" + "a" * 22
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run_dir = root / "run-1"
            run_dir.mkdir()
            (root / "latest.json").write_text(json.dumps({"run": "run-1"}), encoding="utf-8")
            (run_dir / "manifest.json").write_text(
                json.dumps({"gemini_url": GEMINI, "youtube_url": "https://studio.youtube.com/"}),
                encoding="utf-8",
            )
            workflow = MediaWorkflow("resume", gemini=GEMINI, youtube=channel_url, output=folder)
            workflow.begin(resume=True)
            self.assertEqual(workflow.manifest["youtube_url"], channel_url)

    def test_saved_upload_resume_is_idempotent(self):
        workflow = MediaWorkflow("saved-upload", gemini=GEMINI, youtube=YOUTUBE)
        workflow.manifest = {
            "upload_saved": True,
            "studio_page": "https://studio.youtube.com/video/test-id/edit",
            "youtube_video_url": "https://youtu.be/test-id",
            "local_cleanup": {"removed": ["video.mp4", "thumbnail.jpg"]},
        }
        self.assertEqual(workflow._upload(), "https://studio.youtube.com/video/test-id/edit")

    def test_upload_identity_binds_video_thumbnail_and_metadata(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("identity", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.begin()
            video = workflow.run_dir / "video.mp4"
            thumbnail = workflow.run_dir / "thumbnail.jpg"
            video.write_bytes(b"one exact video")
            Image.new("RGB", (1280, 720), "navy").save(thumbnail, quality=90)
            metadata = {"title": "One video", "description": "One description", "tags": ["one"]}

            identity = workflow._build_upload_identity(video, thumbnail, metadata)
            self.assertEqual(identity["title"], metadata["title"])
            self.assertEqual(identity["tags"], metadata["tags"])
            self.assertEqual(len(identity["video_sha256"]), 64)
            self.assertEqual(len(identity["thumbnail_sha256"]), 64)

            video.write_bytes(b"a different video")
            with self.assertRaisesRegex(RuntimeError, "package changed"):
                workflow._build_upload_identity(video, thumbnail, metadata)

    def test_exact_saved_package_is_reused_instead_of_uploaded_twice(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = MediaWorkflow("old", gemini=GEMINI, youtube=YOUTUBE, output=root)
            old.begin()
            video = old.run_dir / "video.mp4"
            thumbnail = old.run_dir / "thumbnail.jpg"
            video.write_bytes(b"same exact video")
            Image.new("RGB", (1280, 720), "black").save(thumbnail, quality=90)
            metadata = {"title": "Reusable", "description": "Exact package", "tags": ["test"]}
            identity = old._build_upload_identity(video, thumbnail, metadata)
            old.manifest.update({
                "metadata": metadata,
                "video": str(video),
                "thumbnail": str(thumbnail),
                "upload_saved": True,
                "studio_page": "https://studio.youtube.com/video/already-saved/edit",
                "youtube_video_url": "https://youtu.be/already-saved",
            })
            old._save()

            current = MediaWorkflow("current", gemini=GEMINI, youtube=YOUTUBE, output=root)
            current.begin()
            current_video = current.run_dir / "video.mp4"
            current_thumbnail = current.run_dir / "thumbnail.jpg"
            current_video.write_bytes(b"same exact video")
            Image.new("RGB", (1280, 720), "black").save(current_thumbnail, quality=90)
            current.manifest.update({
                "metadata": metadata,
                "video": str(current_video),
                "thumbnail": str(current_thumbnail),
            })
            current._save()
            computed = current._build_upload_identity(current_video, current_thumbnail, metadata)
            self.assertEqual(computed, identity)
            result = current._adopt_saved_upload_by_identity(computed)
            self.assertEqual(result, old.manifest["studio_page"])
            self.assertTrue(current.manifest["upload_saved"])
            self.assertEqual(current.manifest["duplicate_of"], old.run_dir.name)
            self.assertFalse(current_video.exists())
            self.assertFalse(current_thumbnail.exists())

    def test_cleanup_removes_retry_media_without_touching_audit_files(self):
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("cleanup", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.run_dir = Path(folder) / "run-1"
            workflow.run_dir.mkdir()
            generated = (
                "video.mp4",
                "thumbnail.jpg",
                "thumbnail-retry.jpg",
                "image-source-retry.png",
                "video-retry.mp4",
                "video.mp4.part",
            )
            for name in generated:
                (workflow.run_dir / name).write_bytes(b"generated")
            audit = workflow.run_dir / "description.txt"
            audit.write_text("keep", encoding="utf-8")
            workflow.manifest = {
                "video": str(workflow.run_dir / "video.mp4"),
                "thumbnail": str(workflow.run_dir / "thumbnail.jpg"),
            }

            workflow._cleanup_uploaded_media()

            self.assertTrue(all(not (workflow.run_dir / name).exists() for name in generated))
            self.assertTrue(audit.exists())
            self.assertGreater(workflow.manifest["local_cleanup"]["free_bytes_after"], 0)

    def test_direct_saved_upload_clears_pending_auto_step(self):
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("saved-upload", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.run_dir = Path(folder) / "run-1"
            workflow.run_dir.mkdir()
            workflow.manifest = {
                "upload_saved": True,
                "studio_page": "https://studio.youtube.com/video/test-id/edit",
                "auto_step": {"kind": "upload", "prompt": "upload publicly"},
                "local_cleanup": {"removed": ["video.mp4", "thumbnail.jpg"]},
            }
            result = workflow.execute("upload", "")
            self.assertEqual(result, workflow.manifest["studio_page"])
            self.assertNotIn("auto_step", workflow.manifest)

    def test_step26_runs_finish_lifecycle_before_studio_upload(self):
        """The separate YouTube-routed Step 26 must prepare metadata/thumb first."""
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("step26", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.run_dir = Path(folder) / "run-1"
            workflow.run_dir.mkdir()
            workflow.manifest = {"video": str(workflow.run_dir / "video.mp4")}
            calls = []

            def finish(state):
                calls.append(state)
                workflow.manifest["upload_saved"] = True
                workflow.manifest["studio_page"] = "https://studio.youtube.com/video/test-id/edit"

            with mock.patch.object(workflow, "_finish_video", side_effect=finish) as finish_mock, \
                 mock.patch.object(workflow, "_upload", return_value="saved") as upload_mock:
                result = workflow.execute_auto(
                    "Upload the completed native 1920x1080 MP4 to YouTube Studio.",
                    final=True,
                    service="youtube",
                )
            self.assertEqual(result, "Video uploaded public.")
            finish_mock.assert_called_once()
            upload_mock.assert_not_called()
            self.assertNotIn("auto_step", workflow.manifest)

    def test_finish_video_prefers_named_gemini_thumbnail_over_video_poster(self):
        """A poster frame must never silently replace the generated title card."""
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("thumbnail-order", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.run_dir = Path(folder) / "run-1"
            workflow.run_dir.mkdir()
            workflow.manifest = {
                "video": str(workflow.run_dir / "video.mp4"),
                "metadata": {"title": "Heisenberg", "description": "desc", "tags": ["physics"]},
            }
            calls = []

            def download(kind, *args, **kwargs):
                calls.append((kind, kwargs.get("allow_unlabelled_thumbnail", False)))
                workflow.manifest["thumbnail"] = str(workflow.run_dir / "thumbnail.jpg")

            with mock.patch.object(workflow, "_download", side_effect=download), \
                 mock.patch.object(workflow, "_upload", return_value="saved") as upload:
                workflow._finish_video({})

            self.assertEqual(calls, [("thumbnail", False)])
            upload.assert_called_once()
            self.assertEqual(workflow.manifest["thumbnail_source"], "gemini-existing")

    def test_finish_video_requests_exact_thumbnail_when_named_artifact_is_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("thumbnail-request", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.run_dir = Path(folder) / "run-1"
            workflow.run_dir.mkdir()
            workflow.manifest = {
                "video": str(workflow.run_dir / "video.mp4"),
                "metadata": {"title": "Heisenberg", "description": "desc", "tags": ["physics"]},
            }
            calls = []

            def download(kind, *args, **kwargs):
                calls.append((kind, kwargs.get("allow_unlabelled_thumbnail", False)))
                if len(calls) == 1:
                    raise RuntimeError("no named thumbnail")
                workflow.manifest["thumbnail"] = str(workflow.run_dir / "thumbnail.jpg")

            with mock.patch.object(workflow, "_download", side_effect=download), \
                 mock.patch.object(workflow, "_send", return_value="image") as send, \
                 mock.patch.object(workflow, "_upload", return_value="saved"):
                workflow._finish_video({})

            self.assertEqual(calls, [("thumbnail", False), ("thumbnail", True)])
            prompt = send.call_args.args[0]
            self.assertIn("definitive YouTube thumbnail", prompt)
            self.assertIn("Do not return a video frame", prompt)
            self.assertIn("Do not use a generic split-screen poster", prompt)

    def test_pending_classifier_correction_migrates_same_step(self):
        prompt = "Step 4: Apply cinematic motion to each static image – assign appropriate camera moves."
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("migration", gemini=GEMINI, output=folder)
            workflow.begin()
            workflow.manifest["auto_step"] = {"prompt": prompt, "kind": "image"}
            workflow.manifest["pending"] = {"prompt": prompt, "before": {"text": "", "media": [], "count": 0}, "url": GEMINI}
            with mock.patch.object(workflow, "_send", return_value=("done", {"text": "done"})) as send:
                self.assertEqual(workflow.execute_auto(prompt), "Gemini prompt step completed.")
            send.assert_called_once_with(prompt, expected=None)
            self.assertNotIn("auto_step", workflow.manifest)

    def test_final_export_cannot_complete_without_a_video_artifact(self):
        prompt = "Step 10: Export the final documentary and render the highest available master."
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("final-gate", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.begin()
            with mock.patch.object(workflow, "_send", return_value=("Export complete", {"text": "Export complete"})), \
                 mock.patch.object(workflow, "_download"), \
                 mock.patch.object(workflow, "_call", return_value=0):
                with self.assertRaisesRegex(RuntimeError, "without a downloadable video"):
                    workflow.execute_auto(prompt, final=True)
            self.assertIn("auto_step", workflow.manifest)

    def test_snapshot_tolerates_gemini_dom_replacement(self):
        class Locator:
            def count(self):
                return 1

            def evaluate_all(self, *_args, **_kwargs):
                raise RuntimeError("detached during render")

        class Response(Locator):
            def inner_text(self, **_kwargs):
                raise RuntimeError("node was replaced")

            def locator(self, *_args):
                return Locator()

        class Page:
            def locator(self, *_args):
                return Locator()

        workflow = MediaWorkflow("snapshot", gemini=GEMINI, youtube=YOUTUBE)
        with mock.patch.object(workflow, "_response", return_value=Response()):
            self.assertEqual(workflow._snapshot(Page()), {"text": "", "media": [], "count": 1})

    def test_local_browser_lifecycle(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        image = io.BytesIO()
        Image.new("RGB", (800, 450), "navy").save(image, format="PNG")
        encoded = base64.b64encode(image.getvalue()).decode()
        gemini_html = """
        <textarea placeholder="Enter a prompt">stale draft from a previous run</textarea><button id="send">Send</button>
        <div id="responses"></div>
        <script>
        const png = 'data:image/png;base64,IMAGE_DATA';
        function download(name, data, type) {
          const a = document.createElement('a');
          a.href = URL.createObjectURL(new Blob([data], {type}));
          a.download = name; a.click();
        }
        document.querySelector('#send').onclick = () => {
          const input = document.querySelector('textarea'), prompt = input.value;
          input.value = '';
          const response = document.createElement('model-response');
          response.style.display = 'block';
          if (prompt.includes('JSON object')) {
            response.textContent = '{"title":"Test title","description":"Test description","tags":["test"]}';
          } else if (prompt.includes('thumbnail') || prompt.includes('images')) {
            response.innerHTML = '<img width="400" src="' + png + '"><button>Download full size</button>';
            response.querySelector('button').onclick = () => {
              const bytes = Uint8Array.from(atob(png.split(',')[1]), c => c.charCodeAt(0));
              download('image.png', bytes, 'image/png');
            };
          } else if (prompt.includes('script')) {
            response.textContent = 'Script completed';
          } else if (prompt.includes('video') || prompt.includes('documentary')) {
            response.innerHTML = '<video width="400" height="220"></video><button aria-label="Download video">Download video</button>';
            response.querySelector('button').onclick = () => download('video.mp4', 'video data', 'video/mp4');
          } else { response.textContent = 'Script completed'; }
          document.querySelector('#responses').append(response);
        };
        </script>
        """.replace("IMAGE_DATA", encoded)
        youtube_html = """
        <button onclick="document.querySelector('#menu').hidden=false">Create</button>
        <button id="menu" hidden onclick="document.querySelector('#dialog').hidden=false">Upload videos</button>
        <section id="dialog" hidden>
          <input type="file" accept="video/*">
          <div id="title-textarea"><div id="textbox" contenteditable="true"></div></div>
          <div id="description-textarea"><div id="textbox" contenteditable="true"></div></div>
          <input type="file" accept="image/*">
          <button role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true')">No, it's not made for kids</button>
          <button onclick="document.querySelector('#tags').hidden=false">Show more</button>
          <div id="tags" hidden><input aria-label="Tags"></div>
          <button onclick="document.querySelector('#public').hidden=false">Next</button>
          <button id="public" hidden role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true')">Public</button>
          <button onclick="document.querySelector('#saved').hidden=false">Save</button>
          <p id="saved" hidden>Video saved</p>
        </section>
        """
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=playwright.chromium.executable_path, headless=True
            )
            context = browser.new_context(accept_downloads=True)
            pages = {}
            for service, url, html in (("gemini", GEMINI, gemini_html), ("youtube", YOUTUBE, youtube_html)):
                page = context.new_page()
                page.route("**/*", lambda route, _request, content=html: route.fulfill(
                    status=200, content_type="text/html", body=content
                ))
                page.goto(url)
                pages[service] = page
            workflow = LocalMediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE,
                                          output=folder, audience="not made for kids")
            workflow.test_pages = pages
            workflow.begin()
            workflow.execute_auto("Create a script for a new video")
            self.assertEqual(workflow.manifest["discarded_draft"], "stale draft from a previous run")
            workflow.execute_auto("Create the images")
            workflow.execute_auto(
                "Step 10: Export the final documentary – render highest available with polished sound design.",
                final=True,
            )
            self.assertTrue(workflow.manifest["upload_saved"])
            self.assertEqual(workflow.manifest["metadata"]["title"], "Test title")
            self.assertFalse(Path(workflow.manifest["thumbnail"]).exists())
            self.assertFalse(Path(workflow.manifest["video"]).exists())
            self.assertIn("thumbnail.jpg", workflow.manifest["local_cleanup"]["removed"])
            self.assertIn("video.mp4", workflow.manifest["local_cleanup"]["removed"])
            self.assertEqual(pages["youtube"].locator("#title-textarea #textbox").inner_text(), "Test title")
            # Replaying Step 26 after Studio already saved the public video
            # is a no-op success, never a duplicate upload or a retry loop.
            self.assertEqual(
                workflow.execute("upload", ""),
                workflow.manifest["studio_page"],
            )
            resumed = LocalMediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            resumed.begin(resume=True)
            self.assertTrue(resumed.manifest["upload_saved"])
            self.assertTrue((resumed.run_dir / "metadata.json").is_file())
            self.assertTrue((resumed.run_dir / "title.txt").is_file())
            context.close()
            browser.close()

    def test_stopped_task_fails_promptly_and_is_not_reused(self):
        from playwright.sync_api import sync_playwright

        prompt = "Step 26: Export the final documentary."
        html = """
        <textarea placeholder="Enter a prompt"></textarea><button id="send">Send</button>
        <div id="responses"></div>
        <script>
        let n = 0;
        document.querySelector('#send').onclick = () => {
          const input = document.querySelector('textarea'), text = input.value;
          input.value = '';
          n += 1;
          const q = document.createElement('user-query');
          q.innerHTML = '<h5 class="screen-reader-user-query-label">You said</h5><p class="query-text-line"></p>';
          q.querySelector('p').textContent = text;
          const r = document.createElement('model-response');
          if (n === 1) {
            r.innerHTML = '<div class="thinking-header">Finished thinking</div>'
              + '<remy-goal-status-footer data-test-id="remy-goal-status-footer">'
              + '<div data-test-id="status-footer" class="animate-in status-cancelled">'
              + '<div role="status" aria-label="Stopped">Stopped</div></div></remy-goal-status-footer>';
          } else {
            r.innerHTML = '<video width="400" height="220"></video><button aria-label="Download video">Download video</button>';
          }
          document.querySelector('#responses').append(q, r);
        };
        </script>
        """
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=playwright.chromium.executable_path, headless=True
            )
            context = browser.new_context()
            page = context.new_page()
            page.route("**/*", lambda route, _req: route.fulfill(
                status=200, content_type="text/html", body=html
            ))
            page.goto(GEMINI)
            # Verify non-stopped prose is not misclassified and both Gemini stop banners are detected.
            page.evaluate(
                "document.querySelector('#responses').innerHTML = '<model-response>The conveyor stopped briefly before continuing.</model-response>'"
            )
            self.assertFalse(MediaWorkflow._response_stopped(page))
            page.evaluate(
                "document.querySelector('#responses').innerHTML = '<model-response><span data-test-id=\"stopped-task-message\">You stopped this task</span></model-response>'"
            )
            self.assertTrue(MediaWorkflow._response_stopped(page))
            page.evaluate("document.querySelector('#responses').innerHTML = ''")

            workflow = LocalMediaWorkflow("stopped-turn", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.test_pages = {"gemini": page}
            workflow.begin()
            workflow._select_model = lambda current: None
            workflow.manifest["auto_step"] = {
                "prompt": prompt,
                "kind": "video",
                "injection_started": True,
                "injection_prompt": prompt,
            }
            clock = {"now": 100.0}
            def fake_monotonic():
                clock["now"] += 6.0
                return clock["now"]

            with mock.patch("media_workflow.time.monotonic", side_effect=fake_monotonic):
                with self.assertRaisesRegex(RuntimeError, "stopped the task"):
                    workflow._send(prompt, expected="video")
                self.assertNotIn("pending", workflow.manifest)
                self.assertEqual(workflow.manifest["auto_step"]["injection_user_count_before"], 1)
                # Retrying must inject a second turn rather than reusing the stopped first turn.
                text = workflow._send(prompt, expected="video")
                self.assertIn("Download video", text)
            self.assertEqual(page.locator("user-query").count(), 2)
            context.close()
            browser.close()

    def test_reused_prompt_records_active_model_on_pending(self):
        class Page:
            url = GEMINI

            def locator(self, *args, **kwargs):
                return object()

        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("reuse-model", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.begin()
            prompt = "Step 26: Export the final documentary."
            workflow.manifest["auto_step"] = {
                "prompt": prompt,
                "kind": "video",
                "injection_started": True,
                "injection_prompt": prompt,
                "injection_user_count_before": 0,
            }
            page = Page()
            workflow._page = lambda w, s, open_page=False: page
            workflow._call = lambda fn, timeout=90, service="gemini": fn(SimpleNamespace())
            workflow._visible = lambda loc: None
            workflow._stop_visible = lambda p: False
            workflow._response_stopped = lambda p, snap=None: False
            workflow._latest_user_turn = lambda p: {"prompt": prompt, "has_response": False, "turn_count": 1}
            workflow._snapshot = lambda p: {"text": "done", "media": [["VIDEO", "x.mp4"]], "count": 2}
            workflow._current_gemini_model = lambda p: "Helium"
            workflow._artifact_count = lambda p, k: 1
            workflow._quota_notice = lambda p: ""
            workflow._elicitation_visible = lambda p: False
            workflow._workspace_full_notice = lambda p: ""

            workflow.cancel.set()
            with self.assertRaisesRegex(RuntimeError, "cancelled or timed out"):
                workflow._send(prompt, expected="video")
            self.assertEqual(workflow.manifest["pending"]["model"], "Helium")
            self.assertTrue(workflow.manifest["pending"]["injection_reused"])

    def test_image_generation_limit_does_not_abort_video_export_on_neon(self):
        with tempfile.TemporaryDirectory() as folder:
            workflow = MediaWorkflow("video-image-quota", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            workflow.begin()
            prompt = "Step 26: Export the final documentary."
            page = SimpleNamespace(url=GEMINI, locator=lambda *a, **k: object())
            workflow._page = lambda w, s, open_page=False: page
            workflow._call = lambda fn, timeout=90, service="gemini": fn(SimpleNamespace())
            workflow._visible = lambda loc: None
            workflow._select_model = lambda p: None
            workflow._composer = lambda p: (_ for _ in ()).throw(AssertionError("should not inject"))
            workflow._stop_visible = lambda p: False
            workflow._response_stopped = lambda p, snap=None: False
            workflow._elicitation_visible = lambda p: False
            workflow._workspace_full_notice = lambda p: ""
            workflow._current_gemini_model = lambda p: "Neon"
            workflow._quota_notice = lambda p: "Image Generation Limit"
            workflow._artifact_count = lambda p, k: 1
            workflow._snapshot = lambda p: {"text": "Exported MP4 ready", "media": [["VIDEO", "v.mp4"]], "count": 1}
            workflow._stop_generation = mock.Mock(side_effect=AssertionError("must not stop Neon video export"))
            workflow.manifest["pending"] = {
                "prompt": prompt,
                "before": {"text": "", "media": [], "count": 0},
                "url": GEMINI,
                "model": "Neon",
                "injection_verified": True,
            }
            clock = {"now": 10.0}
            def fake_monotonic():
                clock["now"] += 6.0
                return clock["now"]

            with mock.patch("media_workflow.time.monotonic", side_effect=fake_monotonic):
                text = workflow._send(prompt, expected="video")
            self.assertEqual(text, "Exported MP4 ready")
            workflow._stop_generation.assert_not_called()


if __name__ == "__main__":
    unittest.main()
