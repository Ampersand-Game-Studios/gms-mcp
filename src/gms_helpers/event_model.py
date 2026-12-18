"""Canonical GameMaker event parsing and serialization helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .exceptions import AssetNotFoundError, GMSError, ValidationError
from .path_safety import project_child_path, validate_resource_name
from .utils import find_yyp, load_json_loose


EVENT_TYPE_IDS = {
    "create": 0,
    "destroy": 1,
    "alarm": 2,
    "step": 3,
    "collision": 4,
    "keyboard": 5,
    "mouse": 6,
    "other": 7,
    "draw": 8,
    "keypress": 9,
    "keyrelease": 10,
    "trigger": 11,
    "cleanup": 12,
    "gesture": 13,
    "precreate": -1,
}

EVENT_TYPE_NAMES = {
    0: "Create",
    1: "Destroy",
    2: "Alarm",
    3: "Step",
    4: "Collision",
    5: "Keyboard",
    6: "Mouse",
    7: "Other",
    8: "Draw",
    9: "KeyPress",
    10: "KeyRelease",
    11: "Trigger",
    12: "CleanUp",
    13: "Gesture",
    -1: "PreCreate",
}

_GESTURE_NAMES = (
    "Tap",
    "Double Tap",
    "Drag Start",
    "Dragging",
    "Drag End",
    "Flick",
    "Pinch Start",
    "Pinch In",
    "Pinch Out",
    "Pinch End",
    "Rotate Start",
    "Rotating",
    "Rotate End",
)

_MOUSE_BUTTONS = ("left", "right", "middle")

# Names the IDE shows for numbered sub-events, so callers need not memorise numbers.
EVENT_ALIASES = {
    "begin_step": "step:1",
    "step_begin": "step:1",
    "end_step": "step:2",
    "step_end": "step:2",
    "draw_gui": "draw:64",
    "window_resize": "draw:65",
    "draw_begin": "draw:72",
    "draw_end": "draw:73",
    "draw_gui_begin": "draw:74",
    "draw_gui_end": "draw:75",
    "pre_draw": "draw:76",
    "post_draw": "draw:77",
    "outside_room": "other:0",
    "intersect_boundary": "other:1",
    "game_start": "other:2",
    "game_end": "other:3",
    "room_start": "other:4",
    "room_end": "other:5",
    "animation_end": "other:7",
    "path_ended": "other:8",
    "animation_update": "other:58",
    "animation_event": "other:59",
    "async_image_loaded": "other:60",
    "async_http": "other:62",
    "async_dialog": "other:63",
    "async_iap": "other:66",
    "async_cloud": "other:67",
    "async_networking": "other:68",
    "async_steam": "other:69",
    "async_social": "other:70",
    "async_push_notification": "other:71",
    "async_save_load": "other:72",
    "async_audio_recording": "other:73",
    "async_audio_playback": "other:74",
    "async_system": "other:75",
    "broadcast_message": "other:76",
    "async_audio_playback_ended": "other:80",
    "close_button": "other:30",
    **{f"user_event_{index}": f"other:{10 + index}" for index in range(16)},
    **{f"outside_view_{index}": f"other:{40 + index}" for index in range(8)},
    **{f"intersect_view_{index}": f"other:{50 + index}" for index in range(8)},
    **{f"{button}_down": f"mouse:{index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    "no_button": "mouse:3",
    **{f"{button}_pressed": f"mouse:{4 + index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    **{f"{button}_released": f"mouse:{7 + index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    "mouse_enter": "mouse:10",
    "mouse_leave": "mouse:11",
    **{f"global_{button}_down": f"mouse:{50 + index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    **{f"global_{button}_pressed": f"mouse:{53 + index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    **{f"global_{button}_released": f"mouse:{56 + index}" for index, button in enumerate(_MOUSE_BUTTONS)},
    "mouse_wheel_up": "mouse:60",
    "mouse_wheel_down": "mouse:61",
    **{name.lower().replace(" ", "_"): f"gesture:{index}" for index, name in enumerate(_GESTURE_NAMES)},
    **{
        f"global_{name.lower().replace(' ', '_')}": f"gesture:{64 + index}" for index, name in enumerate(_GESTURE_NAMES)
    },
}

# Other names agents and GML use for the same events (GML's ev_* constants without "ev_").
_EVENT_SYNONYMS = {
    "step_normal": "step:0",
    "normal_step": "step:0",
    "gui": "draw:64",
    "gui_begin": "draw:74",
    "gui_end": "draw:75",
    "begin_draw": "draw:72",
    "end_draw": "draw:73",
    "draw_pre": "draw:76",
    "draw_post": "draw:77",
    "resize": "draw:65",
    "outside": "other:0",
    "boundary": "other:1",
    "path_end": "other:8",
    "end_of_path": "other:8",
    "async_web": "other:62",
    "async_web_image_load": "other:60",
    "async_save": "other:72",
    "audio_playback_ended": "other:80",
    "wheel_up": "mouse:60",
    "wheel_down": "mouse:61",
    **{f"user{index}": f"other:{10 + index}" for index in range(16)},
    **{
        f"{scope}{button}_{held}": f"mouse:{base + index}"
        for scope, base in (("", 0), ("global_", 50))
        for index, button in enumerate(_MOUSE_BUTTONS)
        for held in ("button", "held")
    },
    **{
        f"{scope}{button}_{verb}": f"mouse:{base + index}"
        for scope, base, verb in (
            ("", 4, "press"),
            ("", 7, "release"),
            ("global_", 53, "press"),
            ("global_", 56, "release"),
        )
        for index, button in enumerate(_MOUSE_BUTTONS)
    },
}

# Spellings of the event types themselves.
_EVENT_TYPE_SYNONYMS = {
    "clean_up": "cleanup",
    "key": "keyboard",
    "key_down": "keyboard",
    "keydown": "keyboard",
    "key_held": "keyboard",
    "key_press": "keypress",
    "key_pressed": "keypress",
    "keypressed": "keypress",
    "key_release": "keyrelease",
    "key_released": "keyrelease",
    "keyreleased": "keyrelease",
    "key_up": "keyrelease",
    "keyup": "keyrelease",
}

# Numbered families inside the Other event: name -> (first number, last index).
_NUMBERED_OTHER_EVENTS = {
    "user_event": (10, 15),
    "userevent": (10, 15),
    "user": (10, 15),
    "outside_view": (40, 7),
    "intersect_view": (50, 7),
    "boundary_view": (50, 7),
}

# GameMaker key codes (GML vk_* constants) for keyboard events.
_KEY_CODES = {
    "nokey": 0,
    "anykey": 1,
    "backspace": 8,
    "tab": 9,
    "enter": 13,
    "return": 13,
    "shift": 16,
    "control": 17,
    "ctrl": 17,
    "alt": 18,
    "pause": 19,
    "escape": 27,
    "esc": 27,
    "space": 32,
    "pageup": 33,
    "page_up": 33,
    "pagedown": 34,
    "page_down": 34,
    "end": 35,
    "home": 36,
    "left": 37,
    "up": 38,
    "right": 39,
    "down": 40,
    "printscreen": 44,
    "insert": 45,
    "delete": 46,
    "multiply": 106,
    "add": 107,
    "subtract": 109,
    "decimal": 110,
    "divide": 111,
    "lshift": 160,
    "rshift": 161,
    "lcontrol": 162,
    "rcontrol": 163,
    "lalt": 164,
    "ralt": 165,
    **{f"f{index}": 111 + index for index in range(1, 13)},
    **{f"numpad{index}": 96 + index for index in range(10)},
}

_ALL_EVENT_NAMES = {**_EVENT_SYNONYMS, **EVENT_ALIASES}
# The same names written without separators ("DrawGUI", "BeginStep", "UserEvent0").
_COMPACT_EVENT_NAMES = {name.replace("_", ""): canonical for name, canonical in _ALL_EVENT_NAMES.items()}

_EVENT_LABEL_TO_ID = {label.lower(): event_type for event_type, label in EVENT_TYPE_NAMES.items()}
# The first alias listed for a sub-event is the name the IDE shows for it.
_SUB_EVENT_DISPLAY_NAMES: dict[str, str] = {}
for _alias, _canonical in EVENT_ALIASES.items():
    _SUB_EVENT_DISPLAY_NAMES.setdefault(_canonical, _alias.replace("_", " ").title().replace("Gui", "GUI"))
_EVENT_ID_TO_SPEC = {event_type: type_name for type_name, event_type in EVENT_TYPE_IDS.items()}


# Subtypes GameMaker defines for event types whose numbers are not open ranges.
_DRAW_SUBTYPES = frozenset({0, 64, 65, 72, 73, 74, 75, 76, 77})
_OTHER_SUBTYPES = frozenset(
    {
        *range(0, 26),  # room/game/path/animation events and user events 0-15
        30,  # close button
        *range(40, 48),  # outside view 0-7
        *range(50, 58),  # intersect view boundary 0-7
        *range(58, 77),  # animation update/event, async events, broadcast message
        80,  # async audio playback ended
    }
)
_KEY_EVENT_TYPES = frozenset({5, 9, 10})


def _named_events_text() -> str:
    names = {}
    for name, canonical in EVENT_ALIASES.items():
        screen_wide_gesture = canonical.startswith("gesture:") and int(canonical.split(":")[1]) >= 64
        if not name[-1].isdigit() and not screen_wide_gesture:
            names.setdefault(canonical, name)
    numbered = ["user_event_<0-15>", "outside_view_<0-7>", "intersect_view_<0-7>"]
    return ", ".join([*names.values(), *numbered]) + " (global_<gesture> for a screen-wide gesture)"


EVENT_SPEC_HELP = (
    "Give <type>[:<number>], the event's file name (Create_0, Step_1, Draw_64, Alarm_0, Other_10, "
    "Collision_o_wall) or a named event. Types: create, destroy, cleanup, step (step:1 begin, step:2 end), "
    "alarm:<0-11>, draw, collision:<object_name>, keyboard/keypress/keyrelease:<key> (a key name such as "
    "vk_left, space, enter, A, f1, or a key code), mouse, other, gesture, trigger. Named events: "
    f"{_named_events_text()}."
)


def _sub_event_names(event_type: int) -> str:
    type_name = _EVENT_ID_TO_SPEC[event_type]
    named = {
        canonical: alias
        for alias, canonical in reversed(EVENT_ALIASES.items())
        if canonical.startswith(f"{type_name}:")
    }
    return ", ".join(
        f"{canonical} ({alias})" for canonical, alias in sorted(named.items(), key=lambda i: int(i[0].split(":")[1]))
    )


def validate_event_numbers(event_type: int, event_num: int) -> None:
    """Validate stable event ranges shared by supported GameMaker releases."""
    if type(event_type) is not int or event_type not in EVENT_TYPE_NAMES or type(event_num) is not int:
        raise ValidationError("Event type and subtype must be valid integers")
    label = EVENT_TYPE_NAMES[event_type]
    if event_num < 0:
        raise ValidationError(f"Invalid {label} event number {event_num}; event numbers are not negative")
    if event_type in {-1, 0, 1, 4, 12} and event_num != 0:
        raise ValidationError(
            f"{label} events have no number; give '{_EVENT_ID_TO_SPEC[event_type]}'"
            + (" with the other object, as collision:<object_name>" if event_type == 4 else "")
        )
    if event_type == 2 and event_num > 11:
        raise ValidationError(f"Invalid alarm {event_num}; alarms are numbered 0-11 (alarm:0 to alarm:11)")
    if event_type == 3 and event_num > 2:
        raise ValidationError(
            f"Invalid step event {event_num}; use step:0 (step), step:1 (begin_step) or step:2 (end_step)"
        )
    if event_type == 8 and event_num not in _DRAW_SUBTYPES:
        raise ValidationError(
            f"Invalid draw event subtype {event_num}; draw events are draw:0 (draw), {_sub_event_names(8)}"
        )
    if event_type == 7 and event_num not in _OTHER_SUBTYPES:
        raise ValidationError(
            f"Invalid other event subtype {event_num}; use a named event such as room_start, game_start, "
            "animation_end, user_event_0 (other:10) to user_event_15 (other:25) or async_http"
        )
    if event_type in _KEY_EVENT_TYPES and event_num > 255:
        raise ValidationError(f"Invalid key code {event_num}; keyboard events use codes 0-255")


@dataclass(frozen=True)
class EventSpec:
    """A validated event specification."""

    type_name: str
    event_type: int
    event_num: int = 0
    collision_object: str | None = None

    @property
    def canonical(self) -> str:
        if self.collision_object is not None:
            return f"collision:{self.collision_object}"
        return f"{self.type_name}:{self.event_num}"


# "collision:o_wall", "Collision_o_wall(.gml)", "collision with o_wall", "Collision - o_wall".
_COLLISION_SPEC = re.compile(
    r"^(?:ev_)?collision\s*(?:[:_\-]\s*|\s+)(?:with\s+)?(?P<object>[^\s:]+?)(?:\.gml)?$", re.IGNORECASE
)
_TRAILING_NUMBER = re.compile(r"^(?P<type>[a-z][a-z_]*?)_?(?P<number>\d+)$")


def _event_type_id(type_name: str) -> int | None:
    type_name = _EVENT_TYPE_SYNONYMS.get(type_name, type_name)
    if type_name == "precreate":
        return None
    return EVENT_TYPE_IDS.get(type_name)


def _key_code(name: str) -> int | None:
    name = name.removeprefix("vk_")
    if len(name) == 1 and name.isalpha():
        return ord(name.upper())
    return _KEY_CODES.get(name)


def _numbered_event(type_name: str, number: int) -> str | None:
    """``type`` plus a number, as "type:number" (or the Other event a numbered family means)."""
    family = _NUMBERED_OTHER_EVENTS.get(type_name)
    if family is not None:
        first, last = family
        if not 0 <= number <= last:
            raise ValidationError(f"Invalid {type_name.replace('_', ' ')} {number}; they are numbered 0-{last}")
        return f"other:{first + number}"
    event_type = _event_type_id(type_name)
    return None if event_type is None else f"{_EVENT_ID_TO_SPEC[event_type]}:{number}"


def _named_sub_event(type_name: str, name: str) -> str | None:
    """A sub-event given by name under its type: "step:begin", "draw:gui", "keyboard:vk_left"."""
    event_type = _event_type_id(type_name)
    if event_type is None:
        return None
    canonical_type = _EVENT_ID_TO_SPEC[event_type]
    if name.isdigit():
        return f"{canonical_type}:{int(name)}"
    if event_type in _KEY_EVENT_TYPES:
        code = _key_code(name)
        return None if code is None else f"{canonical_type}:{code}"
    for candidate in (name, f"{canonical_type}_{name}", f"{name}_{canonical_type}", f"{type_name}_{name}"):
        canonical = _ALL_EVENT_NAMES.get(candidate) or _COMPACT_EVENT_NAMES.get(candidate.replace("_", ""))
        if canonical is not None and canonical.startswith(f"{canonical_type}:"):
            return canonical
    return None


def _resolve_event_name(key: str) -> str | None:
    """Resolve a normalised (lower case, underscore-separated) event name to "type:number"."""
    canonical = _ALL_EVENT_NAMES.get(key) or _COMPACT_EVENT_NAMES.get(key.replace("_", ""))
    if canonical is not None:
        return canonical
    if key.count(":") == 1:
        type_name, suffix = (part.strip("_") for part in key.split(":"))
        if not suffix:
            return _numbered_event(type_name, 0)
        if re.fullmatch(r"-?\d+", suffix):
            return _numbered_event(type_name, int(suffix))
        return _named_sub_event(type_name, suffix)
    if ":" in key:
        return None
    type_id = _event_type_id(key)
    if type_id is not None:
        return f"{_EVENT_ID_TO_SPEC[type_id]}:0"
    numbered = _TRAILING_NUMBER.match(key)
    if numbered:
        resolved = _numbered_event(numbered["type"], int(numbered["number"]))
        if resolved is not None:
            return resolved
    # "keypress_space", "key_press_space", "mouse_left_pressed", "other_room_start".
    parts = key.split("_")
    for split in range(1, len(parts)):
        resolved = _named_sub_event("_".join(parts[:split]), "_".join(parts[split:]))
        if resolved is not None:
            return resolved
    return None


def parse_event_spec(value: Any) -> EventSpec:
    """Parse CLI/MCP event syntax, including ``collision:<object_name>``.

    Also accepted: the event's file name ("Step_1", "Draw_64", "Collision_o_wall"), the names
    the IDE and GML use ("Begin Step", "Draw GUI", "alarm[0]", "ev_user0", "keyboard:vk_left").
    """
    candidate = str(value).strip() if value is not None else ""
    if not candidate:
        raise ValidationError(f"Event specification cannot be empty. {EVENT_SPEC_HELP}")

    collision = _COLLISION_SPEC.match(candidate)
    if collision:
        collision_object = validate_resource_name(collision["object"], "collision object")
        if collision_object.lstrip("-").isdigit():
            raise ValidationError("Collision events require an object name, not a numeric event subtype")
        return EventSpec("collision", EVENT_TYPE_IDS["collision"], collision_object=collision_object)

    # Spaces, hyphens and brackets separate words ("Begin Step", "Pre-Draw", "alarm[0]"); a minus
    # sign before a number stays, so a negative number is reported rather than misread.
    key = re.sub(r"[\s\[\]()]+|-(?!\d)", "_", candidate.lower().removesuffix(".gml"))
    key = re.sub(r"_*:_*", ":", re.sub(r"_+", "_", key)).strip("_")
    if key == "collision":
        raise ValidationError("Collision events require an object name, for example collision:o_wall")
    if key in {"precreate", "pre_create"}:
        raise ValidationError(
            "PreCreate is generated by GameMaker and cannot be added; put setup code in the create event."
        )

    resolved = None
    for variant in dict.fromkeys(
        (key, key.removeprefix("ev_"), key.removesuffix("_event"), key.removeprefix("ev_").removesuffix("_event"))
    ):
        if variant:
            resolved = _resolve_event_name(variant)
        if resolved is not None:
            break
    if resolved is None:
        raise ValidationError(f"Unknown event '{candidate}'. {EVENT_SPEC_HELP}")

    type_name, number = resolved.split(":")
    if type_name == "collision":
        raise ValidationError("Collision events require an object name, for example collision:o_wall")
    event_type = EVENT_TYPE_IDS[type_name]
    validate_event_numbers(event_type, int(number))
    return EventSpec(type_name, event_type, event_num=int(number))


def parse_event_filename(filename: str) -> EventSpec:
    """Parse a GameMaker event filename into its canonical event model."""
    if not filename.endswith(".gml"):
        raise ValidationError(f"Invalid event filename: {filename}")

    stem = filename[:-4]
    if stem.startswith("Collision_"):
        collision_object = stem[len("Collision_") :]
        if not collision_object:
            raise ValidationError(f"Invalid collision event filename: {filename}")
        return parse_event_spec(f"collision:{collision_object}")

    if "_" not in stem:
        raise ValidationError(f"Invalid event filename: {filename}")
    type_label, number = stem.rsplit("_", 1)
    event_type = _EVENT_LABEL_TO_ID.get(type_label.lower())
    if event_type is None:
        raise ValidationError(f"Unknown event filename type: {filename}")
    try:
        event_num = int(number)
    except ValueError as exc:
        raise ValidationError(f"Invalid event filename number: {filename}") from exc
    validate_event_numbers(event_type, event_num)
    return EventSpec(_EVENT_ID_TO_SPEC[event_type], event_type, event_num=event_num)


def event_display_name(event: Mapping[str, Any]) -> str:
    """Name an object's event the way the IDE does, e.g. "Begin Step", "Draw GUI", "Alarm 2"."""
    event_type = event.get("eventType")
    event_num = event.get("eventNum")
    if event_type == EVENT_TYPE_IDS["collision"]:
        target = collision_object_name(event.get("collisionObjectId"))
        return f"Collision with {target}" if target else "Collision"
    if event_type == EVENT_TYPE_IDS["gesture"] and isinstance(event_num, int):
        # Numbers from 64 are the same gestures detected anywhere on screen ("Global").
        index = event_num - 64 if event_num >= 64 else event_num
        if 0 <= index < len(_GESTURE_NAMES):
            return f"{'Global ' if event_num >= 64 else ''}{_GESTURE_NAMES[index]}"
    known_type = event_type if isinstance(event_type, int) else -1
    type_name = _EVENT_ID_TO_SPEC.get(known_type)
    label = EVENT_TYPE_NAMES.get(known_type, f"Event {event_type}")
    named = _SUB_EVENT_DISPLAY_NAMES.get(f"{type_name}:{event_num}")
    if named:
        return named
    return label if event_num in (0, None) and event_type not in (2, 5, 9, 10) else f"{label} {event_num}"


