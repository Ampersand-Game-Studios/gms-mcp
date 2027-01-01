#!/usr/bin/env python3
"""
GameMaker Studio Room Instance Helper
Provides CLI and library functions for managing object instances in rooms.
"""

import re
import math
import os
import json
import argparse
import sys
from pathlib import Path
from typing import Dict, List, Any, Optional

from .utils import atomic_write_text, load_json_loose, save_json_loose, find_yyp, validate_working_directory
from .exceptions import GMSError, ProjectNotFoundError, AssetNotFoundError, ValidationError
from .path_safety import project_child_path, validate_resource_name
from .transactions import transactional_unlink

# ------------------------------------------------------------------
# Internal Helpers
# ------------------------------------------------------------------


def _find_room_file(room_name: str, project_root: str | Path | None = None) -> Path:
    """Find the .yy file for a room."""
    room_name = validate_resource_name(room_name, "room")
    root = Path(project_root).resolve() if project_root is not None else Path.cwd().resolve()
    from .project_validation import resolve_asset_reference

    try:
        reference = resolve_asset_reference(root, room_name, "GMRoom")
    except ValidationError as exc:
        raise AssetNotFoundError(f"Room '{room_name}' is not a registered valid room: {exc}") from exc
    return project_child_path(reference["path"], project_root=root, kind=f"room '{room_name}'")


def _load_room_data(room_path: Path) -> Dict[str, Any]:
    """Load room JSON data."""
    data = load_json_loose(room_path)
    if not isinstance(data, dict) or data.get("resourceType") != "GMRoom":
        raise GMSError(f"Failed to load room data from {room_path}")
    return data


def _save_room_data(room_path: Path, data: Dict[str, Any]):
    """Save room JSON data."""
    save_json_loose(room_path, data)


def require_current_room_format(room_data: Dict[str, Any], room_name: str) -> None:
    """New room entries are written in the GameMaker 2023+ shape ($GM* tags, resourceVersion 2.0).

    A room saved by an older IDE uses a different shape; adding 2023+ entries to it would produce
    a file that IDE cannot load, so such rooms are refused instead.
    """
    if "$GMRoom" not in room_data or str(room_data.get("resourceVersion")) != "2.0":
        raise ValidationError(
            f"Room '{room_name}' uses the pre-2023 GameMaker room format (resourceVersion "
            f"{room_data.get('resourceVersion')!r}, no $GMRoom tag), which this tool does not write. Open the "
            "project in GameMaker 2023.4 or later and save it to upgrade the format, then retry."
        )


def creation_code_path(room_path: Path, instance_name: str) -> Path:
    """GameMaker reads an instance's creation code from rooms/<room>/InstanceCreationCode_<instance>.gml."""
    return project_child_path(room_path.parent, f"InstanceCreationCode_{instance_name}.gml", kind="creation code path")


def _find_layer_by_name(room_data: Dict[str, Any], layer_name: str) -> Dict[str, Any]:
    """Find a layer by name in room data."""
    for layer in _iter_layers(room_data.get("layers", [])):
        if layer.get("name") == layer_name:
            return layer
    raise ValidationError(f"Layer '{layer_name}' not found in room")


def _instance_layer(room_data: Dict[str, Any], layer_name: Optional[str], room_name: str) -> Dict[str, Any]:
    """The instance layer to place an instance on.

    A named layer is matched exactly, else ignoring case. Without a name the room's "Instances"
    layer is used, or its only instance layer.
    """
    layers = list(_iter_layers(room_data.get("layers", [])))
    instance_layers = [layer for layer in layers if layer.get("resourceType") == "GMRInstanceLayer"]
    names = ", ".join(f"'{layer.get('name')}'" for layer in instance_layers)
    available = (
        f"Its instance layers are {names}."
        if instance_layers
        else f"It has no instance layer; add one with gm_room_layer_add (gms room layer add {room_name} instance Instances)."
    )
    if not layer_name:
        named = [layer for layer in instance_layers if layer.get("name") == "Instances"]
        if named or len(instance_layers) == 1:
            return (named or instance_layers)[0]
        raise ValidationError(
            f"Room '{room_name}' has no single instance layer to use; name one with layer. {available}"
        )

    matches = [layer for layer in layers if layer.get("name") == layer_name] or [
        layer for layer in layers if str(layer.get("name", "")).lower() == layer_name.lower()
    ]
    if len(matches) != 1:
        problem = "is not in" if not matches else "names more than one layer of"
        raise ValidationError(f"Layer '{layer_name}' {problem} room '{room_name}'. {available}")
    layer = matches[0]
    if layer.get("resourceType") != "GMRInstanceLayer":
        raise ValidationError(
            f"Layer '{layer.get('name')}' is not an instance layer (type: {layer.get('resourceType')}). {available}"
        )
    return layer


