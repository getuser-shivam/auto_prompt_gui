"""Isolated media lifecycle tests using local, synthetic browser pages."""

import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from media_workflow import MediaWorkflow, channel_id, infer_media_step, media_url, parse_metadata
from workflow_engine import Workflow, WorkflowEngine, WorkflowStep


CHANNEL = "UC" + "a" * 22
YOUTUBE = "https://studio.youtube.com/channel/" + CHANNEL
GEMINI = "https://gemini.google.com/app/mock"


class LocalMediaWorkflow(MediaWorkflow):
    def _call(self, fn, timeout=90, service="gemini"):
        return fn(SimpleNamespace(pages=self.test_pages))

    def _page(self, worker, service, open_page=False):
        return worker.pages[service]


class MediaTests(unittest.TestCase):
    def test_media_browser_selection(self):
        edge = MediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, browser="Edge")
        chrome = MediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, browser="Chrome")
        self.assertEqual(edge.browser, "Edge")
        self.assertEqual(chrome.browser, "Chrome")
        with self.assertRaises(ValueError):
            MediaWorkflow("test", browser="Unknown")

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
        self.assertEqual(infer_media_step("Upload the video"), "upload")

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

    def test_local_browser_lifecycle(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        image = io.BytesIO()
        Image.new("RGB", (800, 450), "navy").save(image, format="PNG")
        encoded = base64.b64encode(image.getvalue()).decode()
        gemini_html = """
        <textarea placeholder="Enter a prompt"></textarea><button id="send">Send</button>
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
          } else if (prompt.includes('video')) {
            response.innerHTML = '<video width="400" height="220"></video><button>Download video</button>';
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
          <button onclick="document.querySelector('#private').hidden=false">Next</button>
          <button id="private" hidden role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true')">Private</button>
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
            workflow.execute_auto("Create the images")
            workflow.execute_auto("Create the video", final=True)
            self.assertTrue(workflow.manifest["upload_saved"])
            self.assertEqual(workflow.manifest["metadata"]["title"], "Test title")
            self.assertTrue(Path(workflow.manifest["thumbnail"]).is_file())
            self.assertTrue(Path(workflow.manifest["video"]).is_file())
            self.assertEqual(pages["youtube"].locator("#title-textarea #textbox").inner_text(), "Test title")
            with self.assertRaisesRegex(RuntimeError, "already started"):
                workflow.execute("upload", "")
            resumed = LocalMediaWorkflow("test", gemini=GEMINI, youtube=YOUTUBE, output=folder)
            resumed.begin(resume=True)
            self.assertTrue(resumed.manifest["upload_saved"])
            self.assertTrue((resumed.run_dir / "metadata.json").is_file())
            self.assertTrue((resumed.run_dir / "title.txt").is_file())
            context.close()
            browser.close()


if __name__ == "__main__":
    unittest.main()