def collision_object_name(reference: Any) -> str | None:
    """Return the object name from a modern GameMaker object reference."""
    if not isinstance(reference, Mapping):
        return None
    name = reference.get("name")
    return name if isinstance(name, str) and name else None


def event_filename(event_type: int, event_num: int, collision_object_id: Any = None) -> str:
    """Return the GameMaker filename for an event entry."""
    validate_event_numbers(event_type, event_num)
    type_label = EVENT_TYPE_NAMES.get(event_type)
    if type_label is None:
        raise ValidationError(f"Unknown event type id: {event_type}")
    if event_type == EVENT_TYPE_IDS["collision"]:
        object_name = collision_object_name(collision_object_id)
        if object_name is None:
            raise ValidationError("Collision event is missing a valid collisionObjectId reference")
        validate_resource_name(object_name, "collision object")
        return f"Collision_{object_name}.gml"
    return f"{type_label}_{event_num}.gml"


def event_filename_from_entry(event: Mapping[str, Any]) -> str:
    """Return the expected filename for a serialized GMEvent entry."""
    return event_filename(
        int(event.get("eventType", 0)),
        int(event.get("eventNum", 0)),
        event.get("collisionObjectId"),
    )


def event_matches(event: Mapping[str, Any], spec: EventSpec) -> bool:
    """Return whether a serialized event entry represents ``spec``."""
    if event.get("eventType") != spec.event_type:
        return False
    if spec.collision_object is not None:
        return collision_object_name(event.get("collisionObjectId")) == spec.collision_object
    return event.get("eventNum") == spec.event_num


