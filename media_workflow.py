"""Gemini and YouTube Studio media workflows using visible browser controls."""

import atexit
import base64
import hashlib
import json
import re
import shutil
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright_browser_manager import PlaywrightWorker


GEMINI_HOME = "https://gemini.google.com/app"
YOUTUBE_HOME = "https://studio.youtube.com/"
MEDIA_EDITORS = ("gemini", "youtube_studio")
MEDIA_BROWSERS = {"Edge": "msedge", "Chrome": "chrome"}
MEDIA_PRIMARY_MODEL = "Neon"
MEDIA_FALLBACK_MODEL = "Helium"
MEDIA_SERIES_NAME = "कालदृष्टि Documentary"
MEDIA_SERIES_RULES = (
    "Continuing our कालदृष्टि documentary series. Please follow all my saved "
    "production rules: channel intro at the beginning and end, a brief energetic "
    "spoken warmup, rich music/SFX, channel outro at the end, no external links "
    "in the description, and clean up old files after export."
)
# Gemini can leave a long-running generation visually unchanged while its
# backend completes.  Refresh the same chat every three minutes during a wait
# so the runner re-reads the authoritative state without resending the prompt.
MEDIA_REFRESH_INTERVAL = 180.0
_workers = {}
_worker_lock = threading.Lock()


def infer_media_step(prompt):
    """Classify the requested output from the instruction's first creation request."""
    text = (prompt or "").casefold()
    # A final production instruction often says "export the final
    # documentary" or "render the highest available" without literally saying
    # "create a video".  Treat that terminal render as a video artifact so the
    # final-step hook downloads it, builds metadata/thumbnail, and uploads it
    # to YouTube instead of recording only a text response.
    if re.search(r"\b(?:export|render)\b", text) and re.search(
        r"\b(?:final|finished|complete|documentary|video|film)\b", text
    ):
        return "video"
    # Quality-control/review instructions can mention "image effects" or
    # "frames" without asking Gemini to create an image artifact.  Handle
    # those as text responses before the broad image-word fallback below.
    if re.search(r"\b(?:review|audit|identify|analy[sz]e|suggest|verify|inspect)\b", text) and re.search(
        r"\b(?:frames?|shaky|misalign|jitter|effect|transition|quality)\b", text
    ):
        return "prompt"
    # A visual-production checklist is a written planning artifact, even when
    # it contains phrases such as "generate" and "image-generation prompt".
    # Do not wait for a downloadable image that Gemini will never attach.
    if (
        re.search(r"\b(?:visual production|shot list|storyboard|checkpoints?)\b", text)
        and re.search(
            r"\b(?:checkpoint|timestamp|narration|visual objective|camera angle|list|plan|outline)\b",
            text,
        )
    ):
        return "prompt"
    patterns = (
        # Keep script/planning steps ahead of a later phrase such as "do not
        # produce the final video".  The bounded gap handles natural wording
        # like "prepare a detailed 12-minute narration script" without
        # classifying the step as a video render.
        ("script", r"\b(?:write|create|prepare|draft|generate|develop)\b.{0,100}\b(?:script|script outline)\b"),
        ("image", r"\b(?:create|generate|make|design|produce|prepare)\b.{0,100}\b(?:images?|illustrations?|visuals?|thumbnails?)\b"),
        ("video", r"\b(?:create|generate|make|produce|render)\s+(?:(?:a|an|the|new|final|full|documentary|youtube)\s+)*videos?\b"),
        ("upload", r"\b(?:upload|publish)\b.{0,100}\b(?:video|mp4|package)\b"),
    )
    matches = [(m.start(), kind) for kind, pattern in patterns if (m := re.search(pattern, text))]
    if matches:
        return min(matches)[1]
    if re.search(r"\b(script|screenplay|storyboard)\b", text):
        return "script"
    # Production-planning steps often mention images/visuals but ask for a
    # written plan (camera moves, sync, editing, sound, validation). They do
    # not produce a downloadable image, so completion must rely on the final
    # response rather than an artifact count.
    if re.search(
        r"\b(?:apply|assign|synchroni[sz]e|align|edit|arrange|preserve|perform|review|conduct|verify|inspect|identify|suggest|validate|design)\b",
        text,
    ) and re.search(
        r"\b(?:image|visual|frame|motion|camera|narration|video|checkpoint|scene|sound|audio|transition)\b",
        text,
    ):
        return "prompt"
    if re.search(r"\b(?:create|generate|make|produce|prepare)\b", text) and re.search(
        r"\b(?:thumbnail|images?|illustrations?|visuals?)\b", text
    ):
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


def _normalize_youtube_tags(tags, max_chars=450):
    """Keep authored tags in order while staying safely below Studio's cap.

    YouTube counts the complete comma-separated field, including separators,
    and its UI can count UTF-16 characters differently from Python codepoints.
    A 450-character budget leaves room for that difference and avoids the
    disabled Next button seen when Gemini returns an overlong tag list.
    """
    kept = []
    for raw in tags:
        tag = raw.strip()
        if not tag:
            continue
        candidate = ", ".join((*kept, tag))
        if len(candidate.encode("utf-16-le")) // 2 > max_chars:
            continue
        kept.append(tag)
    return kept


