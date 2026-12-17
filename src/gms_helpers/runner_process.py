"""Process launch helpers for GameMaker runner operations."""

from __future__ import annotations

import errno
import os
import platform
import subprocess
from pathlib import Path
from typing import List, Mapping


def normalize_path_for_popen() -> dict:
    """Return platform-safe keyword args for launching subprocesses."""
    process_kwargs = {}
    if platform.system() != "Windows":
        process_kwargs["start_new_session"] = True
    return process_kwargs


def build_igor_environment() -> dict[str, str]:
    """Build a bounded-concurrency environment for the GameMaker Igor runtime."""
    environment = os.environ.copy()
    raw_count = environment.get("GMS_MCP_IGOR_PROCESSOR_COUNT", "1").strip()
    try:
        processor_count = int(raw_count)
    except ValueError as exc:
        raise ValueError("GMS_MCP_IGOR_PROCESSOR_COUNT must be an integer between 1 and 256.") from exc
    if not 1 <= processor_count <= 256:
        raise ValueError("GMS_MCP_IGOR_PROCESSOR_COUNT must be an integer between 1 and 256.")
    environment["DOTNET_PROCESSOR_COUNT"] = str(processor_count)
    return environment


def build_macos_launch_guidance(launch_target: Path, error: OSError, action: str) -> str:
    """Build a remediation message for macOS launch/runtime permission issues."""
    errno_value = getattr(error, "errno", None)
    error_text = str(error).lower()
    action_name = {
        "game": "Game launch",
        "runtime": "Runtime execution",
    }.get(action, "Subprocess")

    guidance = [
        "- Verify execute permission is set on the file (`chmod +x`).",
        '- If the file was downloaded, clear quarantine metadata (`xattr -dr com.apple.quarantine "<path>"`).',
        "- Reinstall or trust the GameMaker runtime if the binary is unsigned.",
        "- Try running from an accessible folder and avoid macOS protected paths.",
    ]
    remediation = "\n".join(f"  {line}" for line in guidance)

    if errno_value in (errno.EACCES, errno.EPERM) or "permission denied" in error_text:
        return (
            f"{action_name} failed due to a macOS permission/sandbox restriction.\n"
            f"Path: {launch_target}\n"
            f"Suggested fix:\n{remediation}"
        )

    if "operation not permitted" in error_text or "sandbox" in error_text:
        return f"{action_name} was blocked by macOS sandbox rules.\nPath: {launch_target}\nRemediation:\n{remediation}"

    if "code signature" in error_text or "codesign" in error_text:
        return (
            f"{action_name} was blocked by macOS code signing enforcement.\n"
            f"Path: {launch_target}\n"
            f"Remediation:\n{remediation}"
        )

    return f"{action_name} failed for macOS with: {error}"


def start_game_process(launch_path: Path, *, cwd: Path | None = None) -> subprocess.Popen:
    """Start a game process without inheriting the caller's stdio handles."""
    try:
        process_kwargs = normalize_path_for_popen()
        process_kwargs.update(
            {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
        )
        return subprocess.Popen(
            [str(launch_path)],
            cwd=str(cwd or launch_path.parent),
            **process_kwargs,
        )
    except OSError as exc:
        if platform.system() == "Darwin":
            raise RuntimeError(build_macos_launch_guidance(launch_path, exc, "game")) from exc
        raise


def run_igor_command(
    cmd: List[str],
    *,
    cwd: Path | None = None,
    environment_overrides: Mapping[str, str] | None = None,
    output_file: Path | None = None,
) -> subprocess.Popen:
    """Start Igor for a foreground call inside the caller's process group so outer timeouts can
    terminate it, or, with ``output_file``, as a background run leading a process group of its own.

    Output is a UTF-8 text pipe (undecodable bytes replaced, never a decode error that strands Igor),
    or ``output_file`` when nobody will read the pipe, so a background run neither loses its output
    nor blocks on a full pipe. A background run outlives the call, and a later stop (perhaps from
    another process) signals its group; a group of its own keeps that stop away from the launcher.
    """
    environment = build_igor_environment()
    if environment_overrides:
        environment.update(environment_overrides)
    try:
        if output_file is not None:
            with open(output_file, "ab") as stream:
                return subprocess.Popen(
                    cmd,
                    cwd=str(cwd) if cwd is not None else None,
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    env=environment,
                    **normalize_path_for_popen(),
                )
        return subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=environment,
        )
    except OSError as exc:
        if platform.system() == "Darwin":
            igor_path = Path(cmd[0]) if cmd else Path("<unknown>")
            raise RuntimeError(build_macos_launch_guidance(igor_path, exc, "runtime")) from exc
        raise


def stop_igor_process(process: subprocess.Popen, timeout_seconds: float = 5.0) -> None:
    """Terminate an Igor process this call started; used when reading its output fails."""
    try:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=timeout_seconds)
    except (OSError, subprocess.SubprocessError):
        pass