def rewrite_collision_event_target(
    event: dict[str, Any],
    old_name: str,
    new_name: str,
    *,
    old_path: str,
    new_path: str,
) -> bool:
    """Rewrite one exact collision target reference and its canonical event identity.

    ``old_path``/``new_path`` are the registered ``.yy`` paths of the target
    object; folder casing differs between IDE-created and tool-created assets.
    """
    if event.get("eventType") != EVENT_TYPE_IDS["collision"]:
        return False
    reference = event.get("collisionObjectId")
    if not isinstance(reference, Mapping):
        return False

    old_path = old_path.replace("\\", "/")
    name_matches = reference.get("name") == old_name
    path_matches = str(reference.get("path") or "").replace("\\", "/") == old_path
    if not name_matches and not path_matches:
        return False
    if not name_matches or not path_matches:
        raise ValidationError(f"Collision event has a partial/corrupt reference to '{old_name}'")
    if event.get("eventNum") != 0:
        raise ValidationError(f"Collision event for '{old_name}' must use eventNum 0")

    old_identity = f"Collision_{old_name}"
    if event.get("%Name") != old_identity or event.get("name") != old_identity:
        raise ValidationError(f"Collision event identity does not match target '{old_name}'")

    new_identity = f"Collision_{new_name}"
    event["%Name"] = new_identity
    event["name"] = new_identity
    event["collisionObjectId"] = {"name": new_name, "path": new_path.replace("\\", "/")}
    return True


