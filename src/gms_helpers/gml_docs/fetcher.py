"""
Fetcher for GML documentation from manual.gamemaker.io.

Handles HTTP requests and basic HTML parsing.
"""

from __future__ import annotations

import http.client
import re
import time
import urllib.request
import urllib.error
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from ..http_limits import BodylessRedirects, read_limited
from .cache import CachedDoc, DocCache, FunctionIndexEntry

BASE_URL = "https://manual.gamemaker.io/monthly/en/"
GML_REFERENCE_URL = BASE_URL + "GameMaker_Language/GML_Reference/GML_Reference.htm"

# Every page the manual serves is far smaller; a larger reply is refused instead of buffered.
MAX_PAGE_BYTES = 8 * 1024 * 1024

# Rate limiting: minimum seconds between requests
MIN_REQUEST_INTERVAL = 0.5
_last_request_time = 0.0

# A refreshed index smaller than this fraction of the cached one is not saved.
MIN_INDEX_RETENTION = 0.8


class SimpleHTMLTextExtractor(HTMLParser):
    """Extract text content from HTML."""

    def __init__(self):
        super().__init__()
        self.text_parts: List[str] = []
        self._in_script = False
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "script":
            self._in_script = True
        elif tag == "style":
            self._in_style = True
        elif tag == "br":
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False
        elif tag == "style":
            self._in_style = False
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._in_script and not self._in_style:
            self.text_parts.append(data)

    def get_text(self) -> str:
        return "".join(self.text_parts)


class GMLDocParser(HTMLParser):
    """Parse GML function documentation pages."""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.description_parts: List[str] = []
        self.syntax = ""
        self.parameters: List[Dict[str, str]] = []
        self.returns = ""
        self.examples: List[str] = []

        # Parsing state
        self._in_title = False
        self._in_body = False
        self._in_code = False
        self._in_pre = False
        self._in_table = False
        self._in_thead = False
        self._in_td = False
        self._in_th = False
        self._current_section = ""
        self._current_row: List[str] = []
        self._buffer: List[str] = []
        self._all_text: List[str] = []
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attrs_dict = dict(attrs)

        if tag == "title":
            self._in_title = True
        elif tag == "body":
            self._in_body = True
        elif tag == "pre":
            self._in_pre = True
            self._buffer = []
        elif tag == "code":
            self._in_code = True
            if not self._in_pre:
                self._buffer = []
        elif tag == "table":
            self._in_table = True
        elif tag == "thead":
            self._in_thead = True
        elif tag == "tr":
            self._current_row = []
        elif tag == "td":
            self._in_td = True
            self._buffer = []
        elif tag == "th":
            self._in_th = True
            self._buffer = []
        elif tag in ("h4", "h3", "h2"):
            self._buffer = []
        elif tag == "p" and self._in_body:
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "body":
            self._in_body = False
        elif tag == "pre":
            self._in_pre = False
            code_text = "".join(self._buffer).strip()
            if code_text:
                if self._current_section == "syntax":
                    self.syntax = code_text
                elif self._current_section == "example":
                    self.examples.append(code_text)
                elif not self.syntax and "(" in code_text and ");" in code_text:
                    # Likely a syntax block - function call with semicolon
                    self.syntax = code_text
        elif tag == "code":
            self._in_code = False
            if not self._in_pre:
                code_text = "".join(self._buffer).strip()
                if code_text:
                    # Check if this looks like syntax (function signature)
                    if self._current_section == "syntax" or (
                        not self.syntax and "(" in code_text and ")" in code_text and len(code_text) < 200
                    ):
                        self.syntax = code_text
        elif tag == "table":
            self._in_table = False
        elif tag == "thead":
            self._in_thead = False
        elif tag == "tr" and self._current_row and not self._in_thead:
            # Process table row - parameters table has 3 columns
            if len(self._current_row) >= 3 and self._current_section == "arguments":
                name = self._current_row[0].strip()
                # Skip header rows
                if name.lower() not in ("argument", "name", "parameter"):
                    self.parameters.append(
                        {
                            "name": name,
                            "type": self._current_row[1].strip(),
                            "description": self._current_row[2].strip(),
                        }
                    )
        elif tag == "td":
            self._in_td = False
            self._current_row.append("".join(self._buffer).strip())
        elif tag == "th":
            self._in_th = False
            # Check header text to determine section
            header_text = "".join(self._buffer).strip().lower()
            if "argument" in header_text or "parameter" in header_text:
                self._current_section = "arguments"
        elif tag in ("h4", "h3", "h2"):
            header = "".join(self._buffer).strip().lower()
            if "syntax" in header:
                self._current_section = "syntax"
            elif "argument" in header or "parameter" in header:
                self._current_section = "arguments"
            elif "return" in header:
                self._current_section = "returns"
            elif "example" in header:
                self._current_section = "example"
            elif "description" in header:
                self._current_section = ""  # Description is the default
            else:
                # Don't reset section for unknown headers
                pass
        elif tag == "p" and self._in_body and not self._in_table:
            text = "".join(self._buffer).strip()
            if text:
                if self._current_section == "returns":
                    if not self.returns:
                        self.returns = text
                elif self._current_section in ("", "description"):
                    self.description_parts.append(text)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif self._in_pre or self._in_code or self._in_td or self._in_th:
            self._buffer.append(data)
        elif self._in_body:
            self._buffer.append(data)
            self._all_text.append(data)

    def get_description(self) -> str:
        return "\n\n".join(self.description_parts)

    def post_process(self, function_name: str) -> None:
        """Post-process to extract missing data from raw text."""
        full_text = "".join(self._all_text)

        # Try to extract syntax if not found
        if not self.syntax:
            # Look for function_name followed by parentheses
            pattern = rf"{re.escape(function_name)}\s*\([^)]*\)\s*;?"
            match = re.search(pattern, full_text, re.IGNORECASE)
            if match:
                self.syntax = match.group(0).strip()

        # Try to extract returns if not found
        if not self.returns or self.returns == "N/A":
            returns_pattern = r"Returns?:?\s*([^\n]+)"
            match = re.search(returns_pattern, full_text, re.IGNORECASE)
            if match:
                ret = match.group(1).strip()
                if ret and ret.lower() not in ("", "n/a"):
                    self.returns = ret