def _iter_layers(layers: Any):
    """Yield every layer in GameMaker's nested room-layer hierarchy."""
    if not isinstance(layers, list):
        return
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        yield layer
        yield from _iter_layers(layer.get("layers", []))


# ------------------------------------------------------------------
# Library Functions
# ------------------------------------------------------------------


_INSTANCE_NAME = re.compile(r"inst_[0-9A-Fa-f]+")


def _new_instance_name(project_root: Path) -> str:
    """Name a new instance as the IDE does: ``inst_`` and eight hex digits, unique in the project.

    Instance names are global identifiers in GML, so the name must not repeat in any room.
    """
    import secrets

    taken: set[str] = set()
    for room_file in (project_root / "rooms").glob("*/*.yy"):
        try:
            text = room_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        taken.update(name.upper() for name in _INSTANCE_NAME.findall(text))
    while True:
        name = f"inst_{secrets.randbits(32):08X}"
        if name.upper() not in taken:
            return name


def add_instance(
    room_name: str,
    object_name: str,
    x: float,
    y: float,
    layer_name: str | None = None,
    project_root: str | Path | None = None,
    *,
    quiet: bool = False,
) -> str:
    """
    Add an object instance to a room layer.
    Without layer_name the room's "Instances" layer, or its only instance layer, is used.
    Returns the new instance name.
    """
    room_name = validate_resource_name(room_name, "room")
    object_name = validate_resource_name(object_name, "object")
    room_path = _find_room_file(room_name, project_root)
    room_data = _load_room_data(room_path)
    require_current_room_format(room_data, room_name)

    from .project_validation import resolve_asset_reference

    root = Path(project_root).resolve() if project_root is not None else Path.cwd().resolve()
    object_reference = resolve_asset_reference(root, object_name, "GMObject")

    layer = _instance_layer(room_data, layer_name, room_name)
    layer_name = layer.get("name")

    instance_id = _new_instance_name(root)

    # Create the instance entry (GameMaker-compatible, with type tag first)
    new_instance = {
        "$GMRInstance": "",
        "%Name": instance_id,
        "colour": 4294967295,
        "frozen": False,
        "hasCreationCode": False,
        "ignore": False,
        "imageIndex": 0,
        "imageSpeed": 1.0,
        "inheritCode": False,
        "inheritedItemId": None,
        "inheritItemSettings": False,
        "isDnd": False,
        "name": instance_id,
        "objectId": object_reference,
        "properties": [],
        "resourceType": "GMRInstance",
        "resourceVersion": "2.0",
        "rotation": 0.0,
        "scaleX": 1.0,
        "scaleY": 1.0,
        "x": float(x),
        "y": float(y),
    }

    if "instances" not in layer:
        layer["instances"] = []
    layer["instances"].append(new_instance)

    # Ensure the instance is also present in instanceCreationOrder.
    # The GameMaker IDE/compiler relies on this list, not just layers[].instances[].
    creation_order = room_data.get("instanceCreationOrder")
    if not isinstance(creation_order, list):
        creation_order = []
        room_data["instanceCreationOrder"] = creation_order

    def _in_creation_order(entry: Any) -> bool:
        if isinstance(entry, str):
            return entry == instance_id
        if isinstance(entry, dict):
            return entry.get("name") == instance_id or entry.get("%Name") == instance_id
        return False

    if not any(_in_creation_order(e) for e in creation_order):
        # Preserve existing style if possible (string vs dict entries).
        if creation_order and isinstance(creation_order[0], str):
            creation_order.append(instance_id)
        else:
            creation_order.append(
                {
                    "name": instance_id,
                    "path": room_path.relative_to(root).as_posix(),
                }
            )

    _save_room_data(room_path, room_data)
    if not quiet:
        print(f"[OK] Added instance of '{object_name}' to layer '{layer_name}' at ({x}, {y})")
        print(f"  Instance name: {instance_id}")
    return instance_id