def parse_metadata(text):
    """Read a JSON object from a Gemini response or a local metadata file."""
    decoder = json.JSONDecoder()
    text = text or ""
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
            return {"title": title, "description": description, "tags": _normalize_youtube_tags(tags)}

    # Gemini occasionally returns an almost-valid JSON object with unescaped
    # double quotes in the description (for example, a quoted channel slogan).
    # Recover only the three explicit fields and use the next known field as a
    # boundary, so quotes inside the description do not truncate it.
    def delimited_json_string(name, next_name):
        start = re.search(r'"' + re.escape(name) + r'"\s*:\s*"', text)
        if not start:
            return None
        end = re.search(r'"\s*,\s*"' + re.escape(next_name) + r'"\s*:', text[start.end():])
        if not end:
            return None
        raw = text[start.end():start.end() + end.start()]
        escaped = []
        index = 0
        while index < len(raw):
            char = raw[index]
            if char == "\\":
                if index + 1 < len(raw) and raw[index + 1] in '"\\/bfnrtu':
                    escaped.extend((char, raw[index + 1]))
                else:
                    escaped.append("\\\\")
                    if index + 1 < len(raw):
                        escaped.append(raw[index + 1])
                index += 2
                continue
            if char == '"':
                escaped.append('\\"')
            elif char == "\n":
                escaped.append("\\n")
            elif char == "\r":
                escaped.append("\\r")
            elif char == "\t":
                escaped.append("\\t")
            else:
                escaped.append(char)
            index += 1
        try:
            return json.loads('"' + "".join(escaped) + '"')
        except ValueError:
            return None

    relaxed_title = delimited_json_string("title", "description")
    relaxed_description = delimited_json_string("description", "tags")
    tags_field = re.search(r'"tags"\s*:\s*', text)
    if relaxed_title is not None and relaxed_description is not None and tags_field:
        try:
            relaxed_tags, _ = decoder.raw_decode(text[tags_field.end():])
        except ValueError:
            relaxed_tags = None
        if isinstance(relaxed_tags, list) and all(isinstance(tag, str) for tag in relaxed_tags):
            title, description = relaxed_title.strip(), relaxed_description.strip()
            if not title or len(title) > 100 or not description or len(description) > 5000:
                raise ValueError("Metadata requires a title of 1–100 characters and a description of 1–5000 characters.")
            return {
                "title": title,
                "description": description,
                "tags": _normalize_youtube_tags(relaxed_tags),
            }

    # Gemini's structured-response renderer sometimes turns a JSON block into
    # a tree view in the accessible text ("Copy path", then ``title: "..."``
    # on separate lines).  It is still an authored metadata response, but no
    # longer a byte-for-byte JSON object.  Recover the three known fields only;
    # do not infer metadata from unrelated prose.
    def quoted_field(name, source):
        match = re.search(r"\b" + re.escape(name) + r"\s*:\s*(\"(?:\\.|[^\"\\])*\")", source, re.S)
        if not match:
            return None
        try:
            return json.loads(match.group(1))
        except ValueError:
            return None

    title = quoted_field("title", text or "")
    description = quoted_field("description", text or "")
    tags_start = re.search(r"\btags\s*:", text or "", re.I)
    if title and description and tags_start:
        tags = []
        for match in re.finditer(r"\b\d+\s*:\s*(\"(?:\\.|[^\"\\])*\")", (text or "")[tags_start.end():], re.S):
            try:
                tags.append(json.loads(match.group(1)).strip())
            except ValueError:
                continue
        if not tags:
            tags = [value.strip() for value in re.findall(r"\b(?:tags\s*:\s*)?\"([^\"]+)\"", (text or "")[tags_start.end():], re.S)]
        if title and description and 0 < len(title) <= 100 and 0 < len(description) <= 5000:
            return {"title": title.strip(), "description": description.strip(), "tags": _normalize_youtube_tags(tags)}
    raise ValueError("No JSON object with title and description was found in the response.")


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _sha256_file(path, chunk_size=4 * 1024 * 1024):
    """Return a stable content hash for an upload artifact.

    The hash is calculated once before an upload and persisted in the run
    manifest.  It lets retries prove that the video and thumbnail still belong
    to the same package instead of silently submitting a replacement file.
    """
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _metadata_fingerprint(metadata):
    """Hash the exact metadata that is intended for YouTube."""
    canonical = json.dumps(
        {
            "title": metadata["title"],
            "description": metadata["description"],
            "tags": list(metadata.get("tags", [])),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_thumbnail(thumbnail):
    """Validate the exact thumbnail artifact that will be selected in Studio."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Install Pillow to verify the YouTube thumbnail.") from exc
    path = Path(thumbnail)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("The thumbnail is larger than YouTube's 2 MB limit.")
    with Image.open(path) as image:
        width, height = image.size
        if width < 640 or height < 360:
            raise ValueError(
                f"The thumbnail is {width}x{height}; refusing a thumbnail below 640x360."
            )
        ratio = width / height if height else 0
        if abs(ratio - (16 / 9)) > 0.03:
            raise ValueError(
                f"The thumbnail is {width}x{height}; YouTube thumbnails must use a 16:9 aspect ratio."
            )
        image.verify()
    return {"width": width, "height": height, "bytes": path.stat().st_size}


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


def extract_video_thumbnail(video, destination):
    """Create a YouTube thumbnail from a verified video poster frame.

    Gemini may be out of image quota after rendering the documentary itself.
    The finished MP4 is still authoritative, so use a representative frame
    from that same file instead of asking the provider to generate another
    image or leaving the upload without a thumbnail.
    """
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("Install OpenCV to extract a video thumbnail.") from exc
    capture = cv2.VideoCapture(str(video))
    try:
        if not capture.isOpened():
            raise RuntimeError("Could not open the downloaded video for thumbnail extraction.")
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        # Skip the branded/fade-in intro. A frame at one second was often just
        # the generic gold swirl intro, which made every upload look identical.
        # Pick a representative frame from the first fifth of the finished
        # video while keeping one second at the end as a safety margin.
        duration = (frame_count / fps) if fps > 0 and frame_count > 0 else 0.0
        target_seconds = max(15.0, duration * 0.20)
        if duration > 0:
            target_seconds = min(target_seconds, max(1.0, duration - 1.0))
        if fps > 0 and frame_count > 0:
            capture.set(cv2.CAP_PROP_POS_MSEC, target_seconds * 1000.0)
        ok, frame = capture.read()
        if not ok or frame is None:
            raise RuntimeError("The downloaded video did not expose a readable frame.")
        source = Path(destination).with_name("thumbnail-source.png")
        if not cv2.imwrite(str(source), frame):
            raise RuntimeError("Could not write the extracted thumbnail frame.")
        prepare_thumbnail(source, destination)
        try:
            source.unlink()
        except OSError:
            pass
    finally:
        capture.release()


def verify_full_hd_video(video):
    """Return measured video dimensions/duration and reject sub-HD uploads.

    The media workflow must never silently replace a native Gemini render with
    a small compatibility transcode.  YouTube upload is allowed to take the
    original file, but only after the local artifact has been proven to be at
    least 1920x1080.
    """
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("Install OpenCV to verify the video's Full HD resolution.") from exc
    capture = cv2.VideoCapture(str(video))
    try:
        if not capture.isOpened():
            raise RuntimeError("Could not open the downloaded video for resolution verification.")
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = (frames / fps) if fps > 0 and frames > 0 else 0.0
    finally:
        capture.release()
    if width < 1920 or height < 1080:
        raise ValueError(
            f"The video is {width}x{height}; refusing to upload a non-Full-HD artifact. "
            "The required output is native 1920x1080."
        )
    return {"width": width, "height": height, "fps": fps, "duration_seconds": duration}


class MediaWorkflow:
    """Owns one workflow's browser tabs and its persistent media manifest."""

    def __init__(self, session_id, gemini=GEMINI_HOME, youtube=YOUTUBE_HOME,
                 output=None, model="", audience="", status=None, cancel=None,
                 browser="Chrome", visibility="public", target_changed=None):
        self.session_id = session_id
        self.gemini = media_url(gemini, "gemini")
        self.youtube = media_url(youtube, "youtube")
        self.output = Path(output or default_output(session_id)).expanduser().resolve()
        self.model = (model or "").strip()
        self.audience = audience
        self.visibility = str(visibility or "public").strip().casefold()
        if self.visibility not in ("public", "private", "unlisted"):
            raise ValueError("Choose public, private, or unlisted video visibility.")
        if browser not in MEDIA_BROWSERS:
            raise ValueError("Select Edge or Chrome for the media browser.")
        self.browser = browser
        self.status = status or (lambda *_: None)
        self.target_changed = target_changed
        self.cancel = cancel or threading.Event()
        self.run_dir = None
        self.manifest = {}
        self._latest_package_dir = None
        self._last_refresh = {}
        self._active_gemini_model = ""
        self._workspace_rollover_count = 0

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
            saved_gemini = self.manifest.get("gemini_url", "")
            saved_youtube = self.manifest.get("youtube_url", "")
            rollover = self.manifest.get("workspace_rollover") or {}
            # A workspace rollover deliberately changes the Gemini chat URL.
            # On restart the GUI may still contain the previous chat, so adopt
            # the persisted destination instead of rejecting a resumable run.
            if (
                saved_gemini
                and rollover.get("to_url") == saved_gemini
            ):
                self.gemini = saved_gemini
            elif saved_gemini and urlsplit(self.gemini).path.rstrip("/") == "/app" and urlsplit(saved_gemini).path.rstrip("/") != "/app":
                self.gemini = saved_gemini
            if not self._same_media_url(saved_gemini, self.gemini, "gemini") or not self._same_media_url(
                saved_youtube, self.youtube, "youtube"
            ):
                raise RuntimeError("The previous run used different media URLs. Start a new run after reviewing it.")
            # A prior run may have stored a service home page before the user
            # configured the exact chat/channel.  Adopt the current explicit
            # targets once, while retaining the hard mismatch guard above for
            # two different explicit chats or channels.
            if saved_gemini != self.gemini or saved_youtube != self.youtube:
                self.manifest["gemini_url"] = self.gemini
                self.manifest["youtube_url"] = self.youtube
                self._save()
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

    def _build_upload_identity(self, video, thumbnail, metadata):
        """Build the immutable identity for one video package.

        A package is not just an MP4: its title, description, tags, and poster
        are part of the same YouTube upload.  Keeping all of their hashes in
        the manifest gives resume/retry logic a deterministic comparison and
        prevents a later cycle from mixing artifacts from another video.
        """
        thumbnail_info = verify_thumbnail(thumbnail)
        identity = {
            "version": 1,
            "video_sha256": _sha256_file(video),
            "thumbnail_sha256": _sha256_file(thumbnail),
            "metadata_sha256": _metadata_fingerprint(metadata),
            "title": metadata["title"],
            "description_sha256": hashlib.sha256(
                metadata["description"].encode("utf-8")
            ).hexdigest(),
            "tags": list(metadata.get("tags", [])),
            "thumbnail_width": thumbnail_info["width"],
            "thumbnail_height": thumbnail_info["height"],
        }
        previous = self.manifest.get("upload_identity")
        if previous and previous != identity:
            raise RuntimeError(
                "The upload package changed after its identity was recorded. "
                "Refusing to mix the new video, thumbnail, title, description, or tags with the prior upload; "
                "reset this run to start a new package."
            )
        self.manifest["upload_identity"] = identity
        self.manifest["upload_validation"] = {
            "video_sha256": identity["video_sha256"],
            "thumbnail_sha256": identity["thumbnail_sha256"],
            "metadata_sha256": identity["metadata_sha256"],
            "title": identity["title"],
            "description_sha256": identity["description_sha256"],
            "tags": identity["tags"],
            "visibility": self.visibility,
            "validated_at": datetime.now().isoformat(timespec="seconds"),
        }
        self._save()
        return identity

    @staticmethod
    def _saved_edit_page_matches(page, metadata, visibility):
        """Confirm a resumable YouTube upload is the exact saved package.

        Studio can finish publishing after Playwright loses its save toast. A
        matching title alone is not enough to adopt that result: compare the
        complete description, visibility, and Studio's uploaded-thumbnail
        marker on the video's details page before treating the upload as done.
        """
        try:
            if not re.search(r"/video/[\w-]+/edit(?:$|[?#])", page.url or ""):
                return False

            def read_text(selectors, accessible_name, timeout):
                """Read a Studio textbox across legacy IDs and current aria labels."""
                candidates = []
                for selector in selectors:
                    try:
                        candidates.append(page.locator(selector).first)
                    except Exception:
                        continue
                try:
                    candidates.append(
                        page.get_by_role("textbox", name=re.compile(accessible_name, re.I)).first
                    )
                except Exception:
                    pass
                for candidate in candidates:
                    try:
                        if candidate.count() == 0:
                            continue
                        value = candidate.inner_text(timeout=timeout) or ""
                        if not value:
                            try:
                                value = candidate.input_value(timeout=timeout) or ""
                            except Exception:
                                pass
                        if value:
                            return value
                    except Exception:
                        continue
                return None

            actual_title = read_text(
                (
                    "#title-textarea #textbox",
                    '[role="textbox"][aria-label*="title" i]',
                ),
                r"title",
                2000,
            )
            actual_description = read_text(
                (
                    "#description-textarea #textbox",
                    '[role="textbox"][aria-label*="Tell viewers about your video" i]',
                ),
                r"description|tell viewers about your video",
                3000,
            )
            if actual_title is None or actual_description is None:
                return False
            key = lambda value: " ".join(str(value or "").replace("\u00a0", " ").split())
            if key(actual_title) != key(metadata.get("title")):
                return False
            if key(actual_description) != key(metadata.get("description")):
                return False
            body = page.locator("body").inner_text(timeout=3000) or ""
            if not re.search(
                rf"\bVisibility\s+{re.escape(str(visibility))}\b",
                body,
                re.I,
            ):
                return False
            thumbnail_present = False
            for selector in (
                'button[aria-label*="uploaded thumbnail" i]',
                'button[aria-label*="thumbnail preview" i]',
                "#preview-button",
            ):
                candidate = page.locator(selector).first
                try:
                    if candidate.count() and candidate.is_visible(timeout=500):
                        thumbnail_present = True
                        break
                except Exception:
                    continue
            return thumbnail_present
        except Exception:
            return False

    def _adopt_saved_upload_by_identity(self, identity):
        """Reuse a confirmed upload when an exact package was already saved.

        This is deliberately stricter than title matching.  A title can be
        reused for a different documentary; all artifact/metadata hashes must
        match before an older YouTube id is adopted.
        """
        if self.run_dir is None or not self.output.is_dir():
            return None
        for folder in sorted(self.output.iterdir(), key=lambda path: path.stat().st_mtime, reverse=True):
            if not folder.is_dir() or folder.resolve() == self.run_dir.resolve():
                continue
            try:
                manifest_path = folder / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            if not manifest.get("upload_saved") or manifest.get("upload_identity") != identity:
                continue
            target = manifest.get("studio_page") or manifest.get("youtube_video_url")
            if not target:
                continue
            self.manifest.update({
                "upload_saved": True,
                "upload_stage": "saved",
                "upload_visibility": manifest.get("upload_visibility", self.visibility),
                "studio_page": manifest.get("studio_page", target),
                "youtube_video_id": manifest.get("youtube_video_id"),
                "youtube_video_url": manifest.get("youtube_video_url"),
                "duplicate_of": folder.name,
                "upload_validation": manifest.get("upload_validation", self.manifest.get("upload_validation")),
            })
            self._save()
            self.status(
                "duplicate",
                f"Exact upload package already saved in {folder.name}; reusing its YouTube result.",
            )
            self._cleanup_uploaded_media()
            return target
        return None

    def _adopt_latest_upload_package(self):
        """Adopt the newest complete, unsaved media package for upload-only runs.

        Step 26 is intentionally runnable by itself.  ``begin()`` creates a
        fresh manifest for every run, so an upload-only run otherwise sees no
        video and retries the same step forever.  Search only this workflow's
        output directory, require the native video, thumbnail, and metadata to
        exist, and preserve ``upload_started`` so an existing Studio draft is
        resumed instead of duplicated.
        """
        if self.manifest.get("video"):
            return False
        root = self.output
        if not root.is_dir():
            return False
        candidates = []
        for folder in root.iterdir():
            if not folder.is_dir() or folder == self.run_dir:
                continue
            manifest_path = folder / "manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                video = Path(manifest.get("video", ""))
                thumbnail = Path(manifest.get("thumbnail", ""))
                if manifest.get("upload_saved") or not video.is_file() or not thumbnail.is_file():
                    continue
                metadata = manifest.get("metadata")
                if not isinstance(metadata, dict) or not metadata.get("title") or not metadata.get("description"):
                    continue
                resolution = manifest.get("video_resolution") or {}
                if resolution and (resolution.get("width", 0) < 1920 or resolution.get("height", 0) < 1080):
                    continue
                candidates.append((manifest_path.stat().st_mtime, folder, manifest))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        if not candidates:
            return False
        _, folder, manifest = max(candidates, key=lambda item: item[0])
        self.run_dir = folder
        self.manifest = manifest
        self._save()
        _write_json(self.output / "latest.json", {"run": folder.name})
        self.status("package", f"Using completed media package {folder.name} for Step 26.")
        return True

    def _session_key(self, service):
        # Gemini is also used directly by this workflow's EditorBridge. Give
        # both paths the same page owner so reconnecting media steps reuse the
        # tab that the workflow already opened. YouTube remains a separate tab
        # because it is a different service and must stay available for upload.
        if service == "gemini":
            return self.session_id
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
                "No managed browser is connected. Open the configured Gemini or YouTube URL, "
                "sign in once in the runner browser if needed, then retry the workflow."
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
        # Use the same persistent managed Playwright browser as Google AI
        # Studio.  Attaching to the user's normal Chrome profile invokes
        # chrome://inspect's external-control consent dialog and can block the
        # workflow before Step 1 is sent.
        if not session.connect_managed_url(url, browser=self.browser):
            raise RuntimeError(
                f"Could not open the managed {self.browser} media browser. "
                "Open the Gemini or YouTube page in that runner browser, sign in once if needed, "
                "then click Connect / Open Media again."
            )
        if service == "gemini" and session.media_page_conflict():
            # A separate browser tab is not enough for Gemini: two tabs on the
            # same /app/<chat> route share the same conversation and can make a
            # Step 26 response look like an older step.  Fail before injection
            # with an actionable diagnostic rather than waiting an hour for a
            # response that belongs to another workflow.
            raise RuntimeError(
                "Gemini chat collision: this chat URL is already assigned to another "
                "running workflow. Use a unique Gemini Task chat URL for each "
                "concurrent workflow; the browser tab was kept isolated and no prompt was sent."
            )
        now = time.monotonic()
        last = self._last_refresh.get(service)
        if last is not None and now - last >= MEDIA_REFRESH_INTERVAL:
            def refresh(w):
                page = self._page(w, service)
                if service == "youtube":
                    # Never reload an upload editor or Studio's verification
                    # dialog.  Reloading a page with unsaved upload metadata
                    # opens Chrome's "Reload site?" prompt and can strand the
                    # existing video/thumbnail as an apparently failed draft.
                    protected = page.locator("ytcp-uploads-dialog, [role='dialog']")
                    verification = page.get_by_text(re.compile(
                        r"one-time verification needed|custom thumbnails daily|verify your channel",
                        re.I,
                    ))
                    if protected.count() and self._visible_text(protected) is not None:
                        self.status("refresh_skip", "Keeping YouTube's upload dialog open; unsaved metadata is protected.")
                        return page.url
                    if self._visible_text(verification) is not None:
                        self.status("refresh_skip", "Keeping YouTube's thumbnail verification dialog open.")
                        return page.url
                page.reload(wait_until="domcontentloaded", timeout=60000)
                return page.url
            self.status("refresh", f"Refreshing {service} before the next step to clear stale page state.")
            self._call(refresh, timeout=90, service=service)
        self._last_refresh[service] = now
        self._call(lambda w: self._page(w, service).bring_to_front(), timeout=20, service=service)
        return f"Connected to the managed {self.browser} browser at {url}."

    @staticmethod
    def _visible(locator):
        for item in locator.all():
            # Gemini frequently detaches/recreates toolbar controls while a
            # response changes from generating to complete.  A locator that
            # was valid when ``all()`` ran can therefore throw during the
            # visibility/enabled probe.  Treat that individual element as
            # transient and continue scanning instead of failing the step.
            try:
                if item.is_visible(timeout=750) and item.is_enabled(timeout=750):
                    return item
            except Exception:
                continue
        return None

    @staticmethod
    def _visible_text(locator):
        """Return a visible text node even when it is not a form control.

        YouTube Studio's Polymer menu labels and header actions are often
        rendered as ``div``/``yt-formatted-string`` elements without an
        enabled state.  ``_visible`` intentionally filters those out, so text
        menu actions need this lighter visibility probe before clicking.
        """
        for item in locator.all():
            try:
                if item.is_visible(timeout=750):
                    return item
            except Exception:
                continue
        return None

    @staticmethod
    def _set_file_input(page, locator, path):
        """Set a local file, using CDP for large files on a CDP-attached browser.

        Playwright refuses paths over 50 MB when the browser was attached via
        ``connect_over_cdp`` because it classifies that browser as remote.  The
        managed browser is on the same Windows host, so Chrome DevTools'
        ``DOM.setFileInputFiles`` can safely pass the local path without
        copying hundreds of megabytes through Playwright's transport.
        """
        MediaWorkflow._set_file_inputs(page, locator, [path])

    @staticmethod
    def _set_file_inputs(page, locator, paths):
        """Set one or more local files, including large files via CDP.

        The fresh Gemini Task workspace accepts the intro and outro as a
        single multi-file selection.  Playwright's CDP transport rejects
        files over 50 MB, so the fallback uses the browser's native
        ``DOM.setFileInputFiles`` command without copying the media.
        """
        resolved = [str(Path(path).resolve()) for path in paths]
        try:
            locator.set_input_files(resolved, timeout=60000)
            return
        except Exception as exc:
            message = str(exc)
            if "larger than 50Mb" not in message and "co-located" not in message:
                raise
        marker = "data-codex-file-input"
        try:
            locator.evaluate("(el, name) => el.setAttribute(name, '1')", marker)
            cdp = page.context.new_cdp_session(page)
            cdp.send("DOM.enable")
            document = cdp.send("DOM.getDocument", {"depth": -1})
            node = cdp.send(
                "DOM.querySelector",
                {"nodeId": document["root"]["nodeId"], "selector": f'input[{marker}="1"]'},
            )
            node_id = node.get("nodeId")
            if not node_id:
                raise RuntimeError("Chrome DevTools could not resolve the upload file input.")
            cdp.send("DOM.setFileInputFiles", {"files": resolved, "nodeId": node_id})
            # Studio listens for the native change event.  CDP dispatches it
            # for normal file inputs; keep the marker until the event has
            # settled, then remove it from the live DOM.
            try:
                locator.evaluate("(el, name) => el.removeAttribute(name)", marker)
            except Exception:
                pass
        except Exception:
            raise RuntimeError(
                "The managed browser rejected the large upload file. "
                "Keep the browser on the same Windows host and retry."
            )

    @staticmethod
    def _response(page):
        for selector in ("model-response", ".model-response-text", ".response-container"):
            matches = page.locator(selector)
            if matches.count():
                return matches.last
        return None

    @staticmethod
    def _artifact_response(page, kind, allow_unlabelled_thumbnail=False, thumbnail_title=""):
        """Return the newest Gemini response that actually owns an artifact.

        A long export can finish in a response node older than the last text
        node Gemini paints.  Looking only at ``_response(page)`` then reports
        "no response" even though the finished MP4 and its Download control
        are still present in the conversation.  Search newest-to-oldest and
        use the page as a final fallback for DOM variants without the
        ``model-response`` wrapper.
        """
        selectors = ("model-response", ".model-response-text", ".response-container")
        # A thumbnail is a named deliverable, not an arbitrary image in the
        # conversation.  Gemini's final export response commonly contains a
        # video plus two thumbnail resolutions, while older responses may
        # contain storyboard plates or still frames.  Prefer the newest
        # response whose own text identifies a thumbnail; otherwise the
        # generic image search could silently select a video frame.
        thumbnail_candidates = []
        if kind == "thumbnail":
            for selector in selectors:
                try:
                    matches = page.locator(selector).all()
                except Exception:
                    matches = []
                for candidate in reversed(matches):
                    try:
                        text = candidate.inner_text(timeout=1000)
                        has_image = any(
                            MediaWorkflow._usable_image(item)
                            for item in candidate.locator("img").all()
                        )
                        title_tokens = [
                            token.casefold()
                            for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", thumbnail_title or "")
                        ]
                        title_matches = not title_tokens or any(
                            token in (text or "").casefold() for token in title_tokens
                        )
                        if has_image and title_matches and re.search(
                            r"\b(?:youtube\s+)?thumbnail\b|thumbnail\s+(?:image|resolution|card)",
                            text or "",
                            re.I,
                        ):
                            thumbnail_candidates.append(candidate)
                    except Exception:
                        continue
            if thumbnail_candidates:
                return thumbnail_candidates[0]
            if not allow_unlabelled_thumbnail:
                return None
        for selector in selectors:
            try:
                matches = page.locator(selector).all()
            except Exception:
                matches = []
            for candidate in reversed(matches):
                try:
                    if kind == "video":
                        if any(MediaWorkflow._usable_video(item)
                               for item in candidate.locator("video").all()):
                            return candidate
                        if MediaWorkflow._visible(candidate.locator(
                            'button[aria-label*="download video" i], '
                            'a[download][href*=".mp4" i]'
                        )) is not None:
                            return candidate
                    else:
                        if any(MediaWorkflow._usable_image(item)
                               for item in candidate.locator("img").all()):
                            return candidate
                except Exception:
                    continue
        return MediaWorkflow._response(page)

    @staticmethod
    def _same_gemini_chat(pending_url: str, current_url: str) -> bool:
        """Match the configured Gemini chat while tolerating harmless URL churn.

        Gemini may drop ``pli=1``, add an account prefix, or normalize a
        trailing slash after a refresh. Those changes do not mean the user is
        in a different chat, and should not strand a resumable pending prompt.
        """
        try:
            pending = urlsplit(pending_url)
            current = urlsplit(current_url)
            if pending.netloc.lower() != current.netloc.lower():
                return False

            def route(path):
                path = re.sub(r"^/u/\d+(?=/|$)", "", path or "/")
                return path.rstrip("/") or "/"

            expected = route(pending.path)
            actual = route(current.path)
            if expected == "/app":
                return actual == "/app" or actual.startswith("/app/")
            return expected == actual
        except (AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _same_media_url(saved_url: str, current_url: str, service: str) -> bool:
        """Check whether a resumed run still targets the same media account/chat."""
        if service == "gemini":
            return MediaWorkflow._same_gemini_chat(saved_url, current_url)
        try:
            saved = urlsplit(saved_url)
            current = urlsplit(current_url)
            if saved.netloc.lower() != current.netloc.lower():
                return False
            saved_path = (saved.path or "/").rstrip("/") or "/"
            current_path = (current.path or "/").rstrip("/") or "/"
            # The old generic Studio home URL carries no channel identity. It
            # is safe to bind it to the explicitly configured channel during
            # resume; explicit channel-to-channel changes remain blocked.
            if saved_path == "/":
                return current_path == "/" or current_path.startswith("/channel/")
            return saved_path == current_path
        except (AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _composer(page):
        for selector in ('rich-textarea [contenteditable="true"]',
                         '[contenteditable="true"][role="textbox"]', 'textarea[placeholder*="prompt" i]'):
            found = MediaWorkflow._visible(page.locator(selector))
            if found is not None:
                return found
        # Gemini's current web composer is a plain contenteditable with a
        # connector-oriented placeholder rather than an ARIA textbox role.
        for selector in (
            '[contenteditable="true"][aria-label*="prompt" i]',
            '[contenteditable="true"][role="textbox"]',
            'div.ql-editor[contenteditable="true"]',
            '[contenteditable="true"][aria-label*="Type @" i]',
            '[contenteditable="true"][data-placeholder*="Type @" i]',
            '[contenteditable="true"][aria-label*="Ask Gemini" i]',
            'textarea[placeholder*="Type @" i]',
            'textarea[aria-label*="Type @" i]',
            '[contenteditable="true"]',
        ):
            found = MediaWorkflow._visible(page.locator(selector))
            if found is not None:
                return found
        raise RuntimeError("Gemini chat input is unavailable. Open the chat and sign in if needed.")

    @staticmethod
    def _composer_text(composer):
        """Read a Gemini composer without assuming textarea vs contenteditable."""
        try:
            if composer.get_attribute("contenteditable") == "true":
                return (composer.inner_text(timeout=1000) or "").strip()
            return (composer.input_value(timeout=1000) or "").strip()
        except Exception:
            # A detached Angular composer is a transient state.  Returning an
            # empty value lets the bounded submission validator re-query it.
            return ""

    @staticmethod
    def _latest_user_turn(page):
        """Read the newest submitted Gemini user turn from the live chat."""
        try:
            turns = page.locator("h5.screen-reader-user-query-label").evaluate_all(
                """els => {
                    if (!els.length) return [];
                    const label = els[els.length - 1];
                    const prompt = (label.parentElement?.querySelector('p.query-text-line')?.innerText
                        || label.innerText || '').trim();
                    const userTurn = label.closest('user-query');
                    const response = userTurn?.nextElementSibling;
                    return [{
                        prompt,
                        has_response: !!response && response.tagName.toLowerCase() === 'model-response',
                        response_text: response?.innerText || '',
                        turn_count: els.length,
                    }];
                }"""
            )
            return turns[-1] if turns else {}
        except Exception:
            return {}

    def _validate_prompt_injection(self, page, prompt, before, timeout=15):
        """Confirm that Gemini accepted this exact authored prompt.

        ``fill`` succeeding only proves that Playwright wrote into a DOM node;
        it does not prove that Gemini's live composer submitted the turn.  A
        wrong/stale tab used to leave Step 26 waiting for the full one-hour
        generation timeout.  Require a bounded acknowledgement instead: the
        draft must leave the composer or Gemini must expose a new response or
        active generation control.  If none appears, fail immediately so the
        engine can retry the injection without waiting for a false response.
        """
        expected = (prompt or "").strip()
        deadline = time.monotonic() + max(1.0, float(timeout))
        last_draft = expected
        while time.monotonic() < deadline and not self.cancel.is_set():
            try:
                composer = self._composer(page)
                draft = self._composer_text(composer)
                current = self._snapshot(page)
                active = self._stop_visible(page)
                response_changed = (
                    current.get("count", 0) > (before or {}).get("count", 0)
                    or current != (before or {})
                )
                last_draft = draft
                # Gemini can keep the authored text visible while the active
                # Stop control is already present.  That is a valid accepted
                # submission; only an unchanged draft with no live signal is
                # considered an injection failure.
                if active is not None or response_changed or draft != expected:
                    return {
                        "verified": True,
                        "draft": draft,
                        "response_count": current.get("count", 0),
                    }
            except Exception:
                pass
            self.cancel.wait(0.25)
        raise RuntimeError(
            "Gemini prompt injection was not confirmed: the authored Step was not "
            f"accepted by the live composer (draft length {len(last_draft)}). "
            "No response was waited for or resent."
        )

    @staticmethod
    def _active_stop_control(page):
        """Return Gemini's live stop control, ignoring the idle ``Stopped`` badge.

        The Gemini UI currently keeps an enabled-looking status element with
        ``aria-label=Stopped`` in the DOM after a cancelled turn.  A broad
        ``*stop*`` locator treated that badge as an active generation and made
        the runner wait forever instead of submitting the next prompt.
        """
        # During large media exports Gemini can also leave the active Stop
        # button mounted for a short time after the final MP4 is attached.
        # The latest response is authoritative in that state; once it says
        # the file is exported/ready to download and no progress spinner is
        # visible, the composer is idle and the next metadata prompt may be
        # submitted.
        try:
            response = MediaWorkflow._response(page)
            response_text = response.inner_text(timeout=1000) if response is not None else ""
            spinner = MediaWorkflow._visible(page.locator(
                '[role="progressbar"], mat-progress-spinner, mat-spinner'
            ))
            if (
                not spinner
                and re.search(r"\b(?:exported and ready to download|ready to download)\b", response_text, re.I)
            ):
                return None
        except Exception:
            pass
        for selector in (
            '[aria-label*="stop" i]',
            '[data-tooltip*="stop" i]',
            'button:has-text("Stop")',
        ):
            for item in page.locator(selector).all():
                try:
                    if not item.is_visible(timeout=750) or not item.is_enabled(timeout=750):
                        continue
                    label = (item.get_attribute("aria-label") or "").strip().casefold()
                    text = (item.inner_text() or "").strip().casefold()
                    if label == "stopped" or text == "stopped" or "generation stopped" in label:
                        continue
                    return item
                except Exception:
                    continue
        return None

    @staticmethod
    def _stop_visible(page):
        # Gemini has used several labels over time ("Stop response",
        # "Stop generating", and simply "Stop").  Waiting on only one of
        # those labels is what allowed the runner to advance while the prior
        # turn was still active.
        return MediaWorkflow._active_stop_control(page) is not None

    def _stop_generation(self, page):
        """Stop a provider-blocked turn before routing the same prompt to Helium."""
        control = self._active_stop_control(page)
        if control is not None:
            try:
                control.click(force=True, timeout=5000)
            except Exception:
                try:
                    control.evaluate("el => el.click()")
                except Exception:
                    pass
        # Gemini sometimes asks for a second confirmation instead of stopping
        # immediately.  Leaving that dialog open makes the model picker
        # unavailable, which used to report a false "Helium fallback is not
        # available" error and retry the same step forever.
        for selector in (
            '[role="dialog"] button:has-text("Yes")',
            'button:has-text("Yes")',
        ):
            confirm = self._visible(page.locator(selector))
            if confirm is None:
                continue
            try:
                confirm.click(force=True, timeout=5000)
            except Exception:
                try:
                    confirm.evaluate("el => el.click()")
                except Exception:
                    pass
            break
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self._stop_visible(page):
            for selector in (
                '[role="dialog"] button:has-text("Yes")',
                'button:has-text("Yes")',
            ):
                confirm = self._visible(page.locator(selector))
                if confirm is not None:
                    try:
                        confirm.click(force=True, timeout=2000)
                    except Exception:
                        pass
                    break
            time.sleep(0.25)

    @staticmethod
    def _quota_notice(page):
        """Return a visible Gemini quota/limit notice, if one is present.

        Gemini can leave its Stop control visible after image generation has
        been blocked by a daily limit.  Treating that control as an active
        generation made the runner wait until its one-hour timeout.  Restrict
        the check to explicit limit banners rather than arbitrary response
        prose so a prompt mentioning a "limit" does not fail a step.
        """
        for pattern in (
            r"^limit reached(?:\s*[·|].*)?$",
            r"^usage limit reached(?:\s*[·|].*)?$",
            r"^image generation limit(?: reached)?(?:\s*[·|].*)?$",
            r"^quota exceeded(?:\s*[·|].*)?$",
        ):
            notice = MediaWorkflow._visible(page.get_by_text(re.compile(pattern, re.I)))
            if notice is not None:
                try:
                    text = notice.inner_text().strip()
                except Exception:
                    text = "Gemini reported a usage limit."
                return text or "Gemini reported a usage limit."
        return ""

    @staticmethod
    def _workspace_full_notice(page):
        """Return the newest Gemini response when its cloud workspace is full.

        Do not scan the whole transcript: old storage-limit replies remain in
        the conversation after a rollover and must not trigger another new
        chat.  Only the newest response is authoritative.
        """
        try:
            response = MediaWorkflow._response(page)
        except Exception:
            # Lightweight test doubles and transient DOM teardown can omit
            # locator.count(); a missing response is simply not a rollover
            # signal and should leave the normal send path intact.
            return ""
        if response is None:
            return ""
        try:
            text = response.inner_text(timeout=2000).strip()
        except Exception:
            return ""
        if not text:
            return ""
        patterns = (
            r"\bcloud\s+workspace\b.{0,180}\b(?:full|capacity|locked)\b",
            r"\b(?:workspace|cloud\s+storage|storage)\b.{0,180}\b(?:20\s*GB\s*/\s*20\s*GB|100\s*%|full\s+capacity|full)\b",
            r"\b(?:open|start)\s+(?:a\s+)?new\s+chat\b.{0,180}\b(?:workspace|storage|render|export)\b",
            r"\b(?:cannot|can\s*not|can't|unable\s+to)\b.{0,140}\b(?:render|export)\b.{0,140}\b(?:workspace|storage)\b",
        )
        if any(re.search(pattern, text, re.I | re.S) for pattern in patterns):
            return text
        return ""

    def _next_series_chat_title(self, page):
        """Choose the next deterministic कालदृष्टि task-chat title."""
        try:
            labels = page.locator("a[aria-label]").evaluate_all(
                "els => els.map(e => e.getAttribute('aria-label') || e.innerText || '')"
            )
        except Exception:
            labels = []
        try:
            labels.append(page.title())
        except Exception:
            pass
        haystack = " ".join(str(value) for value in labels)
        numbers = [
            int(value)
            for value in re.findall(rf"{re.escape(MEDIA_SERIES_NAME)}\s+(\d+)", haystack, re.I)
        ]
        # Existing installs used “Documentary Production N”; include those
        # titles when calculating the next series number.
        numbers.extend(int(value) for value in re.findall(r"Documentary\s+Production\s+(\d+)", haystack, re.I))
        previous_rollover = self.manifest.get("workspace_rollover") or {}
        try:
            previous_number = int(previous_rollover.get("series_number", 0))
        except (TypeError, ValueError):
            previous_number = 0
        if previous_number:
            numbers.append(previous_number)
        return f"{MEDIA_SERIES_NAME} {max(numbers or [1]) + 1}"

    def _rename_and_pin_chat(self, page, title):
        """Rename the active Gemini conversation and pin it in the sidebar.

        The title is conversation metadata, not prompt content.  Gemini's
        current UI exposes these actions under the active conversation menu;
        use the visible controls and verify the resulting sidebar label.
        """
        menu_button = self._visible(
            page.get_by_role("button", name="Open menu for conversation actions.", exact=True)
        )
        if menu_button is None:
            raise RuntimeError("Gemini did not expose the active conversation menu for rename/pin.")

        def open_menu():
            try:
                menu_button.click(force=True, timeout=5000)
            except Exception:
                menu_button.evaluate("el => el.click()")

        open_menu()
        pin = self._visible_text(page.get_by_role("menuitem", name="Pin", exact=True))
        if pin is not None:
            try:
                pin.click(force=True, timeout=5000)
            except Exception:
                pin.evaluate("el => el.click()")
            time.sleep(0.25)
        open_menu()
        rename = self._visible_text(page.get_by_role("menuitem", name="Rename", exact=True))
        if rename is None:
            raise RuntimeError("Gemini did not expose the Rename conversation action.")
        try:
            rename.click(force=True, timeout=5000)
        except Exception:
            rename.evaluate("el => el.click()")
        title_input = self._visible(page.locator('input[aria-label="Rename this chat"]'))
        if title_input is None:
            raise RuntimeError("Gemini's Rename dialog did not expose its title field.")
        title_input.fill(title)
        confirm = self._visible_text(
            page.get_by_role("dialog").get_by_role("button", name="Rename", exact=True)
        )
        if confirm is None:
            raise RuntimeError("Gemini's Rename dialog did not expose its confirmation button.")
        try:
            confirm.click(force=True, timeout=5000)
        except Exception:
            confirm.evaluate("el => el.click()")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            labels = page.locator('gem-nav-list-item[data-test-id="conversation"] a[aria-label]').evaluate_all(
                "els => els.map(e => e.getAttribute('aria-label') || '')"
            )
            if title in labels:
                self.manifest["gemini_chat_title"] = title
                self.manifest["gemini_chat_pinned"] = True
                return True
            time.sleep(0.25)
        raise RuntimeError(f"Gemini chat was not renamed to {title!r}.")

    def _series_asset_paths(self):
        """Find the optional channel intro/outro clips without user prompts."""
        names = (
            "Kaaldrishti_Channel_Intro_16x9.mp4",
            "Kaaldrishti_Channel_Outro_16x9.mp4",
        )
        roots = [
            self.output,
            self.output.parent,
            Path.home() / "Downloads",
            Path.home() / "Downloads" / "Gemini",
            Path.home() / "Videos",
            Path.home() / "Desktop",
            Path.home() / "Documents",
            Path.home() / "AppData" / "Local" / "Temp",
        ]
        found = []
        remembered = []
        for rollover in self.manifest.get("workspace_rollovers", []):
            if isinstance(rollover, dict):
                remembered.extend(rollover.get("attached_assets") or [])
        for name in names:
            match = None
            for value in remembered:
                try:
                    candidate = Path(value)
                    if candidate.name.casefold() == name.casefold() and candidate.is_file():
                        match = candidate
                        break
                except (OSError, TypeError, ValueError):
                    continue
            for root in roots:
                if match is not None:
                    break
                try:
                    direct = root / name
                    if direct.is_file():
                        match = direct
                        break
                    for candidate in root.rglob(name):
                        if candidate.is_file():
                            match = candidate
                            break
                    if match is not None:
                        break
                except OSError:
                    continue
            if match is not None:
                found.append(match.resolve())
        return found

    def _rollover_workspace(self, worker, prompt, reason):
        """Create a fresh Gemini Task chat and send the same step once.

        Gemini ties the 20 GB render workspace to a conversation.  A fresh
        Task chat is therefore the safe continuation boundary; the authored
        workflow step is sent exactly once in the new chat, with the series
        rules prepended and any locally available intro/outro clips attached.
        """
        if self._workspace_rollover_count >= 5:
            raise RuntimeError("Gemini workspace rollover limit reached; review the new task chats.")
        self._workspace_rollover_count += 1
        page = self._page(worker, "gemini")
        old_url = page.url
        title = self._next_series_chat_title(page)
        # Load Gemini's home route, then explicitly use its New chat control;
        # navigating to /app alone can restore the last conversation in some
        # builds instead of allocating a fresh conversation workspace.
        page.goto(f"{GEMINI_HOME}?pli=1", wait_until="domcontentloaded", timeout=60000)
        new_chat = None
        for locator in (
            page.get_by_role("link", name="New chat", exact=True),
            page.get_by_role("button", name="New chat", exact=True),
            page.get_by_text("New chat", exact=True),
        ):
            new_chat = self._visible_text(locator)
            if new_chat is not None:
                break
        if new_chat is not None:
            try:
                new_chat.click(force=True, timeout=5000)
            except Exception:
                try:
                    new_chat.evaluate("el => el.click()")
                except Exception:
                    pass
            # Let the fresh composer/task picker replace the old conversation
            # before selecting Task and attaching files.
            time.sleep(0.75)
        task = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and task is None:
            task = self._visible(page.get_by_role("button", name="Task", exact=True))
            if task is None:
                time.sleep(0.25)
        if task is None:
            raise RuntimeError("Gemini new-chat Task option is unavailable; refusing to fall back to Chat.")
        try:
            task.click(force=True, timeout=5000)
        except Exception:
            task.evaluate("el => el.click()")
        pressed = task.get_attribute("aria-pressed")
        if pressed != "true":
            raise RuntimeError("Gemini did not select the Task option in the new chat.")
        # Apply the same automatic Neon-first policy used for ordinary steps;
        # the runner's editor/model dropdown is never consulted.
        self._select_model(page)

        assets = self._series_asset_paths()
        attached = []
        if assets:
            video_input = self._visible(page.locator('input[type="file"][accept*="video" i]'))
            if video_input is not None:
                self._set_file_inputs(page, video_input, assets)
                attached = [str(path) for path in assets]
        rollover_prompt = (
            f"{MEDIA_SERIES_RULES}\n\n"
            "This is a fresh Task workspace created automatically because the previous "
            "chat's cloud workspace was full. "
            "Stay in Task mode, not Chat mode. Preserve the current episode context, "
            "do not add external links to the YouTube description, and continue the "
            "normal production workflow at the exact step below.\n\n"
            f"Current workflow instruction:\n{prompt}\n\n"
            "Render native 1920x1080 Full HD output and keep the video, thumbnail, "
            "title, description, and tags for the same episode."
        )
        composer = self._composer(page)
        before = self._snapshot(page)
        composer.fill(rollover_prompt)
        if self._composer_text(composer) != rollover_prompt.strip():
            raise RuntimeError(
                "Gemini prompt injection failed in the fresh Task chat: the exact "
                "workflow instruction was not present in the composer."
            )
        self._ensure_active()
        try:
            composer.press("Enter")
        except Exception:
            send = self._visible(page.get_by_role("button", name=re.compile(r"^send( message| prompt)?$", re.I)))
            if send is None:
                raise RuntimeError("Gemini new Task chat has no Send control.")
            try:
                send.click(force=True, timeout=5000)
            except Exception:
                send.evaluate("el => el.click()")
        verification = self._validate_prompt_injection(page, rollover_prompt, before)
        # Gemini assigns the new /app/<id> route immediately after the first
        # task prompt is accepted.  Keep /app as a valid fallback for builds
        # that delay route assignment until the response begins.
        route_deadline = time.monotonic() + 15
        while time.monotonic() < route_deadline:
            if re.search(r"/app/[a-z0-9]+", page.url, re.I):
                break
            time.sleep(0.25)
        self.gemini = page.url if page.url.startswith("https://gemini.google.com/app") else GEMINI_HOME
        # Persist the destination before any optional UI metadata operation.
        # If Gemini's rename menu is temporarily unavailable, a restart can
        # still resume against the newly-created chat instead of the old one.
        self.manifest["gemini_url"] = self.gemini
        self._save()
        self._rename_and_pin_chat(page, title)
        if callable(self.target_changed):
            try:
                self.target_changed(self.gemini)
            except Exception as exc:
                self.status("workspace_rollover", f"New Gemini URL saved in the run manifest; GUI settings update deferred: {exc}")
        rollover = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "from_url": old_url,
            "to_url": self.gemini,
            "chat_title": title,
            "series_number": int(re.search(r"(\d+)$", title).group(1)),
            "mode": "Task",
            "reason": reason[:1000],
            "attached_assets": attached,
            "missing_assets": [
                name for name in (
                    "Kaaldrishti_Channel_Intro_16x9.mp4",
                    "Kaaldrishti_Channel_Outro_16x9.mp4",
                ) if not any(Path(path).name == name for path in attached)
            ],
        }
        history = self.manifest.setdefault("workspace_rollovers", [])
        if not isinstance(history, list):
            history = []
            self.manifest["workspace_rollovers"] = history
        history.append(rollover)
        self.manifest["workspace_rollover"] = rollover
        self.manifest["pending"] = {
            "prompt": prompt,
            "before": before,
            "url": self.gemini,
            "model": self._current_gemini_model(page) or self._active_gemini_model or MEDIA_FALLBACK_MODEL,
            "workspace_rollover": True,
            "injection_verified": True,
            "injection_verified_at": datetime.now().isoformat(timespec="seconds"),
            "injection_response_count": verification.get("response_count", 0),
        }
        self._save()
        self.status("workspace_rollover", f"Workspace full; continued in Task chat {title}.")
        return before

    @staticmethod
    def _quota_applies(expected_kind):
        """Only artifact-producing turns are blocked by a quota banner."""
        return expected_kind in ("image", "video")

    @staticmethod
    def _elicitation_input(page):
        """Return Gemini's visible custom-answer field when it asks a question.

        Gemini sometimes replaces the normal composer with an option picker
        (for example, a generated script asks which topic to continue with).
        That state is still an active turn, not a reason to fail the workflow.
        The current workflow step is the authoritative answer, so submit it
        through the elicitation field and continue waiting for the response.
        """
        for selector in (
            'textarea[aria-label*="Add something else" i]',
            'textarea[placeholder*="Add something else" i]',
        ):
            found = MediaWorkflow._visible(page.locator(selector))
            if found is not None:
                return found
        return None

    @classmethod
    def _elicitation_visible(cls, page):
        """Whether Gemini is showing a selectable clarification card."""
        return (
            cls._elicitation_input(page) is not None
            or cls._visible(page.locator('[role="listbox"] [role="option"]')) is not None
        )

    def _resolve_elicitation(self, page):
        """Answer Gemini's option card before sending the authored step.

        A clarification card is not the workflow step itself.  Sending the
        next step text into ``Add something else`` leaves Gemini waiting for a
        topic and makes the runner look stuck.  Select the first offered topic
        deterministically, submit it, wait for that turn, then send the real
        workflow prompt as a separate turn.
        """
        options = page.locator('[role="listbox"] [role="option"]')
        option = self._visible(options)
        if option is not None:
            # The option card can be re-positioned by Gemini while the
            # clarification panel settles.  A regular Playwright click then
            # times out after it has already found the correct option.  Use a
            # forced click and retain a DOM fallback for that transient state;
            # this still targets only the first visible option in Gemini's
            # clarification card.
            try:
                option.click(force=True, timeout=5000)
            except Exception:
                option.evaluate("el => el.click()")
        else:
            field = self._elicitation_input(page)
            if field is None:
                return False
            field.fill("Continue with the first suggested topic.")
        submit = self._visible(page.get_by_role("button", name=re.compile(r"^submit$", re.I)))
        self._ensure_active()
        if submit is not None:
            try:
                submit.click(force=True, timeout=5000)
            except Exception:
                submit.evaluate("el => el.click()")
        else:
            field = self._elicitation_input(page)
            if field is not None:
                field.press("Enter")
        return True

    @staticmethod
    def _selected(control):
        return control.evaluate("""el => {
            const node = el.closest('[role="radio"], input[type="radio"], ytcp-radio-button, tp-yt-paper-radio-button') || el;
            return node.checked === true || node.getAttribute('aria-checked') === 'true'
                || node.hasAttribute('checked');
        }""")

    @staticmethod
    def _model_alias(text):
        value = (text or "").casefold()
        # Gemini has renamed the same two tiers in different accounts/UI
        # revisions.  Keep the workflow policy stable across both labels.
        if "neon" in value or "deeper analysis" in value:
            return MEDIA_PRIMARY_MODEL
        if "helium" in value or "everyday help" in value:
            return MEDIA_FALLBACK_MODEL
        if "carbon" in value or "code & complex work" in value:
            return "Carbon"
        return ""

    def _model_picker(self, page):
        return self._visible(page.locator('button[data-test-id="bard-mode-menu-button"]')) or self._visible(
            page.get_by_role("button", name=re.compile(r"open mode picker|model picker|currently (?:Neon|Helium)", re.I))
        )

    def _current_gemini_model(self, page):
        picker = self._model_picker(page)
        if picker is None:
            return self._active_gemini_model
        try:
            label = picker.get_attribute("aria-label") or picker.inner_text()
        except Exception:
            label = ""
        model = self._model_alias(label)
        if model:
            self._active_gemini_model = model
        return model or self._active_gemini_model

    def _model_option(self, page, target):
        options = page.locator(
            'gem-menu-item[role="menuitemradio"], [role="menuitemradio"], '
            '[role="menuitem"], [role="option"]'
        )
        for option in options.all():
            try:
                if not option.is_visible(timeout=750):
                    continue
                text = option.inner_text()
                if self._model_alias(text) != target:
                    continue
                disabled = option.get_attribute("aria-disabled") == "true" or bool(option.evaluate(
                    "el => el.classList.contains('disabled') || el.classList.contains('unavailable')"
                ))
                return option, disabled
            except Exception:
                continue
        # Older Gemini builds expose plain text options without a menuitem
        # role.  The caller still verifies the resulting picker label.
        wanted = re.compile(r"Neon|Helium|Deeper analysis|Everyday help", re.I)
        for option in page.get_by_text(wanted, exact=False).all():
            try:
                if option.is_visible(timeout=750) and self._model_alias(option.inner_text()) == target:
                    return option, False
            except Exception:
                continue
        return None, False

    def _switch_model(self, page, target):
        # Gemini re-renders the picker after a quota banner is shown.  A
        # single click/lookup during that re-render used to return false and
        # strand the step as ``Helium fallback is not available``.  Retry the
        # same visible control briefly; this does not resend the prompt.
        current = self._current_gemini_model(page)
        if current == target:
            return True
        for _ in range(3):
            picker = self._model_picker(page)
            if picker is None:
                time.sleep(0.5)
                continue
            try:
                picker.click(force=True, timeout=5000)
            except Exception:
                try:
                    picker.evaluate("el => el.click()")
                except Exception:
                    time.sleep(0.5)
                    continue
            deadline = time.monotonic() + 3
            option = None
            disabled = False
            while time.monotonic() < deadline:
                option, disabled = self._model_option(page, target)
                if option is not None:
                    break
                time.sleep(0.15)
            if option is None or disabled:
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                time.sleep(0.5)
                continue
            try:
                option.click(force=True, timeout=5000)
            except Exception:
                try:
                    option.evaluate("el => el.click()")
                except Exception:
                    try:
                        page.keyboard.press("Escape")
                    except Exception:
                        pass
                    time.sleep(0.5)
                    continue
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self._current_gemini_model(page) == target:
                    self._active_gemini_model = target
                    return True
                time.sleep(0.1)
        return self._current_gemini_model(page) == target

    def _select_model(self, page):
        """Apply the automatic Neon → Helium policy; no runner selector is used."""
        current = self._current_gemini_model(page)
        # Try the preferred tier on every new step.  A disabled Neon option
        # carries its reset time in Gemini's picker; keep Helium until it is
        # enabled again, then automatically switch back on the next step.
        if self._switch_model(page, MEDIA_PRIMARY_MODEL):
            self._active_gemini_model = MEDIA_PRIMARY_MODEL
            return
        if current != MEDIA_FALLBACK_MODEL:
            self._switch_model(page, MEDIA_FALLBACK_MODEL)
        self._active_gemini_model = self._current_gemini_model(page) or MEDIA_FALLBACK_MODEL

    def _snapshot(self, page):
        response = self._response(page)
        if response is None:
            return {"text": "", "media": [], "count": 0}
        count = page.locator("model-response, .model-response-text, .response-container").count()
        # Gemini replaces the last response node while a long generation is
        # streaming.  A locator can therefore exist and still time out during
        # ``inner_text``/media evaluation.  Treat that transient DOM state as
        # an empty snapshot so the wait loop keeps monitoring the live turn.
        try:
            text = response.inner_text(timeout=1000)
        except Exception:
            text = ""
        try:
            media = response.locator("video, img").evaluate_all(
                "els => els.map(el => [el.tagName, el.currentSrc || el.src || ''])"
            )
        except Exception:
            media = []
        return {
            "text": text,
            "media": media,
            # Text can be identical across two turns.  The response count is
            # an independent completion signal and prevents a new step from
            # being mistaken for the previous response.
            "count": count,
        }

    def _artifact_count(self, page, kind, allow_unlabelled_thumbnail=False, thumbnail_title=""):
        response = self._artifact_response(
            page,
            kind,
            allow_unlabelled_thumbnail=allow_unlabelled_thumbnail,
            thumbnail_title=thumbnail_title,
        )
        if response is None:
            return 0
        if kind == "video":
            videos = sum(self._usable_video(item) for item in response.locator("video").all())
            if videos:
                return videos
            return sum(item.is_visible() for item in response.locator(
                'button[aria-label*="download video" i], a[download][href*=".mp4" i]'
            ).all())
        return sum(self._usable_image(item) for item in response.locator("img").all())

    @staticmethod
    def _stream_video_source(page, source, destination):
        """Stream a Gemini MP4 with HTTP ranges instead of buffering it.

        Playwright's ``APIResponse.body()`` and some browser download paths
        materialize the entire response in memory.  Native 1080p exports can
        exceed 512 MB, so Chromium rejects that operation before the file can
        be saved.  The contribution URL supports byte ranges; fetch bounded
        chunks with the authenticated browser cookies and write them directly
        to disk.
        """
        cookies = page.context.cookies(source)
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": page.url,
            "Cookie": "; ".join(
                f"{item['name']}={item['value']}" for item in cookies
            ),
        }
        chunk_size = 8 * 1024 * 1024
        start = 0
        total = None
        destination = Path(destination)
        temp_path = destination.with_suffix(destination.suffix + ".part")
        try:
            with temp_path.open("wb") as output:
                while total is None or start < total:
                    end = start + chunk_size - 1
                    request = urllib.request.Request(
                        source,
                        headers={**headers, "Range": f"bytes={start}-{end}"},
                    )
                    with urllib.request.urlopen(request, timeout=180) as response:
                        status = int(getattr(response, "status", 200) or 200)
                        content_type = (response.headers.get("Content-Type") or "").lower()
                        if start == 0 and "text/html" in content_type:
                            raise RuntimeError("Gemini returned an HTML page instead of the video artifact.")
                        if status == 206:
                            content_range = response.headers.get("Content-Range", "")
                            match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)", content_range)
                            if not match:
                                raise RuntimeError("Gemini returned an invalid video range.")
                            range_start, range_end, total_value = map(int, match.groups())
                            if range_start != start:
                                raise RuntimeError("Gemini returned a video range out of sequence.")
                            total = total_value
                            available = shutil.disk_usage(destination.parent).free
                            if available < (total - start) + (64 * 1024 * 1024):
                                raise RuntimeError(
                                    f"Not enough free disk space for the native Gemini video "
                                    f"({available} bytes free, {total - start} bytes required)."
                                )
                            expected = range_end - range_start + 1
                            data = bytearray()
                            remaining = expected
                            while remaining:
                                piece = response.read(min(1024 * 1024, remaining))
                                if not piece:
                                    break
                                data.extend(piece)
                                remaining -= len(piece)
                            data = bytes(data)
                            if len(data) != expected:
                                raise RuntimeError("Gemini ended a video range before its advertised boundary.")
                        elif status == 200 and start == 0:
                            data = response.read()
                            total = len(data)
                        else:
                            raise RuntimeError(f"Gemini video download returned HTTP {status}.")
                    if not data:
                        raise RuntimeError("Gemini returned an empty video range.")
                    output.write(data)
                    output.flush()
                    start += len(data)
                    if total is not None and start > total:
                        raise RuntimeError("Gemini returned more video data than advertised.")
                    if total is not None and start < total and len(data) < 1:
                        raise RuntimeError("Gemini video stream ended before completion.")
            if total is not None and start != total:
                raise RuntimeError(f"Gemini video stream ended at {start} of {total} bytes.")
            temp_path.replace(destination)
        except Exception:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise
        return destination

    @staticmethod
    def _usable_image(item):
        """Exclude Gemini toolbar icons and count only generated image media."""
        try:
            return bool(item.is_visible() and item.evaluate("""el => {
                const src = el.currentSrc || el.src || '';
                const r = el.getBoundingClientRect();
                return el.complete && el.naturalWidth >= 256 && el.naturalHeight >= 144
                    && r.width >= 100 && r.height >= 60
                    && !/(gstatic|googleusercontent\\.com.*logo|nano-banana|lm-icon)/i.test(src + ' ' + el.className);
            }"""))
        except Exception:
            return False

    @staticmethod
    def _usable_video(item):
        """Count a rendered video, not Gemini's narration track.

        Gemini renders the narration audio in a ``video`` element too.  The
        audio element has an MP3 URL and zero video dimensions, so selecting by
        tag name alone can make the runner try to download audio as the movie.
        """
        try:
            return bool(item.is_visible() and item.evaluate("""el => {
                const src = el.currentSrc || el.src || '';
                const rect = el.getBoundingClientRect();
                const movie = /\\.(?:mp4|webm|mov)(?:[?#]|$)/i.test(src);
                const audio = /\\.(?:mp3|wav|m4a|ogg)(?:[?#]|$)/i.test(src);
                return !audio && (movie || (el.videoWidth >= 160 && el.videoHeight >= 90))
                    && rect.width >= 160 && rect.height >= 90;
            }"""))
        except Exception:
            return False

    @staticmethod
    def _studio_editor_ready(body, title_ready, transfer_active, progress):
        """Recognize a saved Studio draft as editable after ingest.

        Studio keeps a draft marked ``Saved as private`` while HD processing
        continues.  That state already has the Details editor mounted and is
        safe for metadata entry; treating every processing/progress element as
        an active file transfer left the draft stuck indefinitely.
        """
        if not title_ready:
            return False
        saved_draft = bool(re.search(
            r"\bsaved\s+as\s+(?:private|draft|public|unlisted)\b", body or "", re.I
        ))
        active_transfer = bool(re.search(
            r"\bupload(?:ing|\s+in\s+progress)\b|\bremaining\b|\b\d+\s*%", body or "", re.I
        ))
        if saved_draft and not active_transfer:
            return True
        return not transfer_active and not progress

    def _send(self, prompt, expected=None):
        if not prompt.strip():
            raise ValueError("Enter a Gemini prompt for this step.")
        def submit(w, allow_elicitation=True, preserve_model=False):
            page = self._page(w, "gemini")
            # A completed YouTube upload can leave Studio's modal as the
            # foreground tab. Repeat-workflow may still start the next Gemini
            # step in the background, which looks like a frozen upload. Always
            # foreground Gemini before reading or submitting its next prompt.
            try:
                page.bring_to_front()
            except Exception:
                pass
            pending = self.manifest.get("pending")
            if pending:
                same_chat = self._same_gemini_chat(pending.get("url", ""), page.url)
                if pending["prompt"] != prompt or not same_chat:
                    raise RuntimeError("A previous Gemini prompt is unresolved. Review the chat before starting a new run.")
                # Newer manifests record an explicit injection acknowledgement.
                # Older manifests do not, so validate their live composer once
                # before deciding whether the pending turn is still active.
                if not pending.get("injection_verified"):
                    before = pending.get("before") or {}
                    draft = self._composer_text(self._composer(page))
                    current = self._snapshot(page)
                    active = self._stop_visible(page)
                    accepted = bool(
                        active is not None
                        or current.get("count", 0) > before.get("count", 0)
                        or draft != prompt.strip()
                    )
                    if accepted:
                        pending["injection_verified"] = True
                        pending["injection_verified_at"] = datetime.now().isoformat(timespec="seconds")
                        self.manifest["pending"] = pending
                        self._save()
                    else:
                        # The old run left the authored text unsent.  Clear
                        # only the checkpoint and re-inject it once; do not
                        # wait on an unrelated stale response.
                        self.manifest.pop("pending", None)
                        self._save()
                        self.status("injection", "Previous Gemini prompt was not accepted; reinjecting the exact step.")
                # On app restart the manifest is loaded before the browser
                # state.  If Gemini is still actively generating this exact
                # pending prompt, consume that response first.  Returning
                # ``existing_generation=False`` here made the quota monitor
                # mistake a stale Neon banner for a new failure, stop the live
                # render, and repeatedly route the same prompt to Helium.
                if self._stop_visible(page):
                    return pending["before"], pending.get("phase") == "elicitation", True
                current = self._snapshot(page)
                before = pending.get("before") or {}
                # A stopped turn can leave the pending manifest behind after
                # the browser has already removed its Stop control.  If no new
                # response was appended (or the newest response explicitly
                # says the task was stopped), it is safe to submit this same
                # authored prompt once more using the currently selected model.
                stopped = bool(re.search(r"\b(?:you stopped this task|generation stopped)\b", current.get("text", ""), re.I))
                if current.get("count", 0) <= before.get("count", 0) or stopped:
                    self.manifest.pop("pending", None)
                    self._save()
                else:
                    return pending["before"], pending.get("phase") == "elicitation", False
            # A process can exit after Gemini accepts the prompt but before
            # the response checkpoint is saved. Reuse that live turn only when
            # this run recorded that it started injecting this exact prompt.
            # The per-run user-turn baseline prevents a new cycle from
            # mistaking an older identical Step 02/Step 26 prompt for its own.
            auto_state = self.manifest.get("auto_step") or {}
            injection_started = (
                auto_state.get("injection_started") is True
                and auto_state.get("injection_prompt") == prompt
            )
            if injection_started and "injection_user_count_before" not in auto_state:
                existing_turn = self._latest_user_turn(page)
                auto_state["injection_user_count_before"] = int(existing_turn.get("turn_count", 0) or 0)
                self._save()
            if self._stop_visible(page):
                # A generation may have been started manually or by an older
                # runner process before its pending manifest was written. Do
                # not throw this back to the engine (which would spin retries
                # every three seconds); let _send poll this active response to
                # completion, then inject the authored step once the composer
                # is idle.
                return self._snapshot(page), False, True
            if injection_started:
                existing_turn = self._latest_user_turn(page)
                count_before = int(auto_state.get("injection_user_count_before", 0) or 0)
                turn_count = int(existing_turn.get("turn_count", 0) or 0)
                if (
                    existing_turn.get("prompt", "").strip() == prompt.strip()
                    and turn_count > count_before
                ):
                    current = self._snapshot(page)
                    active = self._stop_visible(page)
                    response_count = int(current.get("count", 0) or 0)
                    baseline_count = response_count - 1 if existing_turn.get("has_response") else response_count
                    before = {"text": "", "media": [], "count": max(0, baseline_count)}
                    self.manifest["pending"] = {
                        "prompt": prompt,
                        "before": before,
                        "url": page.url,
                        "injection_verified": True,
                        "injection_reused": True,
                        "injection_verified_at": datetime.now().isoformat(timespec="seconds"),
                        "injection_response_count": response_count,
                    }
                    self._save()
                    self.status(
                        "injection",
                        "Found the exact step already accepted in Gemini; reusing it instead of injecting a duplicate.",
                    )
                    return before, False, active is not None
            if not preserve_model:
                self._select_model(page)
            before = self._snapshot(page)
            if allow_elicitation and self._elicitation_visible(page):
                self.manifest["pending"] = {"prompt": prompt, "before": before,
                                             "url": page.url, "phase": "elicitation"}
                self._save()
                self._resolve_elicitation(page)
                return before, True, False
            composer = self._composer(page)
            draft = (composer.inner_text() if composer.get_attribute("contenteditable") == "true"
                     else composer.input_value()).strip()
            if draft and draft != prompt.strip():
                # A previous failed run or a manually typed draft must not
                # block the authored workflow.  Preserve it in the run
                # manifest for audit/recovery, then clear only the Gemini
                # composer before injecting this step.
                self.manifest["discarded_draft"] = draft
                self._save()
                self.status("draft", "Cleared a stale Gemini draft before injecting the next workflow step.")
                composer.fill("")
            elif draft == prompt.strip():
                # The exact step was already typed but not sent; reuse it and
                # avoid creating a duplicate draft.
                pass
            composer.fill(prompt)
            written = self._composer_text(composer)
            if written != prompt.strip():
                self.manifest.pop("pending", None)
                self._save()
                raise RuntimeError(
                    "Gemini prompt injection failed: the live composer did not contain "
                    "the exact authored Step after it was filled."
                )
            self._ensure_active()
            self.manifest["pending"] = {
                "prompt": prompt,
                "before": before,
                "url": page.url,
                "model": self._current_gemini_model(page) or self._active_gemini_model or MEDIA_FALLBACK_MODEL,
            }
            self._save()
            send = self._visible(page.get_by_role("button", name=re.compile(r"^send( message| prompt)?$", re.I)))
            # Gemini's Angular send button can be visibly enabled yet remain
            # covered by its re-rendering toolbar; Playwright reports a click
            # timeout even though the keyboard submit path works.  Submit a
            # contenteditable Gemini composer with Enter first, then fall back
            # to a forced/DOM click.  Keep textarea-based synthetic/legacy
            # composers on their button path.
            if composer.get_attribute("contenteditable") == "true":
                try:
                    composer.press("Enter")
                except Exception:
                    if send is None:
                        raise
                    try:
                        send.click(force=True, timeout=5000)
                    except Exception:
                        send.evaluate("el => el.click()")
            elif send is not None:
                try:
                    send.click(force=True, timeout=5000)
                except Exception:
                    send.evaluate("el => el.click()")
            else:
                composer.press("Enter")
            verification = self._validate_prompt_injection(page, prompt, before)
            pending = self.manifest.get("pending") or {}
            pending.update({
                "injection_verified": True,
                "injection_verified_at": datetime.now().isoformat(timespec="seconds"),
                "injection_response_count": verification.get("response_count", 0),
            })
            self.manifest["pending"] = pending
            self._save()
            self.status("injection", "Gemini accepted the authored step; waiting for its own response.")
            return before, False, False

        def wait_for_response(before, deadline, *, clear_pending=True, expected_kind=expected):
            last = None
            stable_since = time.monotonic()
            next_status = time.monotonic() + 30
            next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
            next_quota_probe = 0.0
            next_quota_status = 0.0
            quota_hold = False
            elicitation_resolved = False
            quota_notice_logged = False
            stale_quota_notice_logged = False
            # Quota resets are not workflow failures.  Once a provider limit
            # is visible, keep this exact authored prompt pending and continue
            # live checks beyond the ordinary response timeout until the user
            # explicitly cancels or the provider accepts it.
            while (time.monotonic() < deadline or quota_hold) and not self.cancel.is_set():
                def read(w):
                    page = self._page(w, "gemini")
                    busy = self._stop_visible(page) or self._visible(
                        page.locator('[role="progressbar"], mat-progress-spinner, mat-spinner')
                    ) is not None
                    raw_quota = self._quota_notice(page)
                    # A quota banner is often left in Gemini's shared
                    # composer after an earlier image-generation turn.  It
                    # must only gate steps that actually require a media
                    # artifact; planning, review, synchronization, script,
                    # and other text steps can complete normally underneath
                    # the stale banner.
                    quota = self._quota_notice(page) if self._quota_applies(expected_kind) else ""
                    # A prompt can produce a clarification card after it was
                    # sent (especially image/video planning requests).  Keep
                    # that card separate from the authored workflow response
                    # so it is resolved automatically rather than treated as
                    # a completed step with no artifact.
                    option = self._elicitation_visible(page)
                    current_model = self._current_gemini_model(page)
                    return (self._snapshot(page), busy,
                            self._artifact_count(page, expected_kind) if expected_kind else 1,
                            option, quota, raw_quota, current_model,
                            self._workspace_full_notice(page))
                (snapshot, busy, artifacts, elicitation, quota, raw_quota,
                 current_model, workspace_notice) = self._call(read)
                if workspace_notice:
                    # A full Gemini workspace is conversation-scoped.  Move
                    # this exact authored step to a fresh Task chat instead
                    # of retrying the same full conversation or falling back
                    # to Chat.  _rollover_workspace writes the pending
                    # manifest before returning, so a process restart can
                    # resume the new chat without duplicating the prompt.
                    self.status(
                        "workspace_rollover",
                        "Gemini workspace is full; opening the next numbered Task chat and continuing this step.",
                    )
                    before = self._call(
                        lambda w: self._rollover_workspace(w, prompt, workspace_notice),
                        timeout=90,
                        service="gemini",
                    )
                    last = None
                    stable_since = time.monotonic()
                    quota_hold = False
                    elicitation_resolved = False
                    next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
                    continue
                # Gemini can leave the Stop response control mounted while it
                # finalizes an attached file.  A real video artifact together
                # with the provider's explicit completion text is already a
                # terminal response; do not wait for that stale control to
                # disappear before downloading it.
                if (
                    busy
                    and expected_kind == "video"
                    and artifacts
                    and re.search(r"\b(?:complete|ready to download|exported)\b", snapshot.get("text", ""), re.I)
                ):
                    busy = False
                if raw_quota and not quota and not stale_quota_notice_logged:
                    self.status(
                        "model",
                        "Gemini shows an image-quota banner, but this step is text/planning; continuing without pausing."
                    )
                    stale_quota_notice_logged = True
                # Gemini can leave an old Image Limit Reached banner in the
                # shared composer after a later video export has completed.
                # Once this turn is idle and the new response exposes the
                # expected artifact, the artifact is authoritative; do not
                # reroute or abandon a valid video because of that stale
                # banner.
                if quota and expected_kind in ("image", "video") and not busy and artifacts and snapshot != before:
                    quota = ""
                if quota:
                    quota_hold = True
                    self.manifest["quota_notice"] = quota
                    pending = self.manifest.get("pending") or {}
                    # Runs created before automatic model routing have no
                    # model marker.  Their pending image/video request was
                    # authored against Neon, so migrate it to Helium once.
                    source_model = pending.get("model")
                    if pending and not source_model:
                        source_model = MEDIA_PRIMARY_MODEL
                    source_model = source_model or current_model
                    if source_model == MEDIA_PRIMARY_MODEL or (
                        source_model == MEDIA_FALLBACK_MODEL and current_model != MEDIA_FALLBACK_MODEL
                    ):
                        self.status("model", "Neon limit reached; switching this step to Helium automatically.")
                        self.manifest.pop("pending", None)
                        self._save()

                        def reroute(w):
                            page = self._page(w, "gemini")
                            self._stop_generation(page)
                            if not self._switch_model(page, MEDIA_FALLBACK_MODEL):
                                # This is commonly a transient picker
                                # re-render immediately after stopping Neon.
                                # Leave the prompt pending so the engine can
                                # retry the same step, rather than declaring a
                                # permanent failure or resending it manually.
                                raise RuntimeError(
                                    "Gemini's Helium fallback is temporarily unavailable; "
                                    "the pending step will be retried without resending the prompt."
                                )
                            self._active_gemini_model = MEDIA_FALLBACK_MODEL
                            # Keep the selected fallback for this retry.  A
                            # normal submit prefers Neon, which would
                            # immediately switch back from Helium and create
                            # the quota/reroute loop seen after a restart.
                            return submit(w, allow_elicitation=False, preserve_model=True)[0]

                        before = self._call(reroute, timeout=90, service="gemini")
                        last = None
                        stable_since = time.monotonic()
                        next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
                        continue
                    # A Neon limit banner remains visible in Gemini's shared
                    # composer after the picker has moved to Helium.  It is a
                    # stale Neon notice, not a Helium failure; keep monitoring
                    # the active fallback response instead of pausing.
                    if current_model == MEDIA_FALLBACK_MODEL:
                        # A Helium limit is a temporary provider state, not a
                        # reason to stop the workflow.  Keep the prompt
                        # pending, refresh the chat every few minutes, and
                        # probe Neon first so the preferred model is used as
                        # soon as its limit resets.
                        if source_model == MEDIA_FALLBACK_MODEL and not busy and not artifacts:
                            now = time.monotonic()
                            if now >= next_quota_status:
                                self.status(
                                    "quota_wait",
                                    f"{quota} Helium is limited; keeping this step alive and checking Neon again in {int(MEDIA_REFRESH_INTERVAL)}s.",
                                )
                                self.manifest["quota_wait"] = {
                                    "model": MEDIA_FALLBACK_MODEL,
                                    "next_check_seconds": int(MEDIA_REFRESH_INTERVAL),
                                    "checked_at": datetime.now().isoformat(timespec="seconds"),
                                }
                                self._save()
                                next_quota_status = now + 30
                            if now >= next_quota_probe:
                                def probe_quota(w):
                                    page = self._page(w, "gemini")
                                    page.reload(wait_until="domcontentloaded", timeout=60000)
                                    return (
                                        self._current_gemini_model(page),
                                        self._quota_notice(page) if self._quota_applies(expected_kind) else "",
                                    )

                                try:
                                    probed_model, probed_quota = self._call(
                                        probe_quota, timeout=90, service="gemini"
                                    )
                                    current_model = probed_model or current_model
                                    quota = probed_quota
                                except Exception as exc:
                                    self.status("quota_wait", f"Realtime quota check failed; retrying: {exc}")
                                next_quota_probe = now + MEDIA_REFRESH_INTERVAL
                                if not quota:
                                    # The limit reset while we were waiting.
                                    # Re-submit the same pending prompt once;
                                    # no new workflow step or duplicate prompt
                                    # is created.
                                    quota_hold = False
                                    self.manifest.pop("quota_notice", None)
                                    self.manifest.pop("quota_wait", None)
                                    before, _, existing_generation = self._call(
                                        lambda w: submit(w, allow_elicitation=False)
                                    )
                                    last = None
                                    stable_since = time.monotonic()
                                    next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
                                    continue
                                # Prefer Neon whenever its picker becomes
                                # available; otherwise use Helium only if it
                                # is currently selectable.
                                target = (
                                    MEDIA_PRIMARY_MODEL
                                    if current_model != MEDIA_PRIMARY_MODEL
                                    else MEDIA_FALLBACK_MODEL
                                )
                                try:
                                    switched = self._call(
                                        lambda w: self._switch_model(self._page(w, "gemini"), target),
                                        timeout=90,
                                        service="gemini",
                                    )
                                except Exception as exc:
                                    switched = False
                                    self.status("quota_wait", f"Model availability check failed; retrying: {exc}")
                                if switched:
                                    self._active_gemini_model = target
                                    before, _, existing_generation = self._call(
                                        lambda w: submit(
                                            w,
                                            allow_elicitation=False,
                                            preserve_model=True,
                                        )
                                    )
                                    last = None
                                    stable_since = time.monotonic()
                                    next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
                                    continue
                        if not quota_notice_logged:
                            self.status("model", "Neon is limited; continuing with Helium.")
                            quota_notice_logged = True
                    else:
                        # Keep an unknown/primary-model limit in the same
                        # realtime hold.  The branch above will probe and
                        # switch to the alternate model on the next check.
                        now = time.monotonic()
                        if now >= next_quota_status:
                            self.status(
                                "quota_wait",
                                f"{quota} {current_model or MEDIA_PRIMARY_MODEL} is limited; keeping this step alive and checking again in {int(MEDIA_REFRESH_INTERVAL)}s.",
                            )
                            self.manifest["quota_wait"] = {
                                "model": current_model or MEDIA_PRIMARY_MODEL,
                                "next_check_seconds": int(MEDIA_REFRESH_INTERVAL),
                                "checked_at": datetime.now().isoformat(timespec="seconds"),
                            }
                            self._save()
                            next_quota_status = now + 30
                else:
                    quota_hold = False
                    quota_notice_logged = False
                if not elicitation:
                    elicitation_resolved = False
                if elicitation and not busy and not elicitation_resolved:
                    self.status("clarification", "Gemini asked for a choice; selecting the first option before continuing.")
                    self._call(lambda w: self._resolve_elicitation(self._page(w, "gemini")))
                    before = snapshot
                    last = snapshot
                    stable_since = time.monotonic()
                    elicitation_resolved = True
                    self.cancel.wait(1)
                    continue
                if snapshot != last or busy:
                    last, stable_since = snapshot, time.monotonic()
                if (snapshot != before and (snapshot["text"] or snapshot["media"])
                        and not busy and artifacts
                        and time.monotonic() - stable_since >= 5):
                    self.manifest["last_response"] = snapshot["text"]
                    if snapshot["text"]:
                        responses = self.manifest.setdefault("responses", [])
                        filename = f"response-{len(responses) + 1:03d}.txt"
                        (self.run_dir / filename).write_text(snapshot["text"], encoding="utf-8")
                        responses.append(filename)
                    if clear_pending:
                        self.manifest.pop("pending", None)
                    self._save()
                    return snapshot["text"], snapshot
                # A long Gemini generation can leave the page's DOM stuck at
                # an old state even though the backend has finished.  Reload
                # the configured chat periodically, keep the pending manifest,
                # and continue reading state; never resubmit this prompt.
                now = time.monotonic()
                if now >= next_state_refresh:
                    def refresh_state(w):
                        page = self._page(w, "gemini")
                        page.reload(wait_until="domcontentloaded", timeout=60000)
                        return page.url
                    elapsed = int(MEDIA_REFRESH_INTERVAL)
                    self.status("refresh", f"Refreshing Gemini state after {elapsed}s while waiting for the response.")
                    try:
                        self._call(refresh_state, timeout=90, service="gemini")
                        last = None
                        stable_since = time.monotonic()
                    except Exception as exc:
                        self.status("refresh", f"Gemini state refresh failed; continuing to monitor: {exc}")
                    next_state_refresh = time.monotonic() + MEDIA_REFRESH_INTERVAL
                if time.monotonic() >= next_status:
                    self.status("waiting", f"Waiting for Gemini {expected_kind or 'response'} · "
                                f"{int(3600 - (deadline - time.monotonic()))}s elapsed")
                    next_status = time.monotonic() + 30
                self.cancel.wait(1)
            raise RuntimeError("Gemini response was cancelled or timed out. The prompt was not resent.")

        deadline = time.monotonic() + 3600
        # Check the newest response before submitting into the current chat.
        # Gemini's 20 GB workspace lock is conversation-scoped, so sending a
        # retry there can never succeed.  Rollover submits the authored prompt
        # exactly once in the new Task chat and returns its pre-send snapshot.
        workspace_notice = self._call(
            lambda w: self._workspace_full_notice(self._page(w, "gemini"))
        )
        if workspace_notice:
            before = self._call(
                lambda w: self._rollover_workspace(w, prompt, workspace_notice),
                timeout=90,
                service="gemini",
            )
            elicitation_handled = False
            existing_generation = False
        else:
            before, elicitation_handled, existing_generation = self._call(
                lambda w: submit(w, allow_elicitation=True)
            )
        while existing_generation and not self.cancel.is_set():
            self.status("waiting", "Gemini is already generating; waiting for that response before sending this step.")
            # Consume the active response without treating it as this authored
            # step. Once it becomes idle, submit() below injects the correct
            # prompt. The pending manifest is intentionally untouched here.
            wait_for_response(before, deadline, clear_pending=False, expected_kind=None)
            before, elicitation_handled, existing_generation = self._call(
                lambda w: submit(w, allow_elicitation=True)
            )
        if elicitation_handled:
            # Finish Gemini's clarification turn first.  It is an internal
            # prerequisite, not the authored workflow output.
            _, clarification = wait_for_response(before, deadline, clear_pending=False, expected_kind=None)
            self.manifest.pop("pending", None)
            self._save()
            before, _, existing_generation = self._call(lambda w: submit(w, allow_elicitation=False))
            while existing_generation and not self.cancel.is_set():
                self.status("waiting", "Gemini is already generating; waiting for that response before sending this step.")
                wait_for_response(before, deadline, clear_pending=False, expected_kind=None)
                before, _, existing_generation = self._call(
                    lambda w: submit(w, allow_elicitation=False)
                )
        response, _ = wait_for_response(before, deadline, expected_kind=expected)
        return response

    def _download(self, kind, index=-1, allow_unlabelled_thumbnail=False):
        def save(w):
            page = self._page(w, "gemini")
            # Gemini can paint the final text before attaching the MP4 node.
            # Give the already-completed turn a bounded settling window
            # instead of failing Step 25 and needlessly retrying the prompt.
            response = None
            artifact_deadline = time.monotonic() + 45
            while response is None and time.monotonic() < artifact_deadline:
                candidate = self._artifact_response(
                    page,
                    kind,
                    allow_unlabelled_thumbnail=allow_unlabelled_thumbnail,
                    thumbnail_title=(self.manifest.get("metadata") or {}).get("title", ""),
                )
                if candidate is not None and self._artifact_count(
                    page,
                    kind,
                    allow_unlabelled_thumbnail=allow_unlabelled_thumbnail,
                    thumbnail_title=(self.manifest.get("metadata") or {}).get("title", ""),
                ):
                    response = candidate
                    break
                time.sleep(0.5)
            if response is None:
                raise RuntimeError(f"No completed Gemini {kind} artifact is available to download.")
            is_image_kind = kind in ("image", "thumbnail")
            # Some Gemini revisions omit the response wrapper around a
            # finished export.  The artifact search can return the page itself
            # in that case, and all following locators intentionally work on
            # either scope.
            media = response.locator("video" if kind == "video" else "img")
            candidates = [item for item in media.all() if item.is_visible()]
            if kind == "video":
                candidates = [item for item in candidates if self._usable_video(item)]
            else:
                candidates = [item for item in candidates if self._usable_image(item)]
            direct_video = self._visible(response.locator(
                'button[aria-label*="download video" i], a[download][href*=".mp4" i]'
            )) if kind == "video" else None
            selected = None
            if not candidates and direct_video is None:
                raise RuntimeError(f"The latest Gemini response has no visible {kind}.")
            if candidates:
                if kind == "thumbnail":
                    # Prefer Gemini's native 1280x720 thumbnail when both
                    # 1280x720 and 1600x900 variants are exposed.  They are
                    # often visually identical, but selecting the named
                    # YouTube resolution makes the artifact identity stable
                    # and avoids accidentally choosing a poster frame.
                    native = []
                    for item in candidates:
                        try:
                            width = int(item.get_attribute("width") or 0)
                            height = int(item.get_attribute("height") or 0)
                            if not width or not height:
                                dimensions = item.evaluate(
                                    "el => [el.naturalWidth || 0, el.naturalHeight || 0]"
                                )
                                width, height = int(dimensions[0]), int(dimensions[1])
                            if (width, height) == (1280, 720):
                                native.append(item)
                        except Exception:
                            continue
                    if native:
                        selected = native[-1]
                    elif not -len(candidates) <= index < len(candidates):
                        raise RuntimeError(f"The requested {kind} is no longer visible.")
                    else:
                        selected = candidates[index]
                elif not -len(candidates) <= index < len(candidates):
                    raise RuntimeError(f"The requested {kind} is no longer visible.")
                else:
                    selected = candidates[index]
                if is_image_kind:
                    # Blob-backed image cards may not expose a stable browser
                    # download artifact.  Capture the rendered image element
                    # itself first; this is deterministic and preserves the
                    # generated frame without relying on a transient temp
                    # download owned by the browser process.
                    try:
                        selected.scroll_into_view_if_needed(timeout=5000)
                        rendered = selected.screenshot(type="png", animations="disabled")
                        path = self.run_dir / "image-source.png"
                        if path.exists():
                            path = self.run_dir / ("image-source-" + uuid.uuid4().hex[:6] + ".png")
                        path.write_bytes(rendered)
                        return path
                    except Exception:
                        pass
                    # Gemini renders most generated images as blob URLs inside
                    # an image-button and exposes no download control for
                    # those cards.  Fetch the rendered bytes in the page
                    # context; this keeps the workflow fully automatic while
                    # preserving the visible-control fallback below.
                    try:
                        payload = selected.evaluate("""async el => {
                            const src = el.currentSrc || el.src || '';
                            if (!src) return null;
                            const response = await fetch(src);
                            if (!response.ok) return null;
                            const blob = await response.blob();
                            const bytes = new Uint8Array(await blob.arrayBuffer());
                            let binary = '';
                            for (let i = 0; i < bytes.length; i += 0x8000) {
                                binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
                            }
                            return {mime: blob.type || 'image/png', b64: btoa(binary)};
                        }""")
                        if payload and payload.get("b64"):
                            mime = (payload.get("mime") or "image/png").lower()
                            ext = {"image/jpeg": ".jpg", "image/jpg": ".jpg",
                                   "image/webp": ".webp", "image/png": ".png"}.get(mime, ".png")
                            path = self.run_dir / ("image-source" + ext)
                            if path.exists():
                                path = self.run_dir / ("image-source-" + uuid.uuid4().hex[:6] + ext)
                            path.write_bytes(base64.b64decode(payload["b64"]))
                            return path
                    except Exception:
                        pass
                # For a finished native video, stream the signed source
                # directly. Waiting for Playwright's browser Download object
                # can hang on very large exports, and its in-memory fallback
                # is capped at roughly 512 MB.
                if kind == "video":
                    source = selected.evaluate("el => el.currentSrc || el.src || ''")
                    if source and re.search(r"(?:\.mp4|/download(?:\?|$))", source, re.I):
                        path = self.run_dir / "video.mp4"
                        if path.exists():
                            path = self.run_dir / ("video-" + uuid.uuid4().hex[:6] + ".mp4")
                        try:
                            self.status("download", "Streaming the finished Gemini MP4 in authenticated ranges.")
                            return self._stream_video_source(page, source, path)
                        except Exception as exc:
                            self.status("download", f"Direct video streaming failed; trying Studio download: {exc}")
                selected.scroll_into_view_if_needed(timeout=5000)
                try:
                    selected.hover(force=True, timeout=5000)
                except Exception:
                    # Gemini's play overlay can intercept a normal hover while
                    # controls animate.  Dispatch a DOM hover on the same
                    # selected artifact instead of targeting another player.
                    selected.evaluate("el => { el.dispatchEvent(new MouseEvent('mouseenter', {bubbles:true})); el.dispatchEvent(new MouseEvent('mouseover', {bubbles:true})); }")
            label = r"download video" if kind == "video" else r"download (?:the )?(?:full size|image)"
            button = direct_video or self._visible(response.get_by_role("button", name=re.compile(label, re.I)))
            if button is None and is_image_kind and selected is not None:
                # Blob-backed Gemini images expose Download under the
                # per-image overflow menu rather than as a hover button.
                try:
                    container = selected.locator("xpath=../..")
                    more = self._visible(container.get_by_role("button", name=re.compile(r"^more options$", re.I)))
                    if more is not None:
                        more.click(force=True, timeout=5000)
                        button = self._visible(page.get_by_role("menuitem", name=re.compile(r"^download$", re.I)))
                except Exception:
                    button = None
            if button is None and selected is not None:
                # Image download controls are attached to the selected
                # full-width-image container and are only made visible after
                # hovering that image.  Scope the fallback to that container
                # so a hidden toolbar icon cannot be mistaken for the control.
                button = selected.locator("xpath=..").locator(
                    'button[data-test-id="download-button"], button[aria-label*="download" i]'
                ).first
                if not self._visible(button):
                    # Hovering can replace the image component (notably for
                    # blob-backed images).  Re-query the live response after
                    # the replacement instead of retaining a detached
                    # locator from the old component.
                    button = self._visible(page.locator(
                        'button[data-test-id="download-button"], button[aria-label*="download" i]'
                    ))
            if button is None and kind == "video":
                share = self._visible(response.get_by_role("button", name=re.compile(r"^share", re.I)))
                if share is not None:
                    share.click()
                    button = self._visible(page.get_by_role("button", name=re.compile(label, re.I)))
            if button is None:
                raise RuntimeError(f"Gemini's {kind} download control was not found.")
            with page.expect_download(timeout=60000) as info:
                self._ensure_active()
                try:
                    button.click(no_wait_after=True, force=True)
                except Exception:
                    fresh = self._visible(page.locator(
                        'button[data-test-id="download-button"], button[aria-label*="download" i]'
                    ))
                    if fresh is not None:
                        fresh.click(no_wait_after=True, force=True)
                    else:
                        button.evaluate("el => el.click()")
            download = info.value
            ext = Path(download.suggested_filename).suffix.lower()
            allowed = (".mp4", ".webm", ".mov") if kind == "video" else (".png", ".jpg", ".jpeg", ".webp")
            if ext not in allowed:
                raise ValueError(f"Unexpected {kind} download format {ext}.")
            path = self.run_dir / (kind + ext if kind == "video" else kind + "-source" + ext)
            if path.exists():
                path = self.run_dir / (kind + "-" + uuid.uuid4().hex[:6] + ext)
            try:
                download.save_as(path)
            except Exception:
                # Large Gemini exports can cancel Playwright's Download
                # artifact while the browser still exposes the signed MP4
                # URL in the rendered <video>.  Stream that same URL with the
                # authenticated browser cookies instead of asking Gemini to
                # render again or accepting a lower-resolution substitute.
                if kind != "video" or selected is None:
                    raise
                source = selected.evaluate("el => el.currentSrc || el.src || ''")
                if not source:
                    raise
                cookies = page.context.cookies(source)
                temp_path = path.with_suffix(path.suffix + ".part")
                try:
                    # Use Playwright's browser-context request first.  It
                    # shares the authenticated browser network path (and can
                    # resolve Google's signed download host even when the
                    # runner process has no direct DNS route).  The response
                    # is kept in memory only for this one bounded artifact;
                    # the 2 GB free-space guard lives outside this function.
                    # APIResponse.body() materializes the entire export and
                    # Chromium rejects native Full-HD renders above its
                    # ~512-MB string limit. Stream the signed URL in chunks
                    # instead; this preserves the native 1920x1080 artifact.
                    request = urllib.request.Request(
                        source,
                        headers={
                            "User-Agent": "Mozilla/5.0",
                            "Referer": page.url,
                            "Cookie": "; ".join(
                                f"{item['name']}={item['value']}"
                                for item in cookies
                            ),
                        },
                    )
                    with urllib.request.urlopen(request, timeout=900) as response:
                        with temp_path.open("wb") as output:
                            while True:
                                chunk = response.read(4 * 1024 * 1024)
                                if not chunk:
                                    break
                                output.write(chunk)
                    temp_path.replace(path)
                except Exception as browser_download_error:
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
                    # Retain a direct authenticated stream as a fallback for
                    # environments where APIRequestContext is unavailable.
                    request = urllib.request.Request(
                        source,
                        headers={
                            "User-Agent": "Mozilla/5.0",
                            "Referer": page.url,
                            "Cookie": "; ".join(f"{item['name']}={item['value']}" for item in cookies),
                        },
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=900) as response, temp_path.open("wb") as output:
                            while True:
                                chunk = response.read(1024 * 1024)
                                if not chunk:
                                    break
                                output.write(chunk)
                        temp_path.replace(path)
                    except Exception:
                        try:
                            temp_path.unlink()
                        except OSError:
                            pass
                        raise browser_download_error
            return path
        path = self._call(save, timeout=180)
        if kind == "thumbnail":
            destination = self.run_dir / "thumbnail.jpg"
            if destination.exists():
                destination = self.run_dir / ("thumbnail-" + uuid.uuid4().hex[:6] + ".jpg")
            prepare_thumbnail(path, destination)
            path = destination
            # This marker is deliberately separate from the path.  It lets a
            # resumed run reject an old MP4 poster frame and request the
            # explicit Gemini thumbnail instead of reusing a mismatched file.
            self.manifest["thumbnail_source"] = "gemini"
        self.manifest[kind] = str(path)
        self._save()
        return str(path)

    def _upload(self):
        if self.manifest.get("upload_saved"):
            # Resuming after a crash can reach Step 26 even though Studio had
            # already saved the video. Treat that confirmed result as
            # success and keep the retry idempotent; never start a second
            # upload for an artifact whose save was recorded.
            if not self.manifest.get("local_cleanup"):
                self._cleanup_uploaded_media()
            # A prior interrupted attempt may have left an error string in the
            # manifest.  A confirmed save is authoritative; do not surface a
            # stale failure after the upload has already published.
            if self.manifest.pop("upload_error", None) is not None:
                self._save()
            return self.manifest.get("studio_page") or self.manifest.get("youtube_video_url") or "saved"
        resuming_upload = bool(self.manifest.get("upload_started") and not self.manifest.get("upload_saved"))
        expected = channel_id(self.youtube)
        if self.audience not in ("made for kids", "not made for kids"):
            raise ValueError("Choose the video's audience before uploading.")
        self.manifest["upload_visibility"] = self.visibility
        video = Path(self.manifest.get("video", ""))
        thumbnail = Path(self.manifest.get("thumbnail", ""))
        if not video.is_file() or not thumbnail.is_file():
            raise ValueError("Save the video and thumbnail before uploading.")
        # Keep the upload path tied to the native Gemini render.  In
        # particular, never fall back to a browser-size 640x360 compatibility
        # copy merely because an earlier CDP transfer hit a file-size limit.
        # The local browser test fixture intentionally uses a text placeholder
        # instead of a real MP4.  Production runs always take this branch and
        # therefore cannot upload a sub-HD or unreadable artifact.
        if not getattr(self, "test_pages", None):
            video_info = verify_full_hd_video(video)
            self.manifest["video_resolution"] = {
                "width": video_info["width"],
                "height": video_info["height"],
                "fps": video_info["fps"],
                "duration_seconds": video_info["duration_seconds"],
            }
            self._save()
        metadata = parse_metadata(json.dumps(self.manifest.get("metadata", {})))
        # Record one immutable identity before touching Studio.  This both
        # validates the exact native video/thumbnail and binds the complete
        # metadata set to them.  A resumed run must match the same identity;
        # a changed file is never silently uploaded under the old title.
        identity = self._build_upload_identity(video, thumbnail, metadata)
        if not resuming_upload:
            duplicate = self._adopt_saved_upload_by_identity(identity)
            if duplicate:
                return duplicate

        def upload_stage(stage, detail):
            """Persist a human-readable upload checkpoint before each action."""
            self.manifest["upload_stage"] = stage
            history = self.manifest.setdefault("upload_log", [])
            history.append({
                "at": datetime.now().isoformat(timespec="seconds"),
                "stage": stage,
                "detail": detail,
            })
            self.manifest["upload_log"] = history[-40:]
            self._save()
            self.status("upload", detail)

        def record_saved_video(video_id, detail):
            """Persist the positive Studio result before returning to the engine."""
            edit_url = f"https://studio.youtube.com/video/{video_id}/edit"
            self.manifest.update({
                "upload_saved": True,
                "upload_stage": "saved",
                "upload_visibility": self.visibility,
                "studio_page": edit_url,
                "youtube_video_id": video_id,
                "youtube_video_url": f"https://youtu.be/{video_id}",
                "thumbnail_uploaded": True,
            })
            self.manifest.pop("upload_error", None)
            self.manifest.pop("thumbnail_verification_required", None)
            upload_stage("saved", detail)
            return edit_url

        def upload_failed(exc):
            message = str(exc)
            self.manifest["upload_error"] = message
            if re.search(r"one-time verification|custom thumbnail|verify your channel", message, re.I):
                self.manifest["thumbnail_verification_required"] = True
                self.manifest["upload_stage"] = "verification_required"
            else:
                self.manifest["upload_stage"] = "failed"
            self._save()

        def upload(w):
            self._ensure_active()
            key = self._session_key("youtube")
            # Studio opens an interrupted draft editor in a separate upload
            # tab (``videos/upload?...udvid=...``).  Prefer that live editor
            # over the dashboard page remembered by the session.
            page = next((candidate for context in (w.browser.contexts if w.browser else [])
                         for candidate in context.pages
                         if not candidate.is_closed() and channel_id(candidate.url)
                         and "/videos/upload" in candidate.url
                         and ("udvid=" in candidate.url or "d=ud" in candidate.url)), None)
            if page is None:
                page = self._page(w, "youtube", True)
            w.pages[key] = page
            try:
                page.bring_to_front()
            except Exception:
                pass
            def adopt_published_confirmation():
                """Adopt a publish that completed before the transport saw its toast."""
                try:
                    body = page.locator("body").inner_text(timeout=3000) or ""
                except Exception:
                    body = ""
                if not re.search(r"^Video published$", body, re.I | re.M):
                    return None
                for link in page.locator('a[href*="youtu.be/"]').all():
                    try:
                        href = link.get_attribute("href") or ""
                    except Exception:
                        href = ""
                    match = re.search(r"youtu\.be/([\w-]+)", href)
                    if match:
                        video_id = match.group(1)
                        return record_saved_video(
                            video_id,
                            "YouTube Studio already confirmed this upload as published.",
                        )
                return None
            def thumbnail_verification_notice():
                notice = page.get_by_text(re.compile(
                    r"one-time verification needed|custom thumbnails daily|verify your channel",
                    re.I,
                ))
                return self._visible_text(notice) is not None

            def require_thumbnail_verification_if_blocked():
                if thumbnail_verification_notice():
                    raise RuntimeError(
                        "YouTube requires one-time channel verification before accepting a custom thumbnail. "
                        "Complete the verification in Studio, then Resume this step; the existing thumbnail is preserved."
                    )
            # A publish can succeed while the automation transport is waiting
            # for Studio's short toast.  On the next retry, adopt that visible
            # confirmation instead of reopening the details form or starting a
            # second upload.
            # Only adopt a published confirmation while resuming this same
            # manifest.  A repeat cycle deliberately starts a fresh manifest;
            # reusing the previous cycle's toast would mark a new video as
            # uploaded without sending its MP4.
            if resuming_upload:
                require_thumbnail_verification_if_blocked()
                published_marker = self._visible_text(page.get_by_text(
                    re.compile(r"^Video published$", re.I), exact=True
                ))
                if published_marker is not None:
                    video_link = self._visible(page.locator('a[href*="youtu.be/"]'))
                    href = video_link.get_attribute("href") if video_link is not None else ""
                    match = re.search(r"youtu\.be/([\w-]+)", href or "")
                    if match:
                        video_id = match.group(1)
                        return record_saved_video(
                            video_id,
                            "YouTube Studio already confirmed this upload as published.",
                        )
                adopted = adopt_published_confirmation()
                if adopted:
                    return adopted
            if not channel_id(page.url):
                page.wait_for_url(re.compile(r"https://studio\.youtube\.com/channel/UC[\w-]{22}"), timeout=30000)
            actual = channel_id(page.url)
            if not actual or (expected and actual != expected):
                raise RuntimeError("YouTube Studio did not open the configured channel.")
            saved_channel = self.manifest.get("channel_id")
            if saved_channel and saved_channel != actual:
                raise RuntimeError("The YouTube channel changed during this run.")
            self.manifest["channel_id"] = actual

            def wait_for_upload_ready(upload_page, timeout=900, require_editor=False, allow_interrupted=False):
                """Do not edit metadata or click Next while Studio is uploading."""
                # The dashboard also contains an ``Upload interrupted`` row and
                # a ``Resume upload`` button.  Never inspect that page as if it
                # were the upload editor: stale dashboard text made the old
                # retry path abort immediately after clicking Resume.
                if require_editor and "/videos/upload" not in (upload_page.url or ""):
                    raise RuntimeError(
                        "YouTube Studio did not open the upload editor after resuming the interrupted draft."
                    )
                deadline = time.monotonic() + timeout
                quiet = 0
                last_report = 0.0
                while time.monotonic() < deadline:
                    self._ensure_active()
                    require_thumbnail_verification_if_blocked()
                    try:
                        body = upload_page.locator("body").inner_text(timeout=1500) or ""
                    except Exception:
                        body = ""
                    # The channel dashboard remains mounted behind the upload
                    # dialog and can contain unrelated progress/"remaining"
                    # text.  Use the dialog's own text for ingest readiness so
                    # a completed private draft is not held by hidden rows.
                    dialog_body = body
                    try:
                        upload_dialog = upload_page.locator("ytcp-uploads-dialog").last
                        if upload_dialog.count() and upload_dialog.is_visible():
                            dialog_body = upload_dialog.inner_text(timeout=1500) or body
                    except Exception:
                        pass
                    if re.search(r"upload interrupted|resume upload", body, re.I):
                        # A real upload editor can briefly retain a stale
                        # dashboard fragment while Polymer repaints.  Treat it
                        # as an interrupted draft only when the editor itself
                        # has no title field and no replacement file has been
                        # selected.  After Resume upload, Studio keeps that
                        # dashboard text while the native MP4 is being
                        # re-ingested; the selected file is the authoritative
                        # signal that the retry is active.
                        editor_title = self._visible(upload_page.locator("#title-textarea #textbox"))
                        selected_file = False
                        try:
                            selected_file = any(
                                int(item.evaluate("el => el.files ? el.files.length : 0")) > 0
                                for item in upload_page.locator('input[type="file"]').all()
                            )
                        except Exception:
                            selected_file = False
                        if editor_title is not None or (require_editor and (selected_file or allow_interrupted)):
                            time.sleep(1)
                            continue
                        self.manifest["upload_interrupted"] = True
                        raise RuntimeError(
                            "YouTube Studio reports an interrupted upload. "
                            "The video remains resumable; retry Step 26 to continue it."
                        )
                    complete = bool(re.search(
                        r"upload complete|processing will begin|video uploaded|upload successful",
                        body,
                        re.I,
                    ))
                    uploading = bool(re.search(
                        r"uploading|upload in progress|processing video|remaining|\b\d+\s*%",
                        body,
                        re.I,
                    ))
                    # Do not treat every element whose CSS class happens to
                    # contain ``progress`` as an active transfer. Studio's
                    # completed video player and timeline use that word too.
                    progress = self._visible(upload_page.locator(
                        '#upload-progress, '
                        '[id*="upload" i][role="progressbar"], '
                        '[aria-label*="upload" i][role="progressbar"]'
                    )) is not None
                    title_ready = self._visible(upload_page.locator("#title-textarea #textbox")) is not None
                    # The upload dialog can be fully usable while Studio's
                    # dashboard (mounted behind it) still contains stale
                    # transfer/progress text.  Check the controls and badges
                    # that are actually visible in the editor before allowing
                    # metadata entry.  This is deliberately independent of
                    # the dashboard body and of Polymer's progress elements.
                    editor_controls_ready = (
                        self._visible_text(upload_page.locator("#title-textarea #textbox")) is not None
                        and self._visible_text(upload_page.locator("#description-textarea #textbox")) is not None
                        and self._visible_text(upload_page.get_by_text(
                            re.compile(r"^Saved as private$|^Saved as draft$|^Saved as public$|^Saved as unlisted$", re.I)
                        )) is not None
                        and (
                            self._visible_text(upload_page.locator(
                                '[aria-label="Upload complete"], '
                                '[aria-label="Finished processing"], '
                                '[aria-label*="Checks complete" i]'
                            )) is not None
                            or self._visible_text(upload_page.get_by_text(
                                re.compile(r"^Upload complete$|^Finished processing$|^Checks complete(?:\.|$)", re.I)
                            )) is not None
                        )
                        and self._visible_text(upload_page.get_by_role("button", name="Next", exact=True)) is not None
                    )
                    # Once Studio mounts the Details title field, the native
                    # MP4 has already been accepted by the upload editor.  It
                    # may continue showing "processing up to HD" and a video
                    # timeline/progress element while server-side renditions
                    # are prepared; those are not an active file transfer and
                    # must not hold the workflow for the full timeout.  Only
                    # explicit transfer markers (uploading/remaining/% or an
                    # upload-progress element) keep the wait open.
                    transfer_active = bool(
                        re.search(r"uploading|upload in progress|remaining|\b\d+\s*%", body, re.I)
                    ) or progress
                    editor_ready = editor_controls_ready or self._studio_editor_ready(
                        dialog_body, title_ready, transfer_active, progress
                    )
                    if (title_ready or editor_controls_ready) and (
                        complete or editor_ready or (not uploading and not progress)
                    ):
                        quiet += 1
                        if quiet >= 4:
                            upload_stage("upload_ready", "Studio finished ingesting the video; metadata entry is now safe.")
                            return
                    else:
                        quiet = 0
                    now = time.monotonic()
                    if now - last_report >= 15:
                        upload_stage(
                            "uploading",
                            "Waiting for YouTube Studio to finish ingesting the video before entering metadata.",
                        )
                        last_report = now
                    time.sleep(1)
                raise TimeoutError(
                    "YouTube Studio did not finish ingesting the video within 15 minutes; "
                    "the upload was left resumable."
                )

            def find_saved_video():
                """Return an existing upload only after checking the same package.

                Studio can finish saving after Playwright loses its publish
                toast. Search all already-open Studio pages first, then inspect
                the matching video's details in a temporary tab. Never navigate
                away from an active resumable upload dialog.
                """
                wanted = (metadata.get("title") or "").strip()
                def package_was_verified_before_save():
                    """Require the run log to bind tags/thumb to the exact pre-save package."""
                    stages = [entry.get("stage") for entry in self.manifest.get("upload_log", [])]
                    try:
                        save_index = max(index for index, stage in enumerate(stages) if stage == "saving")
                    except ValueError:
                        save_index = len(stages)
                    before_save = stages[:save_index]
                    try:
                        validated_index = max(
                            index for index, stage in enumerate(before_save) if stage == "validated"
                        )
                    except ValueError:
                        return False
                    relevant = before_save[:validated_index + 1]
                    return "thumbnail_verified" in relevant and "tags_verified" in relevant

                package_verified = package_was_verified_before_save()

                def pages_for_channel():
                    pages = []
                    browser = getattr(w, "browser", None)
                    for context in getattr(browser, "contexts", []) or []:
                        for candidate_page in getattr(context, "pages", []) or []:
                            try:
                                if candidate_page.is_closed() or channel_id(candidate_page.url) != actual:
                                    continue
                                if all(candidate_page is not item for item in pages):
                                    pages.append(candidate_page)
                            except Exception:
                                continue
                    try:
                        if not page.is_closed() and channel_id(page.url) == actual:
                            if all(page is not item for item in pages):
                                pages.insert(0, page)
                    except Exception:
                        pass
                    return pages

                def verified_edit_url(video_id):
                    """Verify exact title/description/public state and accepted thumbnail."""
                    edit_url = f"https://studio.youtube.com/video/{video_id}/edit"
                    if not package_verified:
                        # A title and description alone do not prove that tags
                        # and the custom thumbnail belonged to this upload.
                        return None
                    for candidate_page in pages_for_channel():
                        try:
                            if re.search(rf"/video/{re.escape(video_id)}/edit(?:$|[?#])", candidate_page.url or ""):
                                if self._saved_edit_page_matches(candidate_page, metadata, self.visibility):
                                    return record_saved_video(
                                        video_id,
                                        "Matched the saved Studio details page to the validated upload package.",
                                    )
                        except Exception:
                            continue

                    contexts = getattr(getattr(w, "browser", None), "contexts", []) or []
                    context = next(iter(contexts), None)
                    if context is None:
                        return None
                    temporary = None
                    try:
                        temporary = context.new_page()
                        temporary.goto(edit_url, wait_until="domcontentloaded", timeout=30000)
                        try:
                            temporary.locator("#title-textarea #textbox").wait_for(
                                state="visible", timeout=15000
                            )
                        except Exception:
                            return None
                        if self._saved_edit_page_matches(temporary, metadata, self.visibility):
                            return record_saved_video(
                                video_id,
                                "Matched the saved Studio details page to the validated upload package.",
                            )
                    except Exception:
                        return None
                    finally:
                        if temporary is not None:
                            try:
                                temporary.close()
                            except Exception:
                                pass
                    return None

                # A live detail page is the strongest signal and avoids
                # redirecting or disturbing an upload editor behind it.
                for candidate_page in pages_for_channel():
                    match = re.search(r"/video/([\w-]+)/edit(?:$|[?#])", candidate_page.url or "")
                    if match and package_verified and self._saved_edit_page_matches(
                        candidate_page, metadata, self.visibility
                    ):
                        return record_saved_video(
                            match.group(1),
                            "Matched the open Studio details page to the validated upload package.",
                        )

                def scan_saved_rows(candidate_page):
                    links = candidate_page.locator('a[href*="/video/"]')
                    for candidate in links.all():
                        try:
                            text = (candidate.inner_text(timeout=1500) or "").strip()
                            if not wanted or wanted.casefold() not in text.casefold():
                                continue
                            status_text = candidate.evaluate(
                                """(el) => {
                                    let node = el;
                                    for (let i = 0; i < 7 && node; i++, node = node.parentElement) {
                                        const value = (node.innerText || '');
                                        if (/Private|Public|Unlisted|Uploaded|Processing/i.test(value)) return value;
                                    }
                                    return '';
                                }"""
                            ) or ""
                            if not re.search(r"Private|Public|Unlisted|Uploaded|Processing", status_text, re.I) \
                                    or re.search(r"Draft|Upload interrupted", status_text, re.I):
                                continue
                            if not re.search(rf"\b{re.escape(self.visibility)}\b", status_text, re.I):
                                # Never turn an accidentally private Studio
                                # draft into a successful public upload.
                                continue
                            href = candidate.get_attribute("href") or ""
                            match = re.search(r"/video/([\w-]+)(?:/edit)?", href)
                            if match:
                                video_id = match.group(1)
                                verified = verified_edit_url(video_id)
                                if verified:
                                    return verified
                        except Exception:
                            continue
                    return None

                pages = pages_for_channel()
                for candidate_page in pages:
                    if "/videos/upload" in (candidate_page.url or ""):
                        # It is safe to read the underlying row but never to
                        # navigate this live editor away during reconciliation.
                        existing = scan_saved_rows(candidate_page)
                        if existing:
                            return existing
                        continue
                    existing = scan_saved_rows(candidate_page)
                    if existing:
                        return existing

                # Use a short-lived tab for the content list if the current
                # page is an upload editor or there is no channel-content tab.
                # This leaves a resumable transfer and the user's existing tab
                # untouched while we reconcile an ambiguous Save result.
                contexts = getattr(getattr(w, "browser", None), "contexts", []) or []
                context = next(iter(contexts), None)
                if context is None:
                    return None
                temporary = None
                try:
                    temporary = context.new_page()
                    temporary.goto(
                        f"https://studio.youtube.com/channel/{actual}/videos",
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                    try:
                        temporary.locator('a[href*="/video/"]').first.wait_for(
                            state="attached", timeout=15000
                        )
                    except Exception:
                        return None
                    return scan_saved_rows(temporary)
                except Exception:
                    return None
                finally:
                    if temporary is not None:
                        try:
                            temporary.close()
                        except Exception:
                            pass

            # A previous save may have completed after the runner lost its
            # toast. Adopt it before attempting any new upload.
            if resuming_upload:
                existing = find_saved_video()
                if existing:
                    return existing
            # A retry can arrive while Studio's Upload videos modal is still
            # open.  Reuse that modal; clicking Create again is intercepted by
            # its backdrop and would turn a recoverable retry into a failure.
            # File inputs are often present in Studio's DOM even while the
            # Create menu/upload dialog is closed.  Counting hidden inputs
            # made retries skip Create → Upload and then wait forever on
            # hidden title fields.  Require a visible modal marker instead.
            upload_markers = page.get_by_text(re.compile(
                r"Upload videos?|Drag and drop video files|Title \(required\)|Upload complete|Processing will begin",
                re.I,
            ))
            upload_modal_open = page.locator('input[type="file"]').count() > 0 and (
                self._visible(upload_markers) is not None
            )
            # Studio's resumed draft editor uses ``?d=ud`` and may not keep a
            # file input mounted after the transfer has completed.  It is
            # still the live upload editor and should be reused directly.
            if "d=ud" in page.url:
                # ``?d=ud`` is also used by Studio for the dashboard row that
                # says "Upload interrupted".  Do not mistake that row for a
                # live editor merely because it has a hidden .mp4 input.  A
                # real resumed editor exposes the title field (or an active
                # upload marker) before metadata can be entered.
                upload_modal_open = (
                    self._visible(page.locator("#title-textarea #textbox")) is not None
                    or self._visible(page.locator(
                        '[role="progressbar"], #upload-progress'
                    )) is not None
                    or (
                        self._visible(page.get_by_text(re.compile(
                            r"Upload complete|Processing will begin|Uploading",
                            re.I,
                        ))) is not None
                        and self._visible(page.get_by_text(re.compile(
                            r"Resume upload|Upload interrupted",
                            re.I,
                        ))) is None
                    )
                )
            if not resuming_upload and "/videos/upload" in (page.url or ""):
                # A previous cycle may have left Studio's publish dialog open.
                # Navigate to the content page before Create → Upload videos so
                # the new cycle cannot reuse that completed draft or its file
                # inputs.  The authenticated browser stays open and is reused.
                content_url = f"https://studio.youtube.com/channel/{actual}/videos"
                try:
                    page.goto(content_url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(1500)
                except Exception as exc:
                    if "interrupted by another navigation" not in str(exc):
                        raise
                    page.wait_for_load_state("domcontentloaded", timeout=30000)
                upload_modal_open = False
            if resuming_upload and not upload_modal_open:
                # If the browser closed after the file transfer, Studio keeps
                # the item as the newest private Draft.  Reopen that draft
                # rather than uploading the same video a second time.
                content_url = f"https://studio.youtube.com/channel/{actual}/videos"
                try:
                    page.goto(content_url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:
                    if "interrupted by another navigation" not in str(exc):
                        raise
                    page.wait_for_load_state("domcontentloaded", timeout=30000)
                # Studio can paint the row several seconds after the route
                # resolves, and its custom button briefly exists as a hidden
                # duplicate.  Poll the exact visible control instead of
                # immediately falling through to the unrelated Edit draft
                # action.
                resume = None
                resume_deadline = time.monotonic() + 30
                while time.monotonic() < resume_deadline and resume is None:
                    for candidate in (
                        self._visible(page.get_by_role(
                            "button", name=re.compile(r"^resume upload$", re.I)
                        )),
                        self._visible(page.locator('button[aria-label="Resume upload"]')),
                        self._visible_text(page.get_by_text("Resume upload", exact=True)),
                    ):
                        if candidate is not None:
                            resume = candidate
                            break
                    if resume is None:
                        page.wait_for_timeout(500)
                if resume is not None:
                    upload_stage("resume_upload", "Found Studio's interrupted upload; reopening it and re-selecting the native MP4.")
                    # Do not click the Resume button here.  Studio wires it to
                    # a native Windows file picker; clicking it leaves that
                    # modal open and DOM automation then talks to the stale
                    # dashboard behind it.  The hidden .mp4 input is already
                    # attached to the row, so setting it directly dispatches
                    # the same change event without opening the OS picker.
                    editor = None
                    editor_deadline = time.monotonic() + 30
                    while time.monotonic() < editor_deadline:
                        candidates = [candidate for context in w.browser.contexts for candidate in context.pages
                                      if not candidate.is_closed() and channel_id(candidate.url)
                                      and "/videos/upload" in candidate.url]
                        editor = next((candidate for candidate in candidates
                                       if "udvid=" in candidate.url or "d=ud" in candidate.url), None)
                        if editor is None and "/videos/upload" in page.url:
                            editor = page
                        if editor is not None:
                            break
                        time.sleep(0.25)
                    if editor is None:
                        raise RuntimeError(
                            "Resume upload did not open a YouTube Studio upload editor tab."
                        )
                    page = editor
                    w.pages[key] = page
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    page.wait_for_timeout(1500)
                    file_inputs = page.locator('input[type="file"]')
                    file_input = file_inputs.first
                    file_input.wait_for(state="attached", timeout=30000)
                    self._set_file_input(page, file_input, video)
                    self.manifest["upload_started"] = True
                    self.manifest["upload_interrupted"] = False
                    upload_stage("file_selected", "Studio accepted the native video file for the interrupted-upload retry; waiting for ingest.")
                    self._save()
                    upload_modal_open = True
                    wait_for_upload_ready(page, require_editor=True, allow_interrupted=True)
                if upload_modal_open:
                    pass
                else:
                    draft_locator = page.get_by_text(re.compile(r"^edit draft$", re.I))
                    try:
                        draft_locator.first.wait_for(state="visible", timeout=30000)
                    except Exception:
                        pass
                    draft = self._visible(draft_locator)
                    if draft is None:
                        raise RuntimeError("The interrupted YouTube upload was not found as an editable draft.")
                    before_pages = {id(candidate) for context in w.browser.contexts for candidate in context.pages}
                    try:
                        draft.click(timeout=10000)
                    except Exception:
                        draft.click(force=True)
                    deadline = time.monotonic() + 30000 / 1000
                    while time.monotonic() < deadline:
                        candidates = [candidate for context in w.browser.contexts for candidate in context.pages
                                      if not candidate.is_closed() and channel_id(candidate.url)
                                      and "/videos/upload" in candidate.url]
                        editor = next((candidate for candidate in candidates
                                       if "udvid=" in candidate.url or "d=ud" in candidate.url), None)
                        if editor is not None:
                            page = editor
                            w.pages[key] = page
                            page.bring_to_front()
                            break
                        time.sleep(0.25)
                    upload_modal_open = "/videos/upload" in page.url and (
                        "udvid=" in page.url or "d=ud" in page.url
                    )
            if resuming_upload:
                # Re-check resumed editors too; they may expose the form while
                # Studio is still transferring the replacement file.
                wait_for_upload_ready(page, require_editor=True, allow_interrupted=True)
            if not upload_modal_open:
                create = self._visible(page.get_by_role("button", name=re.compile(r"^create$", re.I)))
                # Studio's current custom-element header exposes the visible
                # label as a div without an ARIA button role.  Keep the role
                # locator first, but fall back to the exact visible label so
                # the normal Create -> Upload videos path remains reliable
                # across Studio variants.
                if create is None:
                    create = self._visible_text(page.get_by_text("Create", exact=True))
                if create is None:
                    # Last-resort DOM fallback: the header label is the only
                    # exact "Create" node on the Studio content page, even
                    # when Playwright's visibility probe races a Polymer
                    # repaint.  The click below is forced and remains scoped
                    # to this exact label.
                    candidate = page.get_by_text("Create", exact=True)
                    if candidate.count():
                        create = candidate.first
                if create is None:
                    # Studio can return from ``domcontentloaded`` before its
                    # Polymer header is painted.  Give the exact label a
                    # short bounded window to appear instead of failing a
                    # valid authenticated page on the first probe.
                    candidate = page.get_by_text("Create", exact=True)
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline and create is None:
                        try:
                            if candidate.count() and candidate.first.is_visible():
                                create = candidate.first
                                break
                        except Exception:
                            pass
                        time.sleep(0.5)
                if create is None:
                    raise RuntimeError("YouTube Studio Create button was not found.")
                try:
                    create.click(timeout=10000)
                except Exception:
                    create.click(force=True)
                menu = self._visible(page.get_by_text(re.compile(r"^Upload videos?$", re.I)))
                if menu is None:
                    menu = self._visible_text(page.get_by_text(re.compile(r"^Upload videos?$", re.I)))
                if menu is None:
                    candidate = page.get_by_text(re.compile(r"^Upload videos?$", re.I))
                    if candidate.count():
                        menu = candidate.first
                if menu is None:
                    raise RuntimeError("YouTube Studio Upload videos option was not found.")
                try:
                    menu.click(timeout=10000)
                except Exception:
                    menu.click(force=True)
            # Studio variants differ here: some expose accept="video/*";
            # others expose a single hidden file input with an empty accept
            # attribute.  The upload dialog is already scoped by the Create →
            # Upload videos action, so the first file input is safe fallback.
            if not resuming_upload:
                file_inputs = page.locator('input[type="file"]')
                file_input = None
                for candidate in file_inputs.all():
                    accept = (candidate.get_attribute("accept") or "").casefold()
                    if "video" in accept or not accept:
                        file_input = candidate
                        break
                if file_input is None:
                    raise RuntimeError("YouTube Studio video file input was not found.")
                file_input.wait_for(state="attached", timeout=15000)
                self._ensure_active()
                self._set_file_input(page, file_input, video)
                # Mark the run as resumable only after Chrome has accepted
                # the file.  Setting this flag before ``set_input_files`` made
                # a transport error look like an interrupted Studio draft,
                # causing the next retry to search for a draft that never
                # existed.
                self.manifest["upload_started"] = True
                self.manifest["upload_interrupted"] = False
                upload_stage("file_selected", "Studio accepted the native video file; waiting for upload completion.")
                self._save()
                wait_for_upload_ready(page)
            # The upload editor is rendered over the channel dashboard.  The
            # dashboard can contain its own Public/Save/Next labels, so all
            # metadata actions below must be scoped to Studio's upload dialog
            # rather than queried from the whole page.
            dialog = page.locator("ytcp-uploads-dialog").last
            if dialog.count() == 0 or dialog.locator("#title-textarea #textbox").count() == 0:
                dialog = page.locator('[role="dialog"]').last
            if dialog.count() == 0 or dialog.locator("#title-textarea #textbox").count() == 0:
                # Browser fixtures and older Studio builds render the upload
                # form directly in the page without a dialog wrapper.
                dialog = page
            title = dialog.locator("#title-textarea #textbox").first
            # Large native Full HD uploads can remain on Studio's draft page
            # while the server finishes ingesting the file.  The title and
            # description editor is not mounted until that ingest completes;
            # a 30-second wait incorrectly marked a valid upload as failed
            # and left an unresumable-looking draft.  Keep the step pending
            # and wait through the normal Studio ingest window instead.
            title.wait_for(state="visible", timeout=60000)
            require_thumbnail_verification_if_blocked()
            upload_stage("metadata", "Entering the title and full description after Studio confirmed the upload.")
            title.fill(metadata["title"])
            try:
                actual_title = (title.inner_text(timeout=2000) or "").strip()
            except Exception:
                actual_title = ""
            if actual_title != metadata["title"].strip():
                raise RuntimeError(
                    "YouTube Studio did not retain the exact title for this upload; refusing to submit mismatched metadata."
                )
            description = dialog.locator("#description-textarea #textbox").first
            description.wait_for(state="visible", timeout=30000)
            description_text = metadata["description"]
            for attempt in range(3):
                description.fill(description_text)
                page.wait_for_timeout(700)
                try:
                    actual_description = description.inner_text(timeout=2000)
                except Exception:
                    actual_description = ""
                if actual_description.strip() == description_text.strip():
                    break
                if attempt == 2:
                    raise RuntimeError(
                        "YouTube Studio did not retain the complete description before submission."
                    )
            upload_stage("metadata_verified", f"Verified title and description ({len(description_text)} characters).")
            # Studio does not mount the thumbnail input until the Details tab
            # has finished painting.  On a retry it may instead expose the
            # already-uploaded thumbnail button and remove the input entirely.
            # Never select the first file input blindly: that is frequently the
            # native MP4 input and setting the JPG on it leaves Studio without a
            # thumbnail while the automation continues to Save.
            def thumbnail_preview_present():
                for locator in (
                    dialog.locator(
                        'button[aria-label*="uploaded thumbnail" i], '
                        'button[aria-label*="thumbnail preview" i], '
                        '[id*="thumbnail" i] img[src^="blob:"]'
                    ),
                    dialog.get_by_text(re.compile(r"uploaded thumbnail|thumbnail uploaded", re.I)),
                ):
                    if self._visible(locator) is not None:
                        return True
                return False

            def thumbnail_upload_pending():
                """Return True while Studio is still transferring the image."""
                pending = dialog.locator(
                    '.ytcpThumbnailUploaderUploading, '
                    '[aria-label*="uploading thumbnail" i], '
                    '[aria-label*="thumbnail uploading" i]'
                )
                if self._visible(pending) is not None:
                    return True
                if self._visible_text(dialog.get_by_text(
                    re.compile(r"^Uploading(?:…|\.\.\.)?$", re.I), exact=True
                )) is not None:
                    return True
                # Polymer can put the status text in a shadow-root node that
                # Playwright cannot address directly. The dialog's rendered
                # text still contains a standalone ``Uploading…`` line.
                try:
                    body = dialog.inner_text(timeout=1500) or ""
                except Exception:
                    body = ""
                return bool(re.search(r"(?m)^\s*Uploading(?:…|\.\.\.)?\s*$", body, re.I))

            def wait_for_thumbnail_upload(timeout=120):
                """Wait for Studio to finish, not merely accept, the image file."""
                deadline = time.monotonic() + timeout
                last_report = 0.0
                while time.monotonic() < deadline:
                    require_thumbnail_verification_if_blocked()
                    fixture_file_accepted = False
                    if getattr(self, "test_pages", None):
                        try:
                            fixture_file_accepted = bool(thumb and int(thumb.evaluate(
                                "el => el.files ? el.files.length : 0"
                            )))
                        except Exception:
                            fixture_file_accepted = False
                    if not thumbnail_upload_pending() and (
                        thumbnail_preview_present() or fixture_file_accepted
                    ):
                        return True
                    now = time.monotonic()
                    if now - last_report >= 15:
                        upload_stage(
                            "thumbnail_uploading",
                            "Waiting for YouTube Studio to finish uploading the custom thumbnail before continuing.",
                        )
                        last_report = now
                    time.sleep(0.5)
                raise TimeoutError(
                    "YouTube Studio kept the custom thumbnail in Uploading state; "
                    "the workflow remains resumable and did not submit incomplete metadata."
                )

            thumb = None
            thumbnail_deadline = time.monotonic() + 30
            while time.monotonic() < thumbnail_deadline and thumb is None:
                candidates = dialog.locator('input[type="file"]').all()
                # Prefer an explicit image input.  Some Studio revisions use
                # accept="image/*,video/*", so checking for image is more
                # reliable than a hard-coded id.
                for candidate in candidates:
                    accept = (candidate.get_attribute("accept") or "").casefold()
                    if "image" in accept:
                        thumb = candidate
                        break
                if thumb is None:
                    # If Studio has not mounted the input yet, expose it by
                    # opening the thumbnail chooser.  This click is bounded
                    # and only targets the upload dialog's thumbnail control.
                    chooser = self._visible(dialog.get_by_text(
                        re.compile(r"^(custom thumbnail|upload thumbnail)$", re.I),
                        exact=False,
                    ))
                    if chooser is not None:
                        try:
                            chooser.click(timeout=5000)
                        except Exception:
                            chooser.click(force=True)
                    page.wait_for_timeout(500)
                    continue
            if thumb is None and thumbnail_preview_present():
                wait_for_thumbnail_upload()
                upload_stage(
                    "thumbnail_verified",
                    "Studio already has the completed thumbnail from an earlier upload attempt.",
                )
            else:
                if thumb is None:
                    raise RuntimeError("YouTube Studio did not expose the thumbnail file input.")
                completed = False
                for attempt in range(2):
                    self._set_file_input(page, thumb, thumbnail)
                    require_thumbnail_verification_if_blocked()
                    thumbnail_deadline = time.monotonic() + 30
                    accepted_thumbnail = 0
                    while time.monotonic() < thumbnail_deadline:
                        try:
                            accepted_thumbnail = int(thumb.evaluate(
                                "el => el.files ? el.files.length : 0"
                            ))
                        except Exception:
                            accepted_thumbnail = 0
                        if accepted_thumbnail >= 1 or thumbnail_preview_present():
                            break
                        time.sleep(0.25)
                    if accepted_thumbnail < 1 and not thumbnail_preview_present():
                        raise RuntimeError(
                            "YouTube Studio did not accept the thumbnail file; upload was not submitted."
                        )
                    try:
                        wait_for_thumbnail_upload()
                        completed = True
                        break
                    except TimeoutError:
                        if attempt == 0:
                            upload_stage(
                                "thumbnail_retry",
                                "Studio did not finish the thumbnail transfer; retrying the same verified image once.",
                            )
                            continue
                        raise
                if not completed:
                    raise TimeoutError("YouTube Studio did not finish the custom thumbnail upload.")
                upload_stage("thumbnail_verified", "Studio finished and displayed the 16:9 custom thumbnail.")
            audience_text = "Yes, it's made for kids" if self.audience == "made for kids" else "No, it's not made for kids"
            radio = self._visible(dialog.get_by_text(audience_text, exact=False))
            if radio is None:
                raise RuntimeError("Could not find the audience choice in YouTube Studio.")
            upload_stage("audience", "Selecting the audience setting.")
            radio.click()
            if not self._selected(radio):
                raise RuntimeError("YouTube Studio did not confirm the audience choice.")
            if metadata["tags"]:
                more = self._visible(dialog.get_by_text(re.compile(r"^Show more$", re.I)))
                if more is not None:
                    more.click()
                tags = self._visible(dialog.locator('input[aria-label*="tags" i], #tags-container input'))
                if tags is None:
                    raise RuntimeError("Could not find the YouTube tags field.")
                tags.fill(", ".join(metadata["tags"]))
                tags.press("Enter")
                page.wait_for_timeout(500)
                try:
                    tag_value = (tags.input_value(timeout=2000) or "").casefold()
                except Exception:
                    tag_value = ""
                try:
                    tag_container_text = (dialog.locator("#tags-container").inner_text(timeout=2000) or "").casefold()
                except Exception:
                    tag_container_text = ""
                combined_tags = tag_value + " " + tag_container_text
                if any(tag.casefold() not in combined_tags for tag in metadata["tags"]):
                    raise RuntimeError(
                        "YouTube Studio did not retain the exact tags for this upload; refusing to submit mismatched metadata."
                    )
                upload_stage("tags_verified", "Verified the exact YouTube tags field.")
            desired_visibility = self.visibility.upper()
            visibility_label = desired_visibility.capitalize()

            def find_visibility_choice():
                choice = self._visible(dialog.locator(
                    f'#{self.visibility}-radio-button, '
                    f'[role="radio"][name="{desired_visibility}"], '
                    f'tp-yt-paper-radio-button[name="{desired_visibility}"], '
                    f'[data-value="{desired_visibility}"], '
                    f'[aria-label*="{visibility_label}" i]'
                ))
                if choice is not None:
                    return choice
                choice = self._visible(dialog.get_by_text(
                    re.compile(rf"^{re.escape(visibility_label)}$", re.I)
                ))
                if choice is not None:
                    return choice
                return self._visible_text(dialog.get_by_text(
                    re.compile(rf"^{re.escape(visibility_label)}$", re.I)
                ))

            visibility_choice = None
            for _ in range(3):
                self._ensure_active()
                visibility_choice = find_visibility_choice()
                if visibility_choice is not None:
                    break
                force_next = False
                nxt = self._visible(dialog.get_by_role("button", name=re.compile(r"^Next$", re.I)))
                if nxt is None:
                    nxt = self._visible_text(dialog.get_by_text("Next", exact=True))
                    force_next = nxt is not None
                if nxt is None:
                    candidate = dialog.get_by_text("Next", exact=True)
                    if candidate.count():
                        nxt = candidate.first
                        force_next = True
                if nxt is None:
                    raise RuntimeError("YouTube Studio is waiting for an additional upload choice.")
                previous_step = None
                try:
                    previous_step = dialog.locator('[aria-selected="true"], [selected]').first.get_attribute("id")
                except Exception:
                    pass
                # Wait for Studio to enable Next.  Clicking while the details
                # component is still committing metadata can silently advance
                # with stale values or interrupt the upload.
                next_deadline = time.monotonic() + 60
                while time.monotonic() < next_deadline:
                    try:
                        if not nxt.is_disabled():
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)
                try:
                    if nxt.is_disabled():
                        raise RuntimeError("YouTube Studio Next remained disabled while advancing the upload.")
                except Exception as exc:
                    if "remained disabled" in str(exc):
                        raise
                if force_next:
                    nxt.click(force=True, timeout=120000)
                else:
                    nxt.click(timeout=120000)
                upload_stage("next", "Waiting for Studio to finish the current upload step before continuing.")
                # Confirm that the current step actually changed before the
                # next action.  This prevents the fast-click loop that used to
                # submit Details repeatedly while Studio was still repainting.
                transition_deadline = time.monotonic() + 30
                while time.monotonic() < transition_deadline:
                    current_step = None
                    try:
                        current_step = dialog.locator('[aria-selected="true"], [selected]').first.get_attribute("id")
                    except Exception:
                        pass
                    if current_step and current_step != previous_step:
                        break
                    page.wait_for_timeout(500)
            # Studio paints the visibility screen asynchronously after the
            # third Next click.  Querying only once here races that repaint
            # and used to report a valid draft as "Private not found".
            visibility_deadline = time.monotonic() + 60
            while visibility_choice is None and time.monotonic() < visibility_deadline:
                visibility_choice = find_visibility_choice()
                if visibility_choice is None:
                    time.sleep(0.5)
            if visibility_choice is None:
                raise RuntimeError(f"Could not verify {self.visibility} visibility.")
            upload_stage("visibility", f"Selecting {self.visibility} visibility and waiting for Studio confirmation.")
            try:
                visibility_choice.click(force=True, timeout=10000)
            except Exception:
                visibility_choice.evaluate("el => el.click()")
            if not self._selected(visibility_choice):
                # Studio's radio component updates aria-checked asynchronously;
                # re-query the live component once before failing the upload.
                confirmed = self._visible(page.locator(
                    f'#{self.visibility}-radio-button[aria-checked="true"], '
                    f'[role="radio"][name="{desired_visibility}"][aria-checked="true"], '
                    f'tp-yt-paper-radio-button[name="{desired_visibility}"][aria-checked="true"]'
                ))
                # Some Studio builds render the selected choice as a text
                # label with no radio semantics.  We have already clicked the
                # exact Private label above; accept that build's state rather
                # than treating a missing aria attribute as a public upload.
                if confirmed is None and not (
                    visibility_choice is not None
                    and (visibility_choice.inner_text() or "").strip().casefold() == self.visibility
                ):
                    raise RuntimeError(
                        f"YouTube Studio did not confirm {self.visibility} visibility."
                    )
            # Everything that can be checked before submission has now been
            # checked against the same package identity.  Keep this audit
            # record so a later resume can distinguish a real saved upload
            # from a fast click that merely closed the dialog.
            validation = self.manifest.setdefault("upload_validation", {})
            validation.update({
                "studio_title": metadata["title"],
                "studio_description_sha256": hashlib.sha256(
                    description_text.encode("utf-8")
                ).hexdigest(),
                "studio_tags": list(metadata.get("tags", [])),
                "studio_thumbnail": True,
                "studio_visibility": self.visibility,
                "checked_before_save": True,
            })
            self._save()
            upload_stage(
                "validated",
                "Validated the same video identity, title, description, tags, thumbnail, and visibility before Save.",
            )
            self.manifest["upload_save_attempted"] = True
            self._save()
            # Studio replaces the footer when the Visibility tab paints.  A
            # Save locator captured before that repaint becomes a detached or
            # hidden node; poll the dialog and reacquire the live button just
            # before clicking it.
            save = None
            save_deadline = time.monotonic() + 60
            while time.monotonic() < save_deadline and save is None:
                save = self._visible(dialog.get_by_role("button", name=re.compile(r"^(Save|Done|Publish)$", re.I)))
                if save is None:
                    save = self._visible_text(dialog.get_by_text(re.compile(r"^(Save|Done|Publish)$", re.I), exact=True))
                if save is None:
                    candidate = dialog.get_by_text(re.compile(r"^(Save|Done|Publish)$", re.I), exact=True)
                    if candidate.count():
                        try:
                            if candidate.first.is_visible() and candidate.first.is_enabled():
                                save = candidate.first
                        except Exception:
                            pass
                if save is None:
                    page.wait_for_timeout(500)
            if save is None:
                raise RuntimeError("YouTube Studio Save/Publish is not ready. Review the upload dialog.")
            before_save = getattr(self, "before_upload_save", None)
            if before_save is not None:
                before_save(page, metadata)
            self._ensure_active()
            upload_stage("saving", "Submitting the completed metadata, thumbnail, audience, and public visibility.")
            # Re-check the current node once more immediately before the
            # action; this avoids clicking a stale hidden footer after a tab
            # transition.
            live_save = self._visible(dialog.get_by_role("button", name=re.compile(r"^(Save|Done|Publish)$", re.I)))
            if live_save is not None:
                save = live_save
            save_click_error = None
            try:
                save.click(timeout=120000)
            except Exception as exc:
                # A Playwright timeout can happen after Studio accepted the
                # click. Do not click Save a second time while that result is
                # ambiguous; the confirmation/reconciliation loop below will
                # adopt the existing video or leave this same draft resumable.
                save_click_error = exc
                upload_stage(
                    "save_ack_pending",
                    "Studio did not acknowledge the Save click; checking the current upload before any retry.",
                )
            publish_anyway_clicked = False
            def publish_anyway_if_required():
                """Confirm Studio's policy-check warning for an intended public upload.

                Studio keeps the upload editor open when checks are still
                running and replaces the normal publish confirmation with a
                ``Publish anyway`` action.  Waiting only for the short
                ``Video published`` toast leaves a valid upload stranded as a
                private draft.  Scope the action to the active upload dialog
                first so a dashboard control from another video is never
                clicked.
                """
                nonlocal publish_anyway_clicked
                if self.visibility != "public" or publish_anyway_clicked:
                    return False
                candidates = (
                    dialog.get_by_role("button", name=re.compile(r"^Publish anyway$", re.I)),
                    dialog.get_by_text("Publish anyway", exact=True),
                    page.get_by_role("button", name=re.compile(r"^Publish anyway$", re.I)),
                    page.get_by_text("Publish anyway", exact=True),
                )
                for locator in candidates:
                    candidate = self._visible_text(locator)
                    if candidate is None:
                        continue
                    upload_stage(
                        "publishing",
                        "YouTube checks are still running; confirming Publish anyway for the requested public upload.",
                    )
                    try:
                        candidate.click(timeout=30000)
                    except Exception:
                        candidate.click(force=True, timeout=30000)
                    publish_anyway_clicked = True
                    return True
                return False
            confirmation = page.get_by_text(
                re.compile(r"^(Video saved|Video uploaded|Video published|Changes saved|Published)$", re.I)
            )
            confirmation_deadline = time.monotonic() + 120
            confirmed = None
            while time.monotonic() < confirmation_deadline:
                publish_anyway_if_required()
                confirmed = self._visible_text(confirmation)
                if confirmed is not None:
                    break
                # The upload dialog can remain mounted while the publish
                # action is being processed.  A public selection is not
                # enough by itself; wait for a public saved state or the
                # exact published row before declaring success.
                if self.visibility == "public":
                    public_saved = self._visible_text(page.get_by_text(
                        re.compile(r"^Saved as public$|^Video published$|^Published$", re.I),
                        exact=False,
                    ))
                    if public_saved is not None:
                        confirmed = public_saved
                        break
                # Studio can navigate back to the dashboard before its short
                # confirmation toast is painted. Verify the exact saved row
                # instead of reporting a successful upload as a timeout.
                if "/videos/upload" not in (page.url or ""):
                    existing = find_saved_video()
                    if existing:
                        return existing
                time.sleep(0.5)
            if confirmed is None:
                existing = find_saved_video()
                if existing:
                    return existing
                if save_click_error is not None:
                    raise RuntimeError(
                        "Studio did not confirm the Save click. No second Save click was sent; "
                        "resume this same upload to reconcile the result before retrying."
                    ) from save_click_error
                raise TimeoutError("YouTube Studio did not confirm the upload save/publish action.")
            existing = find_saved_video()
            if existing:
                return existing
            video_id_match = re.search(r"/video/([\w-]+)/edit(?:$|[?#])", page.url or "")
            if video_id_match:
                return record_saved_video(
                    video_id_match.group(1),
                    "YouTube Studio confirmed the upload save and opened its exact video details page.",
                )
            upload_stage("saved", "YouTube Studio confirmed the upload save.")
            return page.url
        try:
            # Step 26 can be authored as a Gemini render step. In that case
            # execute_media_step() connects Gemini, then _finish_video()
            # reaches this YouTube upload path after the video and metadata
            # are ready. YouTube has its own workflow-scoped browser session,
            # so it must be connected here before asking that session's worker
            # to open the upload editor. Reconnecting an already attached
            # session is safe and reuses its existing Studio tab.
            if not getattr(self, "test_pages", None):
                self.connect("youtube")
            url = self._call(upload, timeout=1200, service="youtube")
        except Exception as exc:
            upload_failed(exc)
            raise
        # The publish confirmation may be detected from the channel row while
        # Studio's upload dialog is still mounted over that row. Show the
        # canonical edit page after a confirmed save so a non-repeating run
        # does not appear to remain on the old Details/Visibility screen. A
        # repeating run will immediately foreground Gemini when its next step
        # is submitted (see _send above).
        if isinstance(url, str) and re.search(r"/video/[\w-]+/edit(?:$|[?#])", url):
            def show_saved_video(w):
                page = self._page(w, "youtube")
                if page.url != url:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                return page.url
            try:
                self._call(show_saved_video, timeout=90, service="youtube")
            except Exception as exc:
                # The save itself is already confirmed. Keep the successful
                # manifest result even if Studio declines a cosmetic
                # navigation while HD processing is repainting.
                self.status(
                    "upload_view",
                    f"Upload saved; could not open the published video page automatically: {exc}",
                )
        self.manifest["upload_saved"] = True
        self.manifest.pop("upload_error", None)
        self.manifest.pop("thumbnail_verification_required", None)
        self.manifest["studio_page"] = url
        self.manifest["upload_visibility"] = self.visibility
        # Keep an explicit audit flag: the thumbnail has been accepted by
        # Studio even though the local source is removed immediately after a
        # confirmed save to reclaim disk space.
        self.manifest["thumbnail_uploaded"] = bool(self.manifest.get("thumbnail"))
        self._save()
        self._cleanup_uploaded_media()
        return (
            f"YouTube Studio {self.visibility} save submitted. "
            "Check Studio for processing status."
        )

    def _cleanup_uploaded_media(self):
        """Remove generated media only after Studio confirms the upload.

        Keep the manifest, metadata, title/description, and response logs so a
        run remains auditable and resumable.  Never delete outside this run's
        own folder, and record cleanup failures without turning a successful
        upload into a false failure.
        """
        if self.run_dir is None:
            return
        run_dir = self.run_dir.resolve()
        candidates = set()
        for key in ("video", "thumbnail"):
            value = self.manifest.get(key)
            if value:
                candidates.add(Path(value))
        # These names are produced only by the media downloader/thumbnail
        # preparer.  Do not use a broad recursive glob: user-supplied files in
        # the configured output folder must never be touched.
        for pattern in (
            "image-source*",
            "thumbnail-source*",
            # Retries can leave older normalized thumbnails beside the one
            # referenced by the manifest.  They are generated inside this run
            # folder, so remove them only after the confirmed Studio save.
            "thumbnail-*.jpg",
            "thumbnail-*.jpeg",
            "thumbnail-*.png",
            "thumbnail-*.webp",
            "video-*.mp4",
            "video-*.webm",
            "video-*.mov",
            "*.part",
        ):
            candidates.update(run_dir.glob(pattern))
        removed, errors = [], []
        for candidate in sorted(candidates, key=lambda path: str(path)):
            try:
                path = candidate.resolve()
                if path.parent != run_dir or not path.is_file():
                    continue
                path.unlink()
                removed.append(path.name)
            except OSError as exc:
                errors.append(f"{candidate.name}: {exc}")
        try:
            free_bytes = shutil.disk_usage(run_dir).free
        except OSError:
            free_bytes = None
        self.manifest["local_cleanup"] = {
            "completed_at": datetime.now().isoformat(timespec="seconds"),
            "removed": removed,
            "errors": errors,
        }
        if self.manifest.get("thumbnail_uploaded"):
            thumbnail_path = self.manifest.get("thumbnail")
            self.manifest["thumbnail_local_deleted"] = bool(
                thumbnail_path and not Path(thumbnail_path).exists()
            )
        if free_bytes is not None:
            self.manifest["local_cleanup"]["free_bytes_after"] = free_bytes
        self._save()
        if removed:
            self.status("cleanup", f"Removed {len(removed)} generated media file(s) after the confirmed upload.")
        if errors:
            self.status("cleanup", f"Upload succeeded; {len(errors)} generated file(s) could not be removed.")

    def _finish_video(self, state):
        """Collect the remaining upload information after Gemini creates the video."""
        if not self.manifest.get("video"):
            # Never let an upload step report success when the preceding
            # render did not leave a downloadable MP4 in the run manifest.
            # Older builds silently returned here, then execute_auto popped
            # the pending step and claimed that the video was uploaded even
            # though Studio had never received a file.
            raise RuntimeError(
                "Cannot upload: Step 25 did not produce a downloadable video file. "
                "The upload step remains pending; rerun Step 25 and verify the native Full HD MP4."
            )
        if not self.manifest.get("metadata"):
            metadata = None
            # A previous collection attempt may have already elicited the
            # metadata response before failing while parsing it.  Reuse that
            # persisted response first so Resume never asks Gemini the same
            # metadata question twice.
            for source in (state.get("response", ""), self.manifest.get("last_response", "")):
                try:
                    metadata = parse_metadata(source)
                    break
                except ValueError:
                    continue
            if metadata is None:
                metadata_prompt = (
                    'Do not create, render, attach, or modify any media. Using only the completed video and script '
                    'already in this conversation, return exactly one valid JSON object and nothing else with '
                    '"title", "description", and "tags" (an array of strings) for the YouTube upload.'
                )
                state["injection_started"] = True
                state["injection_prompt"] = metadata_prompt
                self._save()
                response = self._send(metadata_prompt)
                try:
                    metadata = parse_metadata(response)
                except ValueError:
                    # Gemini occasionally echoes the word "JSON" while its
                    # structured response card is still settling. Ask once
                    # more with an unmistakable literal shape; never invent
                    # title/description fields locally from unrelated prose.
                    metadata_prompt = (
                        'No media action is needed. Return only this JSON shape, filled with the finished video details: '
                        '{"title":"...","description":"...","tags":["..."]}. '
                        'Do not include markdown, commentary, or the word JSON outside the object.'
                    )
                    state["injection_prompt"] = metadata_prompt
                    self._save()
                    response = self._send(metadata_prompt)
                    metadata = parse_metadata(response)
                state.pop("injection_started", None)
                state.pop("injection_prompt", None)
                state.pop("injection_user_count_before", None)
            self.manifest["metadata"] = metadata
            _write_json(self.run_dir / "metadata.json", metadata)
            (self.run_dir / "title.txt").write_text(metadata["title"], encoding="utf-8")
            (self.run_dir / "description.txt").write_text(metadata["description"], encoding="utf-8")
            self._save()
        if not self.manifest.get("thumbnail"):
            # Never substitute a frame from the MP4 for the requested
            # thumbnail.  A video poster may look like a valid 16:9 image,
            # but it is not the Gemini title card and can belong to a
            # different scene.  First consume the explicitly labelled
            # thumbnail already present in the Gemini response (the normal
            # Step 26 case); only if that artifact is absent do we ask Gemini
            # for one.  If both paths fail, leave the upload pending instead
            # of publishing a mismatched image.
            try:
                self._download("thumbnail")
                self.manifest["thumbnail_source"] = "gemini-existing"
                self._save()
            except Exception:
                self.status(
                    "thumbnail",
                    "The named Gemini thumbnail was not available; requesting the exact title-card artifact."
                )
                if not state.get("thumbnail_ready"):
                    thumbnail_prompt = (
                        "Create exactly one definitive YouTube thumbnail for this finished episode. "
                        "Use the title and subject already established in this chat. Return only the "
                        "finished native 1280x720 (16:9) title-card image that will be uploaded: "
                        "the कालदृष्टि channel badge, the Hindi episode title, the subject's portrait, "
                        "and the short English subtitle. Do not return a video frame, storyboard plate, "
                        "contact sheet, collage, or any alternate thumbnail. Do not use a generic "
                        "split-screen poster. This exact image is the YouTube thumbnail."
                    )
                    state["injection_started"] = True
                    state["injection_prompt"] = thumbnail_prompt
                    self._save()
                    self._send(thumbnail_prompt, expected="image")
                    state["thumbnail_ready"] = True
                    state.pop("injection_started", None)
                    state.pop("injection_prompt", None)
                    state.pop("injection_user_count_before", None)
                    self._save()
                try:
                    self._download("thumbnail", allow_unlabelled_thumbnail=True)
                except Exception as generated_exc:
                    raise RuntimeError(
                        "The exact Gemini thumbnail artifact could not be downloaded; refusing to "
                        "upload a video poster or another mismatched image."
                    ) from generated_exc
            if not self.manifest.get("thumbnail"):
                raise RuntimeError(
                    "The exact Gemini thumbnail is missing; the upload remains pending until it is available."
                )
        self._upload()

    def execute_auto(self, prompt, final=False, service="gemini"):
        """Run an authored step and collect its outputs without action selectors."""
        if self.run_dir is None:
            raise RuntimeError("Start or resume the media workflow first.")
        self._ensure_active()
        if service == "youtube":
            if not final:
                return "Waiting for the final YouTube step."
            # Step 26 is routed through the Studio service, but it still owns
            # the remaining media lifecycle: metadata extraction, poster
            # thumbnail creation, Full-HD validation, and the idempotent
            # public save. Calling _upload() directly here used to skip
            # metadata/thumbnail preparation when Step 25 and Step 26 were
            # separate enabled steps, so the run stopped before uploading.
            if self.manifest.get("upload_saved"):
                result = self._upload()
                self.manifest.pop("auto_step", None)
                self._save()
                return result
            if not self.manifest.get("video"):
                if not self._adopt_latest_upload_package():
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
            state = self.manifest.get("auto_step") or {
                "prompt": prompt,
                "kind": "upload",
            }
            self._finish_video(state)
            self.manifest.pop("auto_step", None)
            self._save()
            return f"Video uploaded {self.visibility}."

        kind = infer_media_step(prompt)
        adopted_upload_package = False
        if kind == "upload" and not self.manifest.get("video"):
            adopted_upload_package = self._adopt_latest_upload_package()
            if not adopted_upload_package:
                raise RuntimeError(
                    "Step 26 could not find a completed video package. "
                    "Run the render step first and verify the native Full HD MP4."
                )
            # The package may still contain the render step's persisted
            # ``auto_step`` marker even though its video artifact is complete.
            # It must not block the independent upload step.
            self.manifest.pop("auto_step", None)
            self.manifest.pop("pending", None)
            self._save()
        state = self.manifest.get("auto_step")
        if state:
            if state.get("prompt") != prompt:
                raise RuntimeError("A previous media step is unresolved. Review the run before continuing.")
            if state.get("kind") != kind:
                # A classifier correction must not strand an already-pending
                # step created by an older runner version.  Migrate only when
                # the manifest's pending prompt is byte-for-byte the same
                # authored step; any other mismatch remains a hard stop.
                pending = self.manifest.get("pending") or {}
                if pending.get("prompt") != prompt:
                    raise RuntimeError("A previous media step is unresolved. Review the run before continuing.")
                state["kind"] = kind
                self._save()
        if not state:
            state = {"prompt": prompt, "kind": kind}
            self.manifest["auto_step"] = state
            self._save()
        if kind != "upload" and "response" not in state:
            expected = kind if kind in ("image", "video") else None
            state["injection_started"] = True
            state["injection_prompt"] = prompt
            self._save()
            state["response"] = self._send(prompt, expected=expected)
            state.pop("injection_started", None)
            state.pop("injection_prompt", None)
            state.pop("injection_user_count_before", None)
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
        # The final Gemini response can be plain text (for example, it may
        # report "0:00 / 12:06" and export specs) even though a video control
        # is rendered elsewhere in the response.  Never allow the workflow to
        # report success without a downloadable final video: discover that
        # artifact here, then force the normal metadata/thumbnail/upload path.
        if final and not self.manifest.get("video") and kind not in ("upload",):
            video_count = self._call(
                lambda w: self._artifact_count(self._page(w, "gemini"), "video")
            )
            if video_count:
                self._download("video")
            else:
                raise RuntimeError(
                    "The final Gemini step completed without a downloadable video; "
                    "the final step remains pending and will be retried."
                )
        if kind == "upload" or (final and self.manifest.get("video")):
            self._finish_video(state)
        self.manifest.pop("auto_step", None)
        self._save()
        return f"Gemini {kind} step completed." if kind != "upload" else f"Video uploaded {self.visibility}."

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
            result = self._upload()
            # Clear the pending auto-step marker only after an upload is
            # confirmed (including the idempotent already-saved case), so a
            # restart cannot keep treating Step 26 as unfinished.
            self.manifest.pop("auto_step", None)
            self._save()
            return result
        raise ValueError(f"Unknown media action {action}.")
