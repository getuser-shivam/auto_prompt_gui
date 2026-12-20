"""Gemini and YouTube Studio media workflows using visible browser controls."""

import atexit
import json
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright_browser_manager import PlaywrightWorker


GEMINI_HOME = "https://gemini.google.com/app"
YOUTUBE_HOME = "https://studio.youtube.com/"
MEDIA_EDITORS = ("gemini", "youtube_studio")
MEDIA_BROWSERS = {"Edge": "msedge", "Chrome": "chrome"}
_workers = {}
_worker_lock = threading.Lock()


def infer_media_step(prompt):
    """Classify the requested output from the instruction's first creation request."""
    text = (prompt or "").casefold()
    patterns = (
        ("script", r"\b(?:write|create|prepare|draft|generate|develop)\s+(?:(?:a|an|the|new|video|full|detailed)\s+)*(?:script|script outline)\b"),
        ("image", r"\b(?:create|generate|make|design|produce|prepare)\s+(?:(?:a|an|the|new|video|cover|youtube|illustrated)\s+)*(?:images?|illustrations?|visuals?|thumbnails?)\b"),
        ("video", r"\b(?:create|generate|make|produce|render)\s+(?:(?:a|an|the|new|final|full|documentary|youtube)\s+)*videos?\b"),
        ("upload", r"\b(?:upload|publish)\s+(?:(?:a|an|the|final|finished|completed)\s+)*(?:video|package)\b"),
    )
    matches = [(m.start(), kind) for kind, pattern in patterns if (m := re.search(pattern, text))]
    if matches:
        return min(matches)[1]
    if re.search(r"\b(script|screenplay|storyboard)\b", text):
        return "script"
    if re.search(r"\b(thumbnail|images?|illustrations?|visuals?)\b", text):
        return "image"
    if re.search(r"\bvideo\b", text) and re.search(r"\b(create|generate|render|produce|make)\b", text):
        return "video"
    return "prompt"


def media_url(value, service):
    """Accept only the service's own HTTPS pages."""
    value = (value or "").strip()
    parsed = urlsplit(value)
    host = "gemini.google.com" if service == "gemini" else "studio.youtube.com"
    if (parsed.scheme != "https" or parsed.netloc.lower() not in (host, host + ":443")
            or re.search(r"[\s\\\x00-\x1f\x7f]", value)):
        raise ValueError(f"Enter a full https://{host}/ URL.")
    if service == "gemini" and not (parsed.path == "/app" or parsed.path.startswith("/app/")):
        raise ValueError("Enter a Gemini chat URL starting with https://gemini.google.com/app.")
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, parsed.fragment))


def channel_id(url):
    match = re.search(r"(?:^|/)channel/(UC[\w-]{22})(?:/|$)", urlsplit(url).path)
    return match.group(1) if match else ""


def default_output(name):
    safe = re.sub(r'[^\w .-]+', "_", name, flags=re.UNICODE).strip(" ._") or "workflow"
    return Path.home() / "Downloads" / "Gemini" / safe[:80]


def _get_worker(browser):
    with _worker_lock:
        worker = _workers.get(browser)
        if worker is None or not worker.is_alive():
            worker = PlaywrightWorker()
            worker.start()
            _workers[browser] = worker
        return worker


def _close_worker():
    for worker in _workers.values():
        worker._q.put(None)


atexit.register(_close_worker)