def event_format_for_object(object_data: Mapping[str, Any]) -> str:
    """Return the ``$GMEvent`` tag used by an object's GameMaker format.

    Only the 2023+ ``$GM*`` JSON format is written. Older objects are refused
    instead of receiving event entries in a format their IDE cannot read.
    """
    if "$GMObject" not in object_data and str(object_data.get("resourceVersion", "")).startswith("1."):
        raise ValidationError(
            "This object uses the pre-2023 GameMaker file format (resourceVersion 1.x, no $GMObject tag). "
            "Open and save the project in GameMaker 2023.2 or later before editing events."
        )
    for event in object_data.get("eventList") or []:
        if isinstance(event, Mapping) and "$GMEvent" in event:
            return str(event["$GMEvent"])
    # Current IDEs write "$GMEvent": "v1" even inside "$GMObject": "" files.
    return "v1"


def build_event_entry(
    spec: EventSpec,
    collision_reference: Mapping[str, str] | None = None,
    *,
    object_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a modern GMEvent entry from a parsed specification.

    When the owning object's data is given, its format decides the event tag
    and legacy formats are refused.
    """
    event_tag = "v1" if object_data is None else event_format_for_object(object_data)
    if spec.collision_object is not None:
        if collision_reference is None or collision_object_name(collision_reference) != spec.collision_object:
            raise ValidationError(f"Collision event target '{spec.collision_object}' is not resolved")
        collision_object_id: Mapping[str, str] | None = dict(collision_reference)
    else:
        collision_object_id = None

    filename = event_filename(spec.event_type, spec.event_num, collision_object_id)
    event_name = filename.removesuffix(".gml")
    return {
        "$GMEvent": event_tag,
        "%Name": event_name,
        "collisionObjectId": collision_object_id,
        "eventNum": spec.event_num,
        "eventType": spec.event_type,
        "isDnD": False,
        "name": event_name,
        "resourceType": "GMEvent",
        "resourceVersion": "2.0",
    }


def resolve_collision_object_reference(project_root: str | Path, object_name: str) -> dict[str, str]:
    """Resolve an existing project object to a GameMaker object reference."""
    root = Path(project_root).resolve()
    object_name = validate_resource_name(object_name, "collision object")
    yyp_path = find_yyp(root)
    project_data = load_json_loose(yyp_path)
    if not isinstance(project_data, dict):
        raise GMSError(f"Failed to load GameMaker project: {yyp_path}")

    resources = project_data.get("resources", [])
    if not isinstance(resources, list):
        raise ValidationError("Malformed project resources")
    if not any(
        isinstance(resource, dict)
        and isinstance(resource.get("id"), dict)
        and resource["id"].get("name") == object_name
        for resource in resources
    ):
        raise AssetNotFoundError(f"Collision target object '{object_name}' is not registered in the project")
    from .project_validation import resolve_asset_reference

    return resolve_asset_reference(root, object_name, "GMObject")