class IndexParser(HTMLParser):
    """Parse the GML Reference index page to extract function links."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.functions: Dict[str, FunctionIndexEntry] = {}
        self._current_category = ""
        self._current_subcategory = ""
        self._in_link = False
        self._current_href = ""
        self._link_text = ""

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attrs_dict = dict(attrs)

        if tag == "a" and "href" in attrs_dict:
            href = attrs_dict["href"]
            if href and ".htm" in href and not href.startswith("http"):
                self._in_link = True
                self._current_href = href
                self._link_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            self._in_link = False
            name = self._link_text.strip()

            # Filter to likely function names (contain letters, may have underscores)
            if name and re.match(r"^[a-z_][a-z0-9_]*$", name, re.IGNORECASE):
                url = urljoin(self.base_url, self._current_href)
                if not _is_manual_url(url):
                    # A protocol-relative or otherwise foreign link is never followed.
                    return

                # Category from the resolved URL's folders, so "../" never becomes a name
                parts = urlparse(url).path.split("/")
                category = parts[-2] if len(parts) >= 2 else "General"
                subcategory = parts[-3] if len(parts) >= 3 else ""

                self.functions[name.lower()] = FunctionIndexEntry(
                    name=name,
                    category=category.replace("_", " "),
                    subcategory=subcategory.replace("_", " "),
                    url=url,
                )

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._link_text += data


def _rate_limit() -> None:
    """Enforce rate limiting between requests."""
    global _last_request_time
    now = time.time()
    elapsed = now - _last_request_time
    if elapsed < MIN_REQUEST_INTERVAL:
        time.sleep(MIN_REQUEST_INTERVAL - elapsed)
    _last_request_time = time.time()


def _is_manual_url(url: str) -> bool:
    """True for an https URL on the manual's own host, the only place pages are fetched from."""
    parsed, base = urlparse(url), urlparse(BASE_URL)
    return parsed.scheme == base.scheme and parsed.netloc.lower() == base.netloc


