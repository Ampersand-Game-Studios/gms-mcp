"""Find the programs gms-mcp starts without searching the folder it was started from.

Windows looks in the current folder before PATH and System32 when given a bare program
name, and a relative PATH entry does the same everywhere. A project checkout is often the
current folder, so a planted git.exe or taskkill.exe there would run as the user.
"""

from __future__ import annotations

import ntpath
import os
import shutil
from pathlib import Path


def windows_system_executable(name: str) -> str:
    """The absolute path of a Windows system tool (taskkill.exe, tasklist.exe) in System32."""
    root = os.environ.get("SystemRoot", "C:\\Windows")
    if not ntpath.isabs(root):
        raise OSError("SystemRoot must be absolute")
    return ntpath.join(root, "System32", name)


def which_path(candidate: Path) -> str | None:
    """``candidate`` if it is an executable file, trying PATHEXT extensions on Windows."""
    # Before Python 3.12, Windows shutil.which() skips PATHEXT when the command names a directory.
    names = [candidate]
    if os.name == "nt" and not candidate.suffix:
        extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
        names = [candidate.with_name(candidate.name + extension) for extension in extensions if extension] + names
    for name in names:
        resolved = shutil.which(str(name))
        if resolved:
            return resolved
    return None


def which_without_cwd(command: str) -> str | None:
    """Like ``shutil.which``, but only absolute PATH entries other than the current folder count."""
    if not command:
        return None
    if Path(command).is_absolute() or os.path.dirname(command):
        return which_path(Path(command).expanduser().absolute())
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory or not Path(directory).is_absolute() or Path(directory).resolve() == Path.cwd().resolve():
            continue
        resolved = which_path(Path(directory) / command)
        if resolved:
            return resolved
    return None
