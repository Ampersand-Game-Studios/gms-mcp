#!/usr/bin/env python3
"""
GMS Agent Auto-Setup Helper
Automatically sets up the gms command for AI agents (Cursor and other MCP-capable clients).
"""

import os
import sys
import subprocess
import platform
import shlex
import shutil
from pathlib import Path
from .exceptions import GMSError


def detect_shell():
    """Detect the current shell environment."""
    # Check if we're in PowerShell
    if os.environ.get("PSModulePath"):
        return "powershell"
    # Check for bash/zsh
    elif os.environ.get("BASH_VERSION") or os.environ.get("ZSH_VERSION"):
        return "bash"
    # Default based on platform
    elif platform.system() == "Windows":
        return "powershell"
    else:
        return "bash"


def _find_gms_on_path():
    """The gms launcher on PATH, ignoring relative entries and the current directory.

    The bare name goes to shutil.which so PATHEXT (gms.cmd, gms.exe) applies; on Python 3.11 a
    path with a directory component skips PATHEXT and never finds a Windows launcher.
    """
    cwd = Path.cwd().resolve()
    search = os.pathsep.join(
        directory
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if directory and Path(directory).is_absolute() and Path(directory).resolve() != cwd
    )
    return shutil.which("gms", path=search) if search else None


def probe_gms_command():
    """Return "ok", "missing", "broken" or "unresponsive" for the gms command on PATH."""
    executable = _find_gms_on_path()
    if not executable:
        return "missing"
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        return "unresponsive"
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return "broken"
    return "ok" if result.returncode == 0 and result.stdout.startswith("gms ") else "broken"


def test_gms_command(status=None):
    """Test if gms command is already available."""
    status = status or probe_gms_command()
    if status == "ok":
        print("[OK] gms command is already available")
        return True
    if status == "unresponsive":
        print("[WARN] gms is on PATH but did not answer `gms --version` within 5s")
    else:
        print("[ERROR] gms command not found or not working")
    return False


def _preferred_python_command() -> str:
    """Return a usable Python command/path for the current environment."""
    candidates = [sys.executable, "python3", "python"]
    for candidate in candidates:
        if not candidate:
            continue
        if Path(candidate).exists() or shutil.which(candidate):
            return candidate
    return "python"


def setup_powershell_function():
    """Set up PowerShell function for gms command."""
    # Find the gms.py script relative to this script's location
    script_dir = Path(__file__).parent
    gms_script = script_dir / "gms.py"

    if not gms_script.exists():
        print(f"[ERROR] {gms_script} not found")
        return False

    py_cmd = _preferred_python_command()
    # Create the PowerShell function (session-scoped)
    quoted_python = py_cmd.replace("'", "''")
    quoted_root = str(script_dir.parent).replace("'", "''")
    function_def = (
        f"function gms {{ $env:PYTHONPATH = '{quoted_root}'; & '{quoted_python}' -P -m gms_helpers.gms @args }}"
    )

    print("[SETUP] For agents: Use this PowerShell function definition:")
    print(f"   {function_def}")
    print("")
    print("[INFO] Agents should execute this in their PowerShell session before using gms commands.")
    print("   This creates a temporary function that works for the current session.")
    print("")

    # Test direct script execution as fallback
    print("[TEST] Testing direct script execution...")
    try:
        test_direct = subprocess.run(
            [py_cmd, "-P", "-m", "gms_helpers.gms", "--version"],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONSAFEPATH": "1", "PYTHONPATH": str(script_dir.parent)},
        )

        if test_direct.returncode == 0 and test_direct.stdout.startswith("gms "):
            print("[OK] The function definition above works")
            return True
        else:
            print("[ERROR] Direct script execution failed")
            return False

    except Exception as e:
        # Check if we're in a test environment to avoid confusing users with expected errors
        if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GMS_TEST_SUITE"):
            print(f"[EXPECTED ERROR] Error testing direct execution: {e}")
        else:
            print(f"[ERROR] Error testing direct execution: {e}")
        return False


def setup_bash_alias():
    """Set up bash/zsh alias for gms command."""
    # Find the gms.py script relative to this script's location
    script_dir = Path(__file__).parent
    gms_script = script_dir / "gms.py"

    if not gms_script.exists():
        if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GMS_TEST_SUITE"):
            print(f"[EXPECTED ERROR] {gms_script} not found")
        else:
            print(f"[ERROR] {gms_script} not found")
        return False

    py_cmd = _preferred_python_command()
    # Create the alias
    command = shlex.join(["env", f"PYTHONPATH={script_dir.parent}", py_cmd, "-P", "-m", "gms_helpers.gms"])
    alias_def = "alias gms=" + shlex.quote(command)

    print("[SETUP] Run this to define gms in your shell (add it to ~/.bashrc or ~/.zshrc to keep it):")
    print(f"   {alias_def}")
    return True


def auto_setup():
    """Set up the gms command. Returns "ready", "manual" (a snippet to run was printed) or "failed"."""
    print("GMS Agent Auto-Setup")
    print("======================")

    # First check if already set up
    status = probe_gms_command()
    if test_gms_command(status):
        return "ready"

    # A slow gms is still an installed gms: never replace it. The installer itself also refuses
    # to overwrite a launcher it did not write.
    if status != "unresponsive":
        try:
            subprocess.run(
                [sys.executable, "-P", "-m", "gms_helpers.install", "--auto"],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONSAFEPATH": "1", "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
            )
        except Exception:
            pass  # The re-check below decides; a failed install falls back to a snippet to run.

        # Re-check after attempted auto-install
        if test_gms_command():
            return "ready"

    # Detect shell and print a session function/alias for the person to run
    shell = detect_shell()
    print(f"[INFO] Detected shell: {shell}")

    printed = setup_powershell_function() if shell == "powershell" else setup_bash_alias()
    return "manual" if printed else "failed"


def main():
    """Main entry point. True only when the gms command works."""
    outcome = auto_setup()

    if outcome == "ready":
        print("\n[OK] Setup complete. gms is ready.")
        print("\nExample usage:")
        print("  gms --help")
        print("  gms asset create script my_function --parent-path 'folders/Scripts.yy'")
        print("  gms maintenance auto")
    elif outcome == "manual":
        snippet = "function" if detect_shell() == "powershell" else "alias"
        print(f"\n[WARN] gms is not installed. Run the {snippet} above, then check it with: gms --version")
    else:
        print("\n[ERROR] Setup failed. Install the package entry point: pipx install gms-mcp")

    return outcome == "ready"


if __name__ == "__main__":
    try:
        success = main()
        sys.exit(0 if success else 1)
    except GMSError as e:
        print(f"[ERROR] {e.message}")
        sys.exit(e.exit_code)
    except Exception as e:
        print(f"[ERROR] Unexpected error: {e}")
        sys.exit(1)