def remove_instance(room_name: str, instance_id: str):
    """Remove an instance from a room."""
    room_name = validate_resource_name(room_name, "room")
    instance_id = validate_resource_name(instance_id, "instance")
    room_path = _find_room_file(room_name)
    room_data = _load_room_data(room_path)

    found = False
    for layer in _iter_layers(room_data.get("layers", [])):
        if layer.get("resourceType") == "GMRInstanceLayer":
            instances = layer.get("instances", [])
            new_instances = [inst for inst in instances if inst.get("name") != instance_id]
            if len(new_instances) < len(instances):
                layer["instances"] = new_instances
                found = True
                break

    if not found:
        present = [
            f"{inst.get('name')} ({(inst.get('objectId') or {}).get('name', '?')})"
            for layer in _iter_layers(room_data.get("layers", []))
            if layer.get("resourceType") == "GMRInstanceLayer"
            for inst in layer.get("instances", [])
        ]
        listing = ", ".join(present[:20]) + (f" and {len(present) - 20} more" if len(present) > 20 else "")
        raise AssetNotFoundError(
            f"Instance '{instance_id}' not found in room '{room_name}'. "
            + (f"Its instances are: {listing}." if present else "The room has no instances.")
        )

    # Also remove from instanceCreationOrder if present.
    creation_order = room_data.get("instanceCreationOrder")
    if isinstance(creation_order, list) and creation_order:

        def _keep(entry: Any) -> bool:
            if isinstance(entry, str):
                return entry != instance_id
            if isinstance(entry, dict):
                return not (entry.get("name") == instance_id or entry.get("%Name") == instance_id)
            return True

        room_data["instanceCreationOrder"] = [e for e in creation_order if _keep(e)]

    # Check for and remove creation code file if it exists
    code_path = creation_code_path(room_path, instance_id)
    if code_path.exists():
        transactional_unlink(code_path)
        print(f"[OK] Removed creation code file: {code_path}")

    _save_room_data(room_path, room_data)
    print(f"[OK] Removed instance '{instance_id}' from room '{room_name}'")
    return True


