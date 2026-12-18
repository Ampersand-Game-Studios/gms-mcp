from __future__ import annotations

# pyright: reportAttributeAccessIssue=false

import os
import sys
import platform
from pathlib import Path
from typing import Optional

from ..utils import find_yyp
from ..exceptions import ProjectNotFoundError


class RunnerDiscoveryMixin:
    def _selected_install_root(self) -> Optional[Path]:
        runtime_path = getattr(self, "runtime_path", None)
        if not runtime_path:
            return None
        path = Path(runtime_path)
        try:
            return path.parents[2] if path.parent.name == "runtimes" and path.parent.parent.name == "Cache" else None
        except IndexError:
            return None

    def find_project_file(self) -> Path:
        """Find the .yyp file in the project root."""
        if self.yyp_file:
            return self.yyp_file

        # First try the current directory
        try:
            self.yyp_file = find_yyp(self.project_root)
            return self.yyp_file
        except ProjectNotFoundError:
            if not (self.project_root / "gamemaker").is_dir():
                raise
        except SystemExit:
            pass

        # If not found, check if we're in root and need to look in gamemaker/ subdirectory
        gamemaker_subdir = self.project_root / "gamemaker"
        if gamemaker_subdir.exists() and gamemaker_subdir.is_dir():
            try:
                self.yyp_file = find_yyp(gamemaker_subdir)
                # Update project_root to point to gamemaker directory
                self.project_root = gamemaker_subdir.resolve()
                from ..run_session import RunSessionManager
                from ..runtime_manager import RuntimeManager

                self._session_manager = RunSessionManager(self.project_root)
                self._runtime_manager = RuntimeManager(self.project_root)
                return self.yyp_file
            except (SystemExit, ProjectNotFoundError):
                pass

        raise FileNotFoundError(f"No .yyp file found in {self.project_root} or {self.project_root}/gamemaker")

    def find_gamemaker_runtime(self) -> Optional[Path]:
        """Locate GameMaker runtime and Igor binary using RuntimeManager."""
        if self.igor_path:
            return self.igor_path

        runtime_info = self._runtime_manager.select(self.runtime_version)
        for message in self._runtime_manager.discovery_diagnostics:
            # stderr: inside the MCP server, stdout carries the protocol and a stray line breaks it.
            print(f"[WARN] {message}", file=sys.stderr)
        if runtime_info and runtime_info.is_valid:
            self.igor_path = Path(runtime_info.igor_path)
            self.runtime_path = Path(runtime_info.path)
            return self.igor_path

        return None

    def get_prefabs_path(self) -> Optional[Path]:
        """
        Get the path to the GameMaker prefabs library.

        Prefabs are required for projects that use ForcedPrefabProjectReferences.
        The path can be configured via:
        1. GMS_PREFABS_PATH environment variable
        2. Auto-detected from ProgramData (Windows) or standard locations

        Returns:
            Path to prefabs folder, or None if not found
        """
        # Check environment variable first
        env_path = os.environ.get("GMS_PREFABS_PATH")
        if env_path:
            prefabs_path = Path(env_path)
            if prefabs_path.exists():
                return prefabs_path

        system = platform.system()
        install_root = self._selected_install_root()
        selected_prefabs = install_root / "Prefabs" if install_root is not None else None
        if selected_prefabs is not None and selected_prefabs.exists():
            return selected_prefabs

        if system == "Windows":
            # Default Windows location
            default_paths = [
                Path("C:/ProgramData/GameMakerStudio2/Prefabs"),
                Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "GameMakerStudio2" / "Prefabs",
            ]
        elif system == "Darwin":
            # macOS location
            default_paths = [
                Path("/Users/Shared/GameMakerStudio2/Prefabs"),
                Path("/Library/Application Support/GameMakerStudio2/Prefabs"),
                Path.home() / "Library/Application Support/GameMakerStudio2/Prefabs",
            ]
        else:
            # Linux location
            default_paths = [
                Path.home() / ".config/GameMakerStudio2/Prefabs",
                Path("/opt/GameMakerStudio2/Prefabs"),
            ]

        for path in default_paths:
            if path.exists():
                return path

        return None

    def find_license_file(self) -> Optional[Path]:
        """Find GameMaker license file."""
        explicit_license = os.environ.get("GMS_MCP_LICENSE_FILE")
        if explicit_license is not None:
            # CI supplies one exact ephemeral file. If it is missing, fail closed
            # instead of searching the rest of the machine for another licence.
            license_path = Path(explicit_license).expanduser()
            return license_path if license_path.is_file() else None

        valid_filenames = ("license.plist", "licence.plist")
        valid_lower = {name.lower() for name in valid_filenames}
        # GameMaker stores a bundled Node/npm tree and build caches under the user profile;
        # walking them with rglob burns seconds per call and can never hold a licence plist.
        skip_dirs = {"cache", "download", "layouts", "logs", "node", "node_modules", "themes"}
        max_depth = 3

        def _find_in_directory(search_root: Path) -> Optional[Path]:
            if not search_root.is_dir():
                return None

            for filename in valid_filenames:
                direct_match = search_root / filename
                if direct_match.is_file():
                    return direct_match

            matches: list[Path] = []
            pending: list[tuple[Path, int]] = [(search_root, 0)]
            while pending:
                current, depth = pending.pop()
                if depth >= max_depth:
                    continue
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            name_lower = entry.name.lower()
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except OSError:
                                continue
                            if is_dir:
                                if name_lower not in skip_dirs:
                                    pending.append((Path(entry.path), depth + 1))
                            elif name_lower in valid_lower:
                                matches.append(Path(entry.path))
                except OSError:
                    continue

            if not matches:
                return None

            matches.sort(key=lambda p: (-p.stat().st_mtime, str(p)))
            return matches[0]

        system = platform.system()
        install_root = self._selected_install_root()
        install_family = install_root.name if install_root is not None else ""
        channel_families = (
            "GameMakerStudio2",
            "GameMakerStudio2-LTS2026",
            "GameMakerStudio2-LTS",
            "GameMakerStudio2-LTS2022",
            "GameMakerStudio2-Beta",
        )
        ordered_families: list[str] = list(
            dict.fromkeys([*([install_family] if install_family else []), *channel_families])
        )

        if system == "Windows":
            appdata_roots: list[Path] = []
            if env_appdata := os.environ.get("APPDATA"):
                appdata_roots.append(Path(env_appdata))
            appdata_roots.append(Path.home() / "AppData/Roaming")
            if username := os.getenv("USERNAME", ""):
                appdata_roots.append(Path("C:/Users") / username / "AppData/Roaming")
            base_paths = [root / family for family in ordered_families for root in dict.fromkeys(appdata_roots)]
        elif system == "Darwin":
            mac_roots = [
                Path.home() / "Library/Application Support",
                Path("/Library/Application Support"),
                Path("/Users/Shared"),
            ]
            base_paths = [root / family for family in ordered_families for root in mac_roots]
        else:  # Linux
            base_paths = [Path.home() / ".config" / family for family in ordered_families]

        seen_bases: set[str] = set()
        for base_path in base_paths:
            key = os.path.normcase(os.path.abspath(base_path))
            if key in seen_bases or not base_path.exists():
                continue
            seen_bases.add(key)

            # Check direct licence files at the base first.
            for filename in valid_filenames:
                direct = base_path / filename
                if direct.is_file():
                    return direct

            # Look for user directories (usually username_number format). With several signed-in
            # accounts, take the most recently written licence (the account GameMaker used last),
            # breaking ties by path, and say which one was chosen.
            try:
                user_dirs = sorted(d for d in base_path.iterdir() if d.is_dir() and d.name.lower() not in skip_dirs)
            except OSError:
                continue
            candidates = [found for user_dir in user_dirs if (found := _find_in_directory(user_dir))]
            if candidates:
                candidates.sort(key=lambda path: (-path.stat().st_mtime, str(path)))
                if len(candidates) > 1:
                    print(
                        f"[INFO] Found GameMaker licences for {len(candidates)} accounts under {base_path}; "
                        f"using the most recently updated one: {candidates[0]}. "
                        "Set GMS_MCP_LICENSE_FILE to choose another."
                    )
                return candidates[0]

        return None