class _ManualOnlyRedirects(BodylessRedirects):
    """Follow a redirect only to another https page of the manual."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not _is_manual_url(newurl):
            raise urllib.error.URLError(f"refused redirect off the manual to {urlparse(newurl).netloc or newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_ManualOnlyRedirects)


def _fetch_url(url: str, timeout: float = 30.0) -> str:
    """Fetch a manual page with rate limiting, a size limit and error handling."""
    if not _is_manual_url(url):
        raise RuntimeError(f"Refusing to fetch {url}: documentation is only read from {BASE_URL}")
    _rate_limit()

    headers = {"User-Agent": "gms-mcp/1.0 (GameMaker Documentation Tool)"}
    request = urllib.request.Request(url, headers=headers)

    try:
        with _opener.open(request, timeout=timeout) as response:
            try:
                body = read_limited(response, MAX_PAGE_BYTES)
            except ValueError:
                raise RuntimeError(f"Refusing {url}: the page is larger than {MAX_PAGE_BYTES} bytes") from None
            return body.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP error {e.code} fetching {url}: {e.reason}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error fetching {url}: {e.reason}")
    except TimeoutError:
        raise RuntimeError(f"Timeout fetching {url}")
    except (http.client.HTTPException, ConnectionError, OSError) as e:
        # IncompleteRead, RemoteDisconnected, resets mid-body, ...
        raise RuntimeError(f"Network error reading {url}: {e}")


def _looks_like_missing_page(parser: GMLDocParser) -> bool:
    title = parser.title.strip().casefold()
    if "not found" in title or "404" in title:
        return True
    return not (parser.syntax or parser.parameters or parser.get_description().strip())


# (category, subcategory, page path under GML_Reference/) for the pages that list functions.
# Each function is linked from its own section's page, not from the overviews above it, so
# every such page is named here; with only the top-level pages, about half of the reference
# (layers, fonts, game control, ...) could not be looked up.
CATEGORY_PAGES: List[Tuple[str, str, str]] = [
    ("Drawing", "Sprites And Tiles", "Drawing/Sprites_And_Tiles/Sprites_And_Tiles.htm"),
    ("Drawing", "Basic Forms", "Drawing/Basic_Forms/Basic_Forms.htm"),
    ("Drawing", "Text", "Drawing/Text/Text.htm"),
    ("Drawing", "Colour", "Drawing/Colour_And_Alpha/Colour_And_Alpha.htm"),
    ("Drawing", "GPU", "Drawing/GPU_Control/GPU_Control.htm"),
    ("Drawing", "Primitives", "Drawing/Primitives/Primitives_And_Vertex_Formats.htm"),
    ("Drawing", "Surfaces", "Drawing/Surfaces/Surfaces.htm"),
    ("Drawing", "Particles", "Drawing/Particles/Particles.htm"),
    ("Strings", "", "Strings/Strings.htm"),
    ("Maths", "Number Functions", "Maths_And_Numbers/Number_Functions/Number_Functions.htm"),
    ("Maths", "Angles", "Maths_And_Numbers/Angles_And_Distance/Angles_And_Distance.htm"),
    ("Maths", "Matrix", "Maths_And_Numbers/Matrix_Functions/Matrix_Functions.htm"),
    ("Maths", "Date Time", "Maths_And_Numbers/Date_And_Time/Date_And_Time.htm"),
    ("Asset Management", "Sprites", "Asset_Management/Sprites/Sprites.htm"),
    ("Asset Management", "Audio", "Asset_Management/Audio/Audio.htm"),
    ("Asset Management", "Rooms", "Asset_Management/Rooms/Rooms.htm"),
    ("Asset Management", "Objects", "Asset_Management/Objects/Objects.htm"),
    ("Asset Management", "Instances", "Asset_Management/Instances/Instances.htm"),
    ("Movement", "Collisions", "Movement_And_Collisions/Collisions/Collisions.htm"),
    ("Movement", "Motion Planning", "Movement_And_Collisions/Motion_Planning/Motion_Planning.htm"),
    ("Data Structures", "DS Lists", "Data_Structures/DS_Lists/DS_Lists.htm"),
    ("Data Structures", "DS Maps", "Data_Structures/DS_Maps/DS_Maps.htm"),
    ("Data Structures", "DS Grids", "Data_Structures/DS_Grids/DS_Grids.htm"),
    ("Data Structures", "DS Stacks", "Data_Structures/DS_Stacks/DS_Stacks.htm"),
    ("Data Structures", "DS Queues", "Data_Structures/DS_Queues/DS_Queues.htm"),
    ("Data Structures", "DS Priority", "Data_Structures/DS_Priority_Queues/DS_Priority_Queues.htm"),
    ("Arrays", "", "Variable_Functions/Array_Functions.htm"),
    ("Variable", "", "Variable_Functions/Variable_Functions.htm"),
    ("Game", "Input", "Game_Input/Game_Input.htm"),
    ("Game", "Keyboard", "Game_Input/Keyboard_Input/Keyboard_Input.htm"),
    ("Game", "Mouse", "Game_Input/Mouse_Input/Mouse_Input.htm"),
    ("Game", "Gamepad", "Game_Input/GamePad_Input/Gamepad_Input.htm"),
    ("Cameras", "", "Cameras_And_Display/Cameras_And_Viewports/Cameras_And_View_Ports.htm"),
    ("Buffers", "", "Buffers/Buffers.htm"),
    ("File", "Handling", "File_Handling/File_Handling.htm"),
    ("File", "INI", "File_Handling/Ini_Files/Ini_Files.htm"),
    ("File", "Text", "File_Handling/Text_Files/Text_Files.htm"),
    ("File", "Binary", "File_Handling/Binary_Files/Binary_Files.htm"),
    ("File", "JSON", "File_Handling/Encoding_And_Hashing/Encoding_And_Hashing.htm"),
    ("OS", "", "OS_And_Compiler/OS_And_Compiler.htm"),
    ("Debugging", "", "Debugging/Debugging.htm"),
    ("Networking", "", "Networking/Networking.htm"),
    ("Physics", "", "Physics/Physics.htm"),
    ("Time Sources", "", "Time_Sources/Time_Sources.htm"),
    ("Asynchronous", "", "Asynchronous_Functions/Asynchronous_Functions.htm"),
    ("Drawing", "", "Drawing/Drawing.htm"),
    ("Drawing", "Lighting", "Drawing/Lighting/Lighting.htm"),
    ("Drawing", "Mipmapping", "Drawing/Mipmapping/Mipmapping.htm"),
    ("Drawing", "Particle Emitters", "Drawing/Particles/Particle_Emitters/Particle_Emitters.htm"),
    ("Drawing", "Particle Systems", "Drawing/Particles/Particle_Systems/Particle_Systems.htm"),
    ("Drawing", "Particle Types", "Drawing/Particles/Particle_Types/Particle_Types.htm"),
    ("Drawing", "Textures", "Drawing/Textures/Textures.htm"),
    ("Drawing", "Videos", "Drawing/Videos/Videos.htm"),
    ("Drawing", "YUV Videos", "Drawing/Videos/YUV_Videos.htm"),
    ("Asset Management", "Animation Curves", "Asset_Management/Animation_Curves/Animation_Curves.htm"),
    ("Asset Management", "Animation", "Asset_Management/Sprites/Skeletal_Animation/Animation/Animation.htm"),
    ("Asset Management", "Assets And Tags", "Asset_Management/Assets_And_Tags/Assets_And_Tags.htm"),
    ("Asset Management", "Attachments", "Asset_Management/Sprites/Skeletal_Animation/Attachments/Attachments.htm"),
    ("Asset Management", "Audio Buffers", "Asset_Management/Audio/Audio_Buffers/Audio_Buffers.htm"),
    ("Asset Management", "Audio Effects", "Asset_Management/Audio/Audio_Effects/Audio_Effects.htm"),
    ("Asset Management", "Audio Emitters", "Asset_Management/Audio/Audio_Emitters/Audio_Emitters.htm"),
    ("Asset Management", "Audio Groups", "Asset_Management/Audio/Audio_Groups/Audio_Groups.htm"),
    ("Asset Management", "Audio Listeners", "Asset_Management/Audio/Audio_Listeners/Audio_Listeners.htm"),
    (
        "Asset Management",
        "Audio Synchronisation",
        "Asset_Management/Audio/Audio_Synchronisation/Audio_Synchronisation.htm",
    ),
    ("Asset Management", "Background Layers", "Asset_Management/Rooms/Background_Layers/Background_Layers.htm"),
    ("Asset Management", "Bones", "Asset_Management/Sprites/Skeletal_Animation/Bones/Bones.htm"),
    (
        "Asset Management",
        "Deactivating Instances",
        "Asset_Management/Instances/Deactivating_Instances/Deactivating_Instances.htm",
    ),
    (
        "Asset Management",
        "Drawing And Miscellaneous",
        "Asset_Management/Sprites/Skeletal_Animation/Drawing_And_Miscellaneous/Drawing_And_Miscellaneous.htm",
    ),
    ("Asset Management", "Extensions", "Asset_Management/Extensions/Extensions.htm"),
    (
        "Asset Management",
        "Filter Effect Layers",
        "Asset_Management/Rooms/Filter_Effect_Layers/Filter_Effect_Functions.htm",
    ),
    ("Asset Management", "Fonts", "Asset_Management/Fonts/Fonts.htm"),
    (
        "Asset Management",
        "General Layer Functions",
        "Asset_Management/Rooms/General_Layer_Functions/General_Layer_Functions.htm",
    ),
    ("Asset Management", "Instance Variables", "Asset_Management/Instances/Instance_Variables/Instance_Variables.htm"),
    ("Asset Management", "Object Events", "Asset_Management/Objects/Object_Events/Generating_Object_Events.htm"),
    (
        "Asset Management",
        "Particle System Layers",
        "Asset_Management/Rooms/Particle_System_Layers/Particle_System_Elements.htm",
    ),
    ("Asset Management", "Path Manipulation", "Asset_Management/Paths/Path_Manipulation/Path_Manipulation.htm"),
    ("Asset Management", "Path Variables", "Asset_Management/Paths/Path_Variables/Path_Variables.htm"),
    ("Asset Management", "Paths", "Asset_Management/Paths/Paths.htm"),
    ("Asset Management", "Scripts", "Asset_Management/Scripts/Scripts.htm"),
    ("Asset Management", "Sequence Events", "Asset_Management/Sequences/Sequence_Events_Moments_Broadcast.htm"),
    ("Asset Management", "Sequence Layers", "Asset_Management/Rooms/Sequence_Layers/Sequence_Layers.htm"),
    ("Asset Management", "Sequences", "Asset_Management/Sequences/Sequences.htm"),
    ("Asset Management", "Shaders", "Asset_Management/Shaders/Shaders.htm"),
    ("Asset Management", "Skins", "Asset_Management/Sprites/Skeletal_Animation/Skins/Skins.htm"),
    ("Asset Management", "Slots", "Asset_Management/Sprites/Skeletal_Animation/Slots/Slots.htm"),
    ("Asset Management", "Sprite Information", "Asset_Management/Sprites/Sprite_Information/Sprite_Information.htm"),
    (
        "Asset Management",
        "Sprite Instance Variables",
        "Asset_Management/Sprites/Sprite_Instance_Variables/Sprite_Instance_Variables.htm",
    ),
    ("Asset Management", "Sprite Layers", "Asset_Management/Rooms/Sprite_Layers/Sprite_Layers.htm"),
    ("Asset Management", "Sprite Manipulation", "Asset_Management/Sprites/Sprite_Manipulation/Sprite_Manipulation.htm"),
    ("Asset Management", "Text Functions", "Asset_Management/Rooms/Text_Functions/Text_Elements.htm"),
    ("Asset Management", "Tile Map Layers", "Asset_Management/Rooms/Tile_Map_Layers/Tile_Map_Layers.htm"),
    ("Asset Management", "Tile Sets", "Asset_Management/Tilsets/Tile_Sets.htm"),
    ("Asset Management", "Timelines", "Asset_Management/Timelines/Timelines.htm"),
    ("Movement", "Movement", "Movement_And_Collisions/Movement/Movement.htm"),
    ("Data Structures", "", "Data_Structures/Data_Structures.htm"),
    ("Game", "Device Input", "Game_Input/Device_Input/Device_Input.htm"),
    ("Game", "General", "General_Game_Control/General_Game_Control.htm"),
    ("Game", "Gesture Input", "Game_Input/Gesture_Input/Gesture_Input.htm"),
    ("Game", "Virtual Keys And Keyboards", "Game_Input/Virtual_Keys_And_Keyboards/Virtual_Keys_And_Keyboards.htm"),
    ("Cameras", "", "Cameras_And_Display/Cameras_And_Display.htm"),
    ("Cameras", "The Game Window", "Cameras_And_Display/The_Game_Window/The_Game_Window.htm"),
    ("File", "File Directories", "File_Handling/File_Directories/File_Directories.htm"),
    ("File", "File System", "File_Handling/File_System/File_System.htm"),
    ("Debugging", "Debug Overlay", "Debugging/The_Debug_Overlay.htm"),
    ("Physics", "Fixtures", "Physics/Fixtures/Fixtures.htm"),
    ("Physics", "Forces", "Physics/Forces/Forces.htm"),
    ("Physics", "Joints", "Physics/Joints/Joints.htm"),
    ("Physics", "Physics Variables", "Physics/Physics_Variables/Physics_Variables.htm"),
    ("Physics", "Soft Body Particles", "Physics/Soft_Body_Particles/Soft_Body_Particles.htm"),
    ("Physics", "The Physics World", "Physics/The_Physics_World/The_Physics_World.htm"),
    ("Asynchronous", "Cloud Saving", "Asynchronous_Functions/Cloud_Saving/Cloud_Saving.htm"),
    ("Asynchronous", "Dialog", "Asynchronous_Functions/Dialog/Dialog.htm"),
    ("Asynchronous", "HTTP", "Asynchronous_Functions/HTTP/HTTP.htm"),
    ("Garbage Collection", "", "Garbage_Collection/Garbage_Collection.htm"),
    ("Flex Panels", "", "Flex_Panels/Flex_Panels.htm"),
    ("Flex Panels", "Styling", "Flex_Panels/Flex_Panels_Styling.htm"),
    ("In App Purchases", "", "In_App_Purchases/In_App_Purchases.htm"),
    ("Web And HTML5", "", "Web_And_HTML5/Web_And_HTML5.htm"),
    ("Live Wallpapers", "", "Live_Wallpapers/Live_Wallpapers.htm"),
    ("Xbox Live", "Match Making", "UWP_And_XBox_Live/Match_Making/Match_Making.htm"),
    ("Xbox Live", "Saving Data", "UWP_And_XBox_Live/Saving_Data/Saving_Data.htm"),
    ("Xbox Live", "Stats And Leaderboards", "UWP_And_XBox_Live/Stats_And_Leaderboards/Stats_And_Leaderboards.htm"),
    ("Xbox Live", "Users And Accounts", "UWP_And_XBox_Live/Users_And_Accounts/Users_And_Accounts.htm"),
    ("GXC", "", "GXC/GXC_Functions.htm"),
]


IndexProgress = Callable[[int, int], None]


def _fetch_category_pages(
    pages: List[Tuple[str, str, str]],
    progress: Optional[IndexProgress] = None,
) -> Tuple[Dict[str, FunctionIndexEntry], List[str]]:
    """Fetch category pages; return the functions they list and the paths that failed."""
    functions: Dict[str, FunctionIndexEntry] = {}
    failed: List[str] = []
    if progress:
        progress(0, len(pages))
    for done, (category, subcategory, page_path) in enumerate(pages, 1):
        url = BASE_URL + "GameMaker_Language/GML_Reference/" + page_path
        try:
            html = _fetch_url(url)
        except RuntimeError:
            failed.append(page_path)
        else:
            parser = IndexParser(url)
            parser.feed(html)
            for name, entry in parser.functions.items():
                entry.category = category
                entry.subcategory = subcategory
                functions[name] = entry
        if progress:
            progress(done, len(pages))
    return functions, failed


def fetch_function_index(
    cache: Optional[DocCache] = None,
    force_refresh: bool = False,
    progress: Optional[IndexProgress] = None,
) -> Dict[str, FunctionIndexEntry]:
    """
    Fetch the function index from the GML Reference.

    The index is cached even when some category pages fail; the failed pages are
    recorded in the cache and retried once ``FAILED_PAGE_RETRY_SECONDS`` have passed.

    Args:
        cache: Optional cache instance to use.
        force_refresh: If True, bypass cache and fetch fresh data.
        progress: Optional ``progress(done, total)`` callback, called only while pages are fetched.

    Returns:
        Dictionary mapping lowercase function names to FunctionIndexEntry.
    """
    if cache is None:
        cache = DocCache()

    if not force_refresh:
        cached = cache.get_index()
        if cached is not None:
            failed_pages = cache.get_failed_pages(due_only=True)
            retry = [page for page in CATEGORY_PAGES if page[2] in failed_pages]
            if not retry:
                return cached
            fetched, still_failed = _fetch_category_pages(retry, progress)
            merged = {**cached, **fetched}
            cache.save_index(merged, failed_pages=still_failed, cached_at=cache.get_index_cached_at())
            return merged

    previous = cache.get_index(allow_stale=True) or {}
    fetched, failed = _fetch_category_pages(CATEGORY_PAGES, progress)
    if not fetched:
        # Offline: keep whatever index we already have.
        return previous

    if failed:
        # Keep earlier entries for the pages that failed; they are retried later.
        merged = {**previous, **fetched}
        cache.save_index(merged, failed_pages=failed)
        return merged

    if previous and len(fetched) < MIN_INDEX_RETENTION * len(previous):
        # A complete fetch that lost a large part of the index must not replace a good one.
        return {**previous, **fetched}

    cache.save_index(fetched)
    return fetched


def fetch_function_doc(
    name: str,
    cache: Optional[DocCache] = None,
    force_refresh: bool = False,
    progress: Optional[IndexProgress] = None,
) -> Optional[CachedDoc]:
    """
    Fetch documentation for a specific function.

    Args:
        name: The function name to look up.
        cache: Optional cache instance to use.
        force_refresh: If True, bypass cache and fetch fresh data.
        progress: Optional index-fetch progress callback (see ``fetch_function_index``).

    Returns:
        CachedDoc with the function documentation, or None if not found.
    """
    if cache is None:
        cache = DocCache()

    name_lower = name.lower()

    # Check function cache first
    if not force_refresh:
        cached = cache.get_function(name_lower)
        if cached is not None:
            return cached

    # Get the index to find the URL. A refresh also refreshes an index that
    # does not know the function (e.g. one saved after a failed fetch).
    index = fetch_function_index(cache, force_refresh=False, progress=progress)
    if force_refresh and name_lower not in index:
        index = fetch_function_index(cache, force_refresh=True, progress=progress)

    if name_lower not in index:
        return cache.get_function(name_lower, allow_stale=True)

    entry = index[name_lower]

    # Fetch the function page; offline, fall back to a stale cached copy.
    try:
        html = _fetch_url(entry.url)
    except RuntimeError:
        return cache.get_function(name_lower, allow_stale=True)

    # Parse the documentation
    parser = GMLDocParser()
    parser.feed(html)
    parser.post_process(entry.name)

    if _looks_like_missing_page(parser):
        # Soft 404 (200 response with a "page not found" body): never cache it.
        return cache.get_function(name_lower, allow_stale=True)

    # Create cached doc
    doc = CachedDoc(
        name=entry.name,
        category=entry.category,
        subcategory=entry.subcategory,
        url=entry.url,
        description=parser.get_description(),
        syntax=parser.syntax,
        parameters=parser.parameters,
        returns=parser.returns or "N/A",
        examples=parser.examples,
        cached_at=time.time(),
    )

    # Save to cache
    cache.save_function(doc)

    return doc