def list_instances(room_name: str, layer_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """List instances in a room, optionally filtered by layer."""
    room_name = validate_resource_name(room_name, "room")
    room_path = _find_room_file(room_name)
    room_data = _load_room_data(room_path)

    results = []
    print(f"[ROOM] Instances in room '{room_name}':")

    layers = list(_iter_layers(room_data.get("layers", [])))
    if layer_name:
        layers = [l for l in layers if l.get("name") == layer_name]
        if not layers:
            raise ValidationError(f"Layer '{layer_name}' not found in room")

    for layer in layers:
        if layer.get("resourceType") == "GMRInstanceLayer":
            instances = layer.get("instances", [])
            if not instances and not layer_name:
                continue

            print(f"\n[FOLDER] Layer: {layer.get('name')}")
            print(f"{'Instance Name':<35} {'Object':<20} {'Position':<15} {'Scale':<10} {'Rotation'}")
            print("-" * 90)

            for inst in instances:
                obj_name = (inst.get("objectId") or {}).get("name", "Unknown")
                pos = f"({inst.get('x')}, {inst.get('y')})"
                scale = f"({inst.get('scaleX')}, {inst.get('scaleY')})"
                rot = inst.get("rotation")
                name = inst.get("name")

                print(f"{name:<35} {obj_name:<20} {pos:<15} {scale:<10} {rot}")
                results.append(
                    {
                        "name": name,
                        "object": obj_name,
                        "layer": layer.get("name"),
                        "x": inst.get("x"),
                        "y": inst.get("y"),
                        "scale_x": inst.get("scaleX"),
                        "scale_y": inst.get("scaleY"),
                        "rotation": rot,
                    }
                )

    if not results:
        print("No instances found")

    return results


def transform_instance(root: Path, room_name: str, instance_id: str, dry_run: bool, **kwargs) -> Dict[str, Any]:
    instance_id = validate_resource_name(instance_id, "instance")
    room_path = _find_room_file(room_name, root)
    room_data = _load_room_data(room_path)
    matches = [
        (layer, inst)
        for layer in _iter_layers(room_data.get("layers", []))
        if layer.get("resourceType") == "GMRInstanceLayer"
        for inst in layer.get("instances", [])
        if inst.get("name") == instance_id
    ]
    if not matches:
        raise AssetNotFoundError(f"Instance '{instance_id}' not found in room '{room_name}'")
    layer, instance = matches[0]
    if (
        len(matches) != 1
        or instance.get("inheritItemSettings")
        or instance.get("inheritedItemId")
        or layer.get("hierarchyFrozen")
        or instance.get("frozen")
    ):
        raise ValidationError("Cannot change an ambiguous, inherited or locked placement.")
    patch = {}
    for key in ("x", "y", "scaleX", "scaleY", "rotation"):
        if kwargs.get(key) is not None:
            value = float(kwargs[key])
            if not math.isfinite(value) or abs(value) > 3.4e38:
                raise ValidationError(f"Invalid transform value for {key}")
            patch[key] = value
    if "object_name" in kwargs:
        from .project_validation import resolve_asset_reference

        patch["objectId"] = resolve_asset_reference(root, kwargs["object_name"], "GMObject")
    if not patch:
        raise ValidationError("Supply at least one instance property.")
    before = {key: instance.get(key) for key in patch}
    if not dry_run and before != patch:
        instance.update(patch)
        _save_room_data(room_path, room_data)
    return {
        "ok": True,
        "dry_run": dry_run,
        "asset": room_name,
        "instance_id": instance_id,
        "before": before,
        "after": patch,
    }


def modify_instance(room_name: str, instance_id: str, **kwargs):
    transform_instance(Path.cwd(), room_name, instance_id, False, **kwargs)
    print(f"[OK] Modified instance '{instance_id}' in room '{room_name}'")
    return True


def set_creation_code(room_name: str, instance_id: str, code: str):
    """Set creation code for an instance."""
    room_name = validate_resource_name(room_name, "room")
    instance_id = validate_resource_name(instance_id, "instance")
    room_path = _find_room_file(room_name)
    room_data = _load_room_data(room_path)

    found_inst = None
    for layer in _iter_layers(room_data.get("layers", [])):
        if layer.get("resourceType") == "GMRInstanceLayer":
            for inst in layer.get("instances", []):
                if inst.get("name") == instance_id:
                    found_inst = inst
                    break
        if found_inst:
            break

    if not found_inst:
        raise AssetNotFoundError(f"Instance '{instance_id}' not found in room '{room_name}'")

    # Create the code file
    code_path = creation_code_path(room_path, instance_id)
    atomic_write_text(code_path, code)

    # Update instance to indicate it has code
    found_inst["hasCreationCode"] = True

    _save_room_data(room_path, room_data)
    print(f"[OK] Set creation code for instance '{instance_id}'")
    print(f"  Code file: {code_path}")
    return True


# ------------------------------------------------------------------
# CLI Handlers
# ------------------------------------------------------------------


def handle_add_instance(args):
    return add_instance(args.room, args.object, args.x, args.y, args.layer)


def handle_remove_instance(args):
    return remove_instance(args.room, args.instance_id)


def handle_list_instances(args):
    return list_instances(args.room, args.layer)


def handle_modify_instance(args):
    props = {}
    if args.x is not None:
        props["x"] = args.x
    if args.y is not None:
        props["y"] = args.y
    if args.scale_x is not None:
        props["scaleX"] = args.scale_x
    if args.scale_y is not None:
        props["scaleY"] = args.scale_y
    if args.rotation is not None:
        props["rotation"] = args.rotation
    if args.object is not None:
        props["object_name"] = args.object
    return modify_instance(args.room, args.instance_id, **props)


def handle_set_creation_code(args):
    return set_creation_code(args.room, args.instance_id, args.code)


def main():
    parser = argparse.ArgumentParser(description="GameMaker Studio Room Instance Helper")
    subparsers = parser.add_subparsers(dest="command", help="Instance operation")

    # Add Instance
    add_parser = subparsers.add_parser("add-instance", help="Add an object instance to a room layer")
    add_parser.add_argument("room", help="Room name")
    add_parser.add_argument("object", help="Object name")
    add_parser.add_argument("--x", type=float, default=0.0, help="X position")
    add_parser.add_argument("--y", type=float, default=0.0, help="Y position")
    add_parser.add_argument("--layer", help="Layer name (default: Instances, or the room's only instance layer)")
    add_parser.set_defaults(func=handle_add_instance)

    # Remove Instance
    remove_parser = subparsers.add_parser("remove-instance", help="Remove an instance from a room")
    remove_parser.add_argument("room", help="Room name")
    remove_parser.add_argument("instance_id", help="Instance ID (e.g. inst_12345678)")
    remove_parser.set_defaults(func=handle_remove_instance)

    # List Instances
    list_parser = subparsers.add_parser("list-instances", help="List instances in a room")
    list_parser.add_argument("room", help="Room name")
    list_parser.add_argument("--layer", help="Filter by layer name")
    list_parser.set_defaults(func=handle_list_instances)

    # Modify Instance
    modify_parser = subparsers.add_parser("modify-instance", help="Modify properties of an instance")
    modify_parser.add_argument("room", help="Room name")
    modify_parser.add_argument("instance_id", help="Instance ID")
    modify_parser.add_argument("--x", type=float, help="New X position")
    modify_parser.add_argument("--y", type=float, help="New Y position")
    modify_parser.add_argument("--scale-x", type=float, help="New X scale")
    modify_parser.add_argument("--scale-y", type=float, help="New Y scale")
    modify_parser.add_argument("--rotation", type=float, help="New rotation")
    modify_parser.add_argument("--object", help="New object type")
    modify_parser.set_defaults(func=handle_modify_instance)

    # Set Creation Code
    code_parser = subparsers.add_parser("set-creation-code", help="Set creation code for an instance")
    code_parser.add_argument("room", help="Room name")
    code_parser.add_argument("instance_id", help="Instance ID")
    code_parser.add_argument("--code", required=True, help="GML code")
    code_parser.set_defaults(func=handle_set_creation_code)

    return run_room_helper_cli(
        parser,
        "instance",
        {
            "add-instance": "add",
            "remove-instance": "remove",
            "list-instances": "list",
            "modify-instance": "modify",
            "set-creation-code": "set-creation-code",
        },
    )


def run_room_helper_cli(parser: argparse.ArgumentParser, room_category: str, actions: Dict[str, str]):
    """Run a room helper subcommand under the same lock, journal and validation as ``gms room ...``."""
    if len(sys.argv) == 1:
        parser.print_help()
        return False

    validate_working_directory()
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        return False
    args.category = "room"
    args.room_category = room_category
    setattr(args, f"{room_category}_action", actions[args.command])
    args.project_root = str(Path.cwd())
    from .gms import _execute_project_command

    try:
        return _execute_project_command(args)
    except GMSError as e:
        print(f"[ERROR] {e.message}")
        raise
    except Exception as e:
        print(f"[ERROR] Unexpected error: {e}")
        return False


if __name__ == "__main__":
    try:
        success = main()
        sys.exit(0 if success else 1)
    except GMSError as e:
        sys.exit(e.exit_code)
    except Exception:
        sys.exit(1)