def parse_metadata(text):
    """Read a JSON object from a Gemini response or a local metadata file."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text or ""):
        try:
            obj, _ = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("title"), str) and isinstance(obj.get("description"), str):
            title, description = obj["title"].strip(), obj["description"].strip()
            tags = obj.get("tags", [])
            if not title or len(title) > 100 or not description or len(description) > 5000:
                raise ValueError("Metadata requires a title of 1–100 characters and a description of 1–5000 characters.")
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise ValueError("Metadata tags must be a list of strings.")
            return {"title": title, "description": description, "tags": [t.strip() for t in tags if t.strip()]}
    raise ValueError("No JSON object with title and description was found in the response.")


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def prepare_thumbnail(source, destination):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError("Install Pillow to prepare YouTube thumbnails.") from exc
    with Image.open(source) as image:
        image = ImageOps.fit(image.convert("RGB"), (1280, 720), method=Image.Resampling.LANCZOS)
        for quality in (92, 85, 75, 60, 45):
            image.save(destination, "JPEG", quality=quality, optimize=True)
            if destination.stat().st_size <= 2 * 1024 * 1024:
                return
    raise ValueError("Could not prepare a thumbnail below 2 MB.")


class MediaWorkflow:
    """Owns one workflow's browser tabs and its persistent media manifest."""

    def __init__(self, session_id, gemini=GEMINI_HOME, youtube=YOUTUBE_HOME,
                 output=None, model="", audience="", status=None, cancel=None, browser="Chrome"):
        self.session_id = session_id
        self.gemini = media_url(gemini, "gemini")
        self.youtube = media_url(youtube, "youtube")
        self.output = Path(output or default_output(session_id)).expanduser().resolve()
        self.model = (model or "").strip()
        self.audience = audience
        if browser not in MEDIA_BROWSERS:
            raise ValueError("Select Edge or Chrome for the media browser.")
        self.browser = browser
        self.status = status or (lambda *_: None)
        self.cancel = cancel or threading.Event()
        self.run_dir = None
        self.manifest = {}

    def begin(self, resume=False):
        pointer = self.output / "latest.json"
        if resume and not pointer.exists():
            raise RuntimeError("The previous media run cannot be found. Start a new run explicitly.")
        if resume and pointer.exists():
            name = json.loads(pointer.read_text(encoding="utf-8"))["run"]
            if not isinstance(name, str) or Path(name).name != name:
                raise ValueError("Invalid media run folder.")
            self.run_dir = self.output / name
            self.manifest = json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))
            if self.manifest.get("gemini_url") != self.gemini or self.manifest.get("youtube_url") != self.youtube:
                raise RuntimeError("The previous run used different media URLs. Start a new run after reviewing it.")
            return
        self.output.mkdir(parents=True, exist_ok=True)
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.run_dir = self.output / name
        self.run_dir.mkdir()
        self.manifest = {"gemini_url": self.gemini, "youtube_url": self.youtube}
        self._save()
        _write_json(pointer, {"run": name})

    def _save(self):
        _write_json(self.run_dir / "manifest.json", self.manifest)

    def _session_key(self, service):
        return f"{self.session_id}:media:{service}"

    def _browser_session(self, service):
        from playwright_browser_manager import get_playwright_manager
        return get_playwright_manager(self._session_key(service))

    def _call(self, fn, timeout=90, service="gemini"):
        """Run against the shared, authenticated browser connection."""
        return self._browser_session(service)._execute(fn, timeout=timeout)

    def _ensure_active(self):
        if self.cancel.is_set():
            raise RuntimeError("Media workflow cancelled. Review the browser before resuming.")

    def _context(self, worker):
        if worker.context is None:
            raise RuntimeError(
                "No authenticated browser is connected. Enable remote debugging in the signed-in browser, "
                "then click Connect / Open Media again."
            )
        return worker.context

    def _page(self, worker, service, open_page=False):
        if worker.context is None and not open_page:
            raise RuntimeError("Connect / Open Media before running this workflow.")
        context = self._context(worker)
        key = self._session_key(service)
        page = worker.pages.get(key)
        url = self.gemini if service == "gemini" else self.youtube
        if page is None or page.is_closed():
            if not open_page:
                raise RuntimeError("Connect / Open Media before running this workflow.")
            page = context.new_page()
            worker.pages[key] = page
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        elif open_page and not (page.url == url or page.url.startswith(url.rstrip("/") + "/")
                                  or (url == GEMINI_HOME and page.url.startswith(GEMINI_HOME))):
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        if not open_page:
            actual = urlsplit(page.url)
            target = urlsplit(url)
            if actual.scheme != "https" or actual.netloc.lower() != target.netloc.lower():
                raise RuntimeError(f"The {service} tab left the configured service. Reconnect before continuing.")
            if service == "gemini" and target.path != "/app" and actual.path != target.path:
                raise RuntimeError("The Gemini tab no longer matches the configured chat.")
        return page

    def connect(self, service):
        url = self.gemini if service == "gemini" else self.youtube
        session = self._browser_session(service)
        if not session.connect_cdp_url(url, create_if_missing=True, browser=self.browser):
            raise RuntimeError(
                f"Could not attach to the signed-in {self.browser} browser. Open the browser's "
                "remote-debugging page, enable remote debugging, approve the one-time "
                "'Allow remote debugging' prompt if shown, and click Connect / Open Media again."
            )
        self._call(lambda w: self._page(w, service).bring_to_front(), timeout=20, service=service)
        return f"Connected to the signed-in browser at {url}."

    @staticmethod
    def _visible(locator):
        for item in locator.all():
            if item.is_visible() and item.is_enabled():
                return item
        return None

    @staticmethod
    def _response(page):
        for selector in ("model-response", ".model-response-text", ".response-container"):
            matches = page.locator(selector)
            if matches.count():
                return matches.last
        return None

    @staticmethod
    def _composer(page):
        for selector in ('rich-textarea [contenteditable="true"]',
                         '[contenteditable="true"][role="textbox"]', 'textarea[placeholder*="prompt" i]'):
            found = MediaWorkflow._visible(page.locator(selector))
            if found is not None:
                return found
        raise RuntimeError("Gemini chat input is unavailable. Open the chat and sign in if needed.")

    @staticmethod
    def _stop_visible(page):
        return MediaWorkflow._visible(page.get_by_role("button", name=re.compile(r"stop (response|generating|generation)", re.I))) is not None

    @staticmethod
    def _selected(control):
        return control.evaluate("""el => {
            const node = el.closest('[role="radio"], input[type="radio"], ytcp-radio-button, tp-yt-paper-radio-button') || el;
            return node.checked === true || node.getAttribute('aria-checked') === 'true'
                || node.hasAttribute('checked');
        }""")

    def _select_model(self, page):
        if not self.model:
            return
        wanted = re.compile(r"\b" + re.escape(self.model) + r"\b", re.I)
        current = self._visible(page.get_by_role("button", name=wanted))
        if current is not None:
            return
        picker = self._visible(page.get_by_role("button", name=re.compile(r"model|\b(Neon|Helium|Fast|Thinking|Pro)\b", re.I)))
        if picker is None:
            raise RuntimeError(f"Gemini model picker was not found for {self.model}.")
        picker.click()
        option = self._visible(page.get_by_role("menuitem", name=wanted))
        if option is None:
            option = self._visible(page.get_by_role("option", name=wanted))
        if option is None:
            option = self._visible(page.get_by_text(wanted, exact=False))
        if option is None:
            raise RuntimeError(f"The requested Gemini model {self.model} is not available in the picker.")
        option.click()
        if self._visible(page.get_by_role("button", name=wanted)) is None:
            raise RuntimeError(f"Could not verify the selected Gemini model {self.model}.")

    def _snapshot(self, page):
        response = self._response(page)
        if response is None:
            return {"text": "", "media": []}
        return {
            "text": response.inner_text(),
            "media": response.locator("video, img").evaluate_all(
                "els => els.map(el => [el.tagName, el.currentSrc || el.src || ''])"
            ),
        }

    def _artifact_count(self, page, kind):
        response = self._response(page)
        if response is None:
            return 0
        if kind == "video":
            videos = sum(item.is_visible() for item in response.locator("video").all())
            if videos:
                return videos
            return sum(item.is_visible() for item in response.locator(
                'button[aria-label*="download video" i], a[download][href*=".mp4" i]'
            ).all())
        return sum(
            item.is_visible() and item.evaluate("el => el.complete && el.naturalWidth >= 256")
            for item in response.locator("img").all()
        )

    def _send(self, prompt, expected=None):
        if not prompt.strip():
            raise ValueError("Enter a Gemini prompt for this step.")
        def submit(w):
            page = self._page(w, "gemini")
            pending = self.manifest.get("pending")
            if pending:
                original = urlsplit(pending["url"])
                current = urlsplit(page.url)
                same_chat = pending["url"] == page.url or (
                    original.path == "/app" and current.netloc == original.netloc
                    and current.path.startswith("/app/")
                )
                if pending["prompt"] != prompt or not same_chat:
                    raise RuntimeError("A previous Gemini prompt is unresolved. Review the chat before starting a new run.")
                return pending["before"]
            if self._stop_visible(page):
                raise RuntimeError("Gemini is still generating. Wait before sending another prompt.")
            self._select_model(page)
            before = self._snapshot(page)
            composer = self._composer(page)
            if (composer.inner_text() if composer.get_attribute("contenteditable") == "true" else composer.input_value()).strip():
                raise RuntimeError("Gemini has an unsent draft. Clear it before running this step.")
            composer.fill(prompt)
            self._ensure_active()
            self.manifest["pending"] = {"prompt": prompt, "before": before, "url": page.url}
            self._save()
            send = self._visible(page.get_by_role("button", name=re.compile(r"^send( message| prompt)?$", re.I)))
            if send is not None:
                send.click()
            else:
                composer.press("Enter")
            return before
        before = self._call(submit)
        deadline = time.monotonic() + 3600
        last = None
        stable_since = time.monotonic()
        next_status = time.monotonic() + 30
        while time.monotonic() < deadline and not self.cancel.is_set():
            def read(w):
                page = self._page(w, "gemini")
                busy = self._stop_visible(page) or self._visible(
                    page.locator('[role="progressbar"], mat-progress-spinner, mat-spinner')
                ) is not None
                return (self._snapshot(page), busy, self._artifact_count(page, expected) if expected else 1)
            snapshot, busy, artifacts = self._call(read)
            if snapshot != last or busy:
                last, stable_since = snapshot, time.monotonic()
            if (snapshot != before and (snapshot["text"] or snapshot["media"]) and not busy and artifacts
                    and time.monotonic() - stable_since >= 5):
                self.manifest["last_response"] = snapshot["text"]
                if snapshot["text"]:
                    responses = self.manifest.setdefault("responses", [])
                    filename = f"response-{len(responses) + 1:03d}.txt"
                    (self.run_dir / filename).write_text(snapshot["text"], encoding="utf-8")
                    responses.append(filename)
                self.manifest.pop("pending", None)
                self._save()
                return snapshot["text"]
            if time.monotonic() >= next_status:
                self.status("waiting", f"Waiting for Gemini {expected or 'response'} · {int(3600 - (deadline - time.monotonic()))}s elapsed")
                next_status = time.monotonic() + 30
            self.cancel.wait(1)
        raise RuntimeError("Gemini response was cancelled or timed out. The prompt was not resent.")

    def _download(self, kind, index=-1):
        def save(w):
            page = self._page(w, "gemini")
            response = self._response(page)
            if response is None:
                raise RuntimeError("No Gemini response is available to download.")
            media = response.locator("video" if kind == "video" else "img")
            candidates = [item for item in media.all() if item.is_visible()]
            if kind != "video":
                candidates = [item for item in candidates if item.evaluate("el => el.naturalWidth >= 256")]
            direct_video = self._visible(response.locator(
                'button[aria-label*="download video" i], a[download][href*=".mp4" i]'
            )) if kind == "video" else None
            if not candidates and direct_video is None:
                raise RuntimeError(f"The latest Gemini response has no visible {kind}.")
            if candidates:
                if not -len(candidates) <= index < len(candidates):
                    raise RuntimeError(f"The requested {kind} is no longer visible.")
                candidates[index].hover(timeout=5000)
            label = r"download video" if kind == "video" else r"download (full size|image)"
            button = direct_video or self._visible(response.get_by_role("button", name=re.compile(label, re.I)))
            if button is None and kind == "video":
                share = self._visible(response.get_by_role("button", name=re.compile(r"^share", re.I)))
                if share is not None:
                    share.click()
                    button = self._visible(page.get_by_role("button", name=re.compile(label, re.I)))
            if button is None:
                raise RuntimeError(f"Gemini's {kind} download control was not found.")
            with page.expect_download(timeout=60000) as info:
                self._ensure_active()
                button.click(no_wait_after=True)
            download = info.value
            ext = Path(download.suggested_filename).suffix.lower()
            allowed = (".mp4", ".webm", ".mov") if kind == "video" else (".png", ".jpg", ".jpeg", ".webp")
            if ext not in allowed:
                raise ValueError(f"Unexpected {kind} download format {ext}.")
            path = self.run_dir / (kind + ext if kind == "video" else kind + "-source" + ext)
            if path.exists():
                path = self.run_dir / (kind + "-" + uuid.uuid4().hex[:6] + ext)
            download.save_as(path)
            return path
        path = self._call(save, timeout=180)
        if kind == "thumbnail":
            destination = self.run_dir / "thumbnail.jpg"
            if destination.exists():
                destination = self.run_dir / ("thumbnail-" + uuid.uuid4().hex[:6] + ".jpg")
            prepare_thumbnail(path, destination)
            path = destination
        self.manifest[kind] = str(path)
        self._save()
        return str(path)

    def _upload(self):
        if self.manifest.get("upload_started"):
            raise RuntimeError("An upload already started for this package. Review YouTube Studio before retrying.")
        expected = channel_id(self.youtube)
        if self.audience not in ("made for kids", "not made for kids"):
            raise ValueError("Choose the video's audience before uploading.")
        video = Path(self.manifest.get("video", ""))
        thumbnail = Path(self.manifest.get("thumbnail", ""))
        if not video.is_file() or not thumbnail.is_file():
            raise ValueError("Save the video and thumbnail before uploading.")
        metadata = parse_metadata(json.dumps(self.manifest.get("metadata", {})))
        def upload(w):
            self._ensure_active()
            page = self._page(w, "youtube", True)
            if not channel_id(page.url):
                page.wait_for_url(re.compile(r"https://studio\.youtube\.com/channel/UC[\w-]{22}"), timeout=30000)
            actual = channel_id(page.url)
            if not actual or (expected and actual != expected):
                raise RuntimeError("YouTube Studio did not open the configured channel.")
            saved_channel = self.manifest.get("channel_id")
            if saved_channel and saved_channel != actual:
                raise RuntimeError("The YouTube channel changed during this run.")
            self.manifest["channel_id"] = actual
            create = self._visible(page.get_by_role("button", name=re.compile(r"^create$", re.I)))
            if create is None:
                raise RuntimeError("YouTube Studio Create button was not found.")
            create.click()
            menu = self._visible(page.get_by_text(re.compile(r"^Upload videos?$", re.I)))
            if menu is None:
                raise RuntimeError("YouTube Studio Upload videos option was not found.")
            menu.click()
            file_input = page.locator('input[type="file"][accept*="video"]').first
            file_input.wait_for(state="attached", timeout=15000)
            self.manifest["upload_started"] = True
            self._save()
            self._ensure_active()
            file_input.set_input_files(str(video))
            title = page.locator("#title-textarea #textbox").first
            title.wait_for(state="visible", timeout=30000)
            title.fill(metadata["title"])
            page.locator("#description-textarea #textbox").first.fill(metadata["description"])
            thumb = page.locator('input[type="file"][accept*="image"]').first
            thumb.wait_for(state="attached", timeout=15000)
            thumb.set_input_files(str(thumbnail))
            audience_text = "Yes, it's made for kids" if self.audience == "made for kids" else "No, it's not made for kids"
            radio = self._visible(page.get_by_text(audience_text, exact=False))
            if radio is None:
                raise RuntimeError("Could not find the audience choice in YouTube Studio.")
            radio.click()
            if not self._selected(radio):
                raise RuntimeError("YouTube Studio did not confirm the audience choice.")
            if metadata["tags"]:
                more = self._visible(page.get_by_text(re.compile(r"^Show more$", re.I)))
                if more is not None:
                    more.click()
                tags = self._visible(page.locator('input[aria-label*="tags" i], #tags-container input'))
                if tags is None:
                    raise RuntimeError("Could not find the YouTube tags field.")
                tags.fill(", ".join(metadata["tags"]))
                tags.press("Enter")
            for _ in range(3):
                self._ensure_active()
                private = self._visible(page.get_by_text(re.compile(r"^Private$", re.I)))
                if private is not None:
                    break
                nxt = self._visible(page.get_by_role("button", name=re.compile(r"^Next$", re.I)))
                if nxt is None:
                    raise RuntimeError("YouTube Studio is waiting for an additional upload choice.")
                nxt.click(timeout=120000)
                time.sleep(1)
            private = self._visible(page.get_by_text(re.compile(r"^Private$", re.I)))
            if private is None:
                raise RuntimeError("Could not verify private visibility.")
            private.click()
            if not self._selected(private):
                raise RuntimeError("YouTube Studio did not confirm private visibility.")
            save = self._visible(page.get_by_role("button", name=re.compile(r"^(Save|Done)$", re.I)))
            if save is None:
                raise RuntimeError("YouTube Studio Save is not ready. Review the upload dialog.")
            self._ensure_active()
            save.click(timeout=120000)
            confirmation = page.get_by_text(re.compile(r"^(Video saved|Video uploaded|Changes saved)$", re.I))
            confirmation.first.wait_for(state="visible", timeout=120000)
            return page.url
        url = self._call(upload, timeout=600, service="youtube")
        self.manifest["upload_saved"] = True
        self.manifest["studio_page"] = url
        self._save()
        return "YouTube Studio private save submitted. Check Studio for processing status."

    def _finish_video(self, state):
        """Collect the remaining upload information after Gemini creates the video."""
        if not self.manifest.get("video"):
            return
        if not self.manifest.get("metadata"):
            try:
                metadata = parse_metadata(state.get("response", ""))
            except ValueError:
                response = self._send(
                    'Using the script and completed video in this conversation, return only a JSON object '
                    'with "title", "description", and "tags" (an array of strings) for YouTube.'
                )
                metadata = parse_metadata(response)
            self.manifest["metadata"] = metadata
            _write_json(self.run_dir / "metadata.json", metadata)
            (self.run_dir / "title.txt").write_text(metadata["title"], encoding="utf-8")
            (self.run_dir / "description.txt").write_text(metadata["description"], encoding="utf-8")
            self._save()
        if not self.manifest.get("thumbnail"):
            if not state.get("thumbnail_ready"):
                self._send(
                    "Create a 16:9 YouTube thumbnail image for this video titled "
                    + self.manifest["metadata"]["title"] + ". Return the finished image.",
                    expected="image",
                )
                state["thumbnail_ready"] = True
                self._save()
            self._download("thumbnail")
        self._upload()

    def execute_auto(self, prompt, final=False, service="gemini"):
        """Run an authored step and collect its outputs without action selectors."""
        if self.run_dir is None:
            raise RuntimeError("Start or resume the media workflow first.")
        self._ensure_active()
        if service == "youtube":
            if not final:
                return "Waiting for the final YouTube step."
            if not self.manifest.get("video"):
                candidate = Path(prompt.strip()).expanduser() if prompt.strip() else self.output
                try:
                    folder = str(candidate if candidate.is_dir() else self.output)
                except OSError:
                    folder = str(self.output)
                pointer = Path(folder).expanduser() / "latest.json"
                if pointer.is_file():
                    run = json.loads(pointer.read_text(encoding="utf-8"))["run"]
                    if not isinstance(run, str) or Path(run).name != run:
                        raise ValueError("Invalid media run folder.")
                    folder = str(pointer.parent / run)
                self.execute("load_package", folder)
            return self._upload() if final else "Media package loaded."

        kind = infer_media_step(prompt)
        state = self.manifest.get("auto_step")
        if state and (state.get("prompt") != prompt or state.get("kind") != kind):
            raise RuntimeError("A previous media step is unresolved. Review the run before continuing.")
        if not state:
            state = {"prompt": prompt, "kind": kind}
            self.manifest["auto_step"] = state
            self._save()
        if kind != "upload" and "response" not in state:
            expected = kind if kind in ("image", "video") else None
            state["response"] = self._send(prompt, expected=expected)
            self._save()
        if kind == "image" and not state.get("downloaded"):
            count = self._call(lambda w: self._artifact_count(self._page(w, "gemini"), "image"))
            if not count:
                raise RuntimeError("Gemini did not expose a downloadable image.")
            images = state.setdefault("images", [])
            for index in range(len(images), count):
                images.append(self._download("image", index))
                self._save()
            if re.search(r"\bthumbnail", prompt, re.I):
                destination = self.run_dir / "thumbnail.jpg"
                prepare_thumbnail(Path(images[-1]), destination)
                self.manifest["thumbnail"] = str(destination)
            state["downloaded"] = True
            self._save()
        if kind == "video" and not state.get("downloaded"):
            self._download("video")
            state["downloaded"] = True
            self._save()
        if kind == "upload" or (final and self.manifest.get("video")):
            self._finish_video(state)
        self.manifest.pop("auto_step", None)
        self._save()
        return f"Gemini {kind} step completed." if kind != "upload" else "Video uploaded privately."

    def execute(self, action, prompt):
        if self.run_dir is None:
            raise RuntimeError("Start or resume the media workflow first.")
        if self.cancel.is_set():
            raise RuntimeError("Media workflow cancelled.")
        self.status("waiting", f"Media step {action} · {self.run_dir}")
        if action == "prompt":
            self._send(prompt)
            return "Gemini response completed."
        if action == "metadata":
            text = self._send(prompt + '\nReturn only a JSON object with "title", "description", and "tags" (an array of strings).')
            self.manifest["metadata"] = parse_metadata(text)
            _write_json(self.run_dir / "metadata.json", self.manifest["metadata"])
            (self.run_dir / "title.txt").write_text(self.manifest["metadata"]["title"], encoding="utf-8")
            (self.run_dir / "description.txt").write_text(self.manifest["metadata"]["description"], encoding="utf-8")
            self._save()
            return "Video metadata saved."
        if action == "load_package":
            folder = Path(prompt.strip()).expanduser().resolve()
            metadata = parse_metadata((folder / "metadata.json").read_text(encoding="utf-8"))
            manifest_file = folder / "manifest.json"
            manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.exists() else {}
            def local_file(key):
                value = manifest.get(key)
                if not value:
                    return None
                candidate = Path(value).resolve()
                return candidate if candidate.parent == folder and candidate.is_file() else None
            video, thumbnail = local_file("video"), local_file("thumbnail")
            videos = [video] if video else [p for p in folder.iterdir() if p.suffix.lower() in (".mp4", ".webm", ".mov")]
            thumbs = [thumbnail] if thumbnail else [p for p in folder.iterdir() if p.name.lower() in ("thumbnail.jpg", "thumbnail.png")]
            if len(videos) != 1 or len(thumbs) != 1:
                raise ValueError("Package must contain one video and thumbnail.jpg or thumbnail.png.")
            self.manifest.update(video=str(videos[0]), thumbnail=str(thumbs[0]), metadata=metadata)
            self._save()
            return "Media package loaded."
        if action in ("save_thumbnail", "save_video"):
            return "Saved " + self._download(action.removeprefix("save_"))
        if action == "upload":
            return self._upload()
        raise ValueError(f"Unknown media action {action}.")
