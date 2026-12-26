from __future__ import annotations
# pyright: reportAttributeAccessIssue=false

import signal
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..agent_locks import DirectoryLock
from ..gamemaker_machine_lock import GameMakerMachineLock
from ..mac_runtime import project_run_lock
from .targets import normalize_platform_target, project_runtime

_PROJECT_LEASE_TIMEOUT_SECONDS = 5.0
_FOLLOW_INTERVAL_SECONDS = 0.2
# A game ended by `gms run stop` / gm_run_stop (SIGTERM, then SIGKILL if it lingers) was stopped, not failed.
_STOP_RETURN_CODES = frozenset({-signal.SIGTERM, -getattr(signal, "SIGKILL", signal.SIGTERM)})


def _follow_game_output(
    process: Any,
    log_source: Callable[[], Any],
    hide: Callable[[str], bool],
    settle: Callable[[], Any],
) -> tuple[int, bool]:
    """Wait for the game, printing its log lines as they are written.

    ``log_source`` returns the log's current path. ``settle`` runs once the game has exited and
    may move the log (archiving it); the last lines are then read from wherever it now lives,
    continuing from the same position because the archive is a byte-for-byte copy.

    Returns the exit code and whether the log was followed (when it was not, nothing was printed).
    """
    if not isinstance(log_source(), Path):
        process.wait()
        settle()
        return process.returncode, False
    position = 0
    pending = ""

    def _drain() -> None:
        nonlocal position, pending
        log_path = log_source()
        if not isinstance(log_path, Path):
            return
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(position)
                chunk = handle.read()
                position = handle.tell()
        except OSError:
            return
        *complete, pending = (pending + chunk).split("\n")
        for line in complete:
            line = line.rstrip("\r")
            if not hide(line):
                print(line, flush=True)

    finished = threading.Event()

    def _follow() -> None:
        while not finished.wait(_FOLLOW_INTERVAL_SECONDS):
            _drain()

    follower = threading.Thread(target=_follow, daemon=True, name="gms-run-output")
    follower.start()
    try:
        process.wait()
    finally:
        finished.set()
        follower.join()
    settle()
    _drain()
    if pending and not hide(pending):
        print(pending.rstrip("\r"), flush=True)
    return process.returncode, True


class RunnerExecutionMixin:
    def run_project_direct(
        self, platform_target: Optional[str] = None, runtime_type=None, background=False, output_location="temp"
    ):
        """
        Run the project directly.

        Args:
            platform_target: Target platform (default: host OS)
            runtime_type: VM or YYC. Isolated macOS runs use the VM runner.
            background: Run in background (default: False)
            output_location: Where to output files - 'temp' (IDE-style, AppData) or 'project' (classic output folder)
        """
        platform_target = normalize_platform_target(platform_target)
        if runtime_type is None:
            self.find_project_file()
        runtime_type = project_runtime(self.project_root, platform_target, runtime_type, launch=True)
        if platform_target == "macOS":
            self.find_project_file()
            from .. import live_session, snapshot_build
            from ..runner_output import is_runner_line

            def _record_macos_run_output(
                run_label: str,
                run_id: Optional[str],
                fallback_lines: Optional[list[str]] = None,
                *,
                echo: bool = True,
            ) -> list[str]:
                run_dir = snapshot_build.runs_directory(self.project_root, run_label)
                run_log_path = run_dir / "run.log"
                lines: list[str] = []
                if run_log_path.is_file():
                    lines = snapshot_build.tail_lines(run_log_path, 200, omit=is_runner_line)
                    self.last_run_log = snapshot_build._relative(self.project_root, run_log_path)
                elif fallback_lines:
                    lines = [str(line) for line in fallback_lines]
                self.last_run_id = run_id
                self.last_run_label = run_label
                self.last_run_output = lines
                if echo:
                    for line in lines:
                        print(line)
                return lines

            def _fail(message: str) -> None:
                self._remember_failure(message)
                print(f"[ERROR] {message}")

            try:
                result = live_session.start(
                    self.project_root,
                    label="run",
                    runtime=runtime_type,
                    runtime_version=self.runtime_version,
                    connect_timeout_seconds=0.5,
                )
                run_label = str(result.get("label") or "run")
                run_id = result.get("run_id")
                if not result.get("running"):
                    if not background and result.get("status") == "GAME_EXITED":
                        lines = _record_macos_run_output(
                            run_label,
                            run_id,
                            fallback_lines=result.get("log_tail") if isinstance(result.get("log_tail"), list) else None,
                        )
                        exit_code = result.get("exit_code")
                        if exit_code == 0:
                            return True
                        detail = (
                            f"Game exited with code {exit_code}."
                            if exit_code is not None
                            else result.get("message", "Game exited during start-up.")
                        )
                        if lines:
                            detail = f"{detail} Last log line: {lines[-1]}"
                        _fail(detail)
                        return False
                    message = result.get("message", "Game did not start")
                    summary = self._report_compile_failure(result) if not result.get("ok", True) else None
                    self._remember_failure(message)
                    print(f"[ERROR] {summary or message}")
                    return result if background else False
                managed = live_session.get_session(self.project_root)
                if managed is None or managed.run_id != result.get("run_id"):
                    raise live_session.LiveSessionError("The owned game session ended before it could be returned.")
                self.game_process = managed.process
                managed_label = str(getattr(managed, "label", None) or run_label)
                if background:
                    persisted = self._session_manager.get_current_session()
                    if persisted is None or persisted.run_id != managed.run_id:
                        raise live_session.LiveSessionError("The owned game session exited during startup.")
                    self.last_run_id = persisted.run_id
                    self.last_run_label = managed_label
                    return {
                        **result,
                        "ok": True,
                        "background": True,
                        "label": managed_label,
                        "run_id": persisted.run_id,
                        "exe_path": persisted.exe_path,
                    }
                print("[RUN] Game output follows until the game window is closed or the run is stopped.")
                exit_code, followed = _follow_game_output(
                    managed.process,
                    lambda: getattr(managed, "debug_log", None),
                    lambda line: (
                        not line.strip()
                        or snapshot_build._SEPARATOR_LINE.fullmatch(line) is not None
                        or is_runner_line(line)
                    ),
                    # Natural-exit cleanup may already have released this project's lease and
                    # allowed a replacement session. Clean only our handle; this waits for a
                    # cleanup already under way, so the final read sees the archived log.
                    lambda: live_session._cleanup(managed),
                )
                _record_macos_run_output(managed_label, managed.run_id, echo=not followed)
                if exit_code in _STOP_RETURN_CODES:
                    print("[OK] Game stopped.")
                    return True
                if exit_code != 0:
                    _fail(f"Game exited with code {exit_code}")
                    return False
                print("[OK] Game closed.")
                return True
            except Exception as exc:
                _fail(str(exc))
                return {"ok": False, "background": True, "message": str(exc)} if background else False
        attempt_limit = self._infrastructure_attempt_limit()
        self.infrastructure_attempt_count = 0
        self.retried_infrastructure_failure = False
        for attempt in range(1, attempt_limit + 1):
            self.infrastructure_attempt_count = attempt
            if output_location == "temp":
                result = self._run_project_ide_temp_approach(platform_target, runtime_type, background)
            else:  # output_location == "project"
                result = self._run_project_classic_approach(platform_target, runtime_type, background)

            succeeded = result if isinstance(result, bool) else isinstance(result, dict) and result.get("ok") is True
            if succeeded or self.last_failure_retryable is not True or attempt >= attempt_limit:
                if isinstance(result, dict):
                    result.setdefault("infrastructure_attempt_count", attempt)
                    result.setdefault("retried_infrastructure_failure", self.retried_infrastructure_failure)
                return result
            self.retried_infrastructure_failure = True
            try:
                # Another project's Igor may be using the shared runtime; clear our cache only while
                # holding the machine lock, like the build that will use it.
                with GameMakerMachineLock("run-retry-reset", self.project_root):
                    self._reset_igor_transient_state()
            except OSError as exc:
                message = f"Could not clear GameMaker transient state before retry: {exc}"
                self._remember_failure(message)
                print(f"[ERROR] {message}")
                if isinstance(result, dict):
                    result["ok"] = False
                    result["message"] = message
                return result
            print(
                f"[RETRY] GameMaker runtime infrastructure abort on attempt {attempt}/{attempt_limit}; "
                "cleared transient state and retrying."
            )

        return False

    def _acquire_project_run_lease(self) -> DirectoryLock:
        """Hold this project's single game lease (the one macOS live sessions use) for the whole run."""
        session = self._session_manager.get_current_session()
        if session is not None and not session.isolated_runtime and self._session_manager.owns_process(session):
            raise RuntimeError(
                f"A game is already running for this project (PID {session.pid}). Stop it with gm_run_stop first."
            )
        lease = project_run_lock(self.project_root)
        lease.acquire(timeout_seconds=_PROJECT_LEASE_TIMEOUT_SECONDS)
        return lease

    def _hold_lease_until_exit(self, process: subprocess.Popen, lease: DirectoryLock) -> None:
        """Release a background run's lease when its process exits.

        If this process ends first, the lease stays bound to the game and is reclaimed once it exits.
        """

        def _wait() -> None:
            try:
                process.wait()
            finally:
                lease.release()

        threading.Thread(target=_wait, daemon=True, name=f"gms-run-{process.pid}").start()

    def _run_project_ide_temp_approach(self, platform_target="Windows", runtime_type="VM", background=False):
        """
        Run the project using IDE-temp approach:
        1. Package to zip in IDE temp directory
        2. Extract zip contents
        3. Run the generated game artifact from the temp location
        """
        platform_target = normalize_platform_target(platform_target)
        if platform_target == "macOS":
            return self.run_project_direct(platform_target, runtime_type, background, "temp")
        machine_lock = GameMakerMachineLock("run-start", self.project_root)
        lease: Optional[DirectoryLock] = None
        lease_owned_by_watcher = False

        try:
            lease = self._acquire_project_run_lease()
            machine_lock.acquire()
            print("[RUN] Starting game using IDE-temp approach...")
            self._clear_last_result("package/export")

            # Step 1: Build PackageZip command to compile to IDE temp directory
            print("[PACKAGE] Packaging project to IDE temp directory...")

            project_name = self.find_project_file().stem
            ide_temp_dir = self._igor_output_dir()

            target_app_zip = None
            extra_args = [f"/of={ide_temp_dir / project_name}"]
            if platform_target == "macOS":
                target_app_zip = ide_temp_dir / f"{project_name}.app.zip"
                extra_args.append(f"--tf={target_app_zip}")
            elif platform_target == "Windows":
                extra_args.append(f"--tf={ide_temp_dir / (project_name + '.zip')}")

            cmd = self._build_platform_action_command(
                "PackageZip",
                platform_target,
                runtime_type,
                extra_args=extra_args,
            )

            print(f"[CMD] Package command: {' '.join(cmd)}")

            previous_artifacts = self._artifact_fingerprints(ide_temp_dir)

            # Run packaging
            self._wait_for_igor_idle()
            process = self._run_igor_command(cmd)

            # Stream compilation output
            output_lines = self._stream_igor_output(process, "package/export")

            process.wait()

            # PackageZip might fail at the end when trying to create zip, but executable creation usually succeeds
            if process.returncode != 0:
                failure_message = self._build_stage_failure_message(
                    "package/export",
                    process.returncode,
                    output_lines,
                )
                self._remember_failure(
                    f"{failure_message} Build did not complete safely; refusing to launch an old build."
                )
                print(f"[ERROR] {self.last_failure_message}")
                return False

            if platform_target == "macOS" and target_app_zip and target_app_zip.exists():
                # Igor emits a zipped .app. Extract it so we can launch the bundle directly.
                subprocess.run(
                    ["/usr/bin/unzip", "-o", str(target_app_zip), "-d", str(ide_temp_dir)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )

            # Step 2: Find the runnable artifact from PackageZip output.
            launch_path = self._find_launch_target(ide_temp_dir, project_name, platform_target)

            if not launch_path:
                failure_message = (
                    "Package/export step failed to produce a runnable local artifact."
                    if process.returncode != 0
                    else "Launch target not found after package/export completed."
                )
                self._remember_failure(
                    failure_message,
                    retryable=self._is_retryable_igor_failure(process.returncode, output_lines),
                )
                print(f"[ERROR] {failure_message}")
                print(f"[ERROR] Launch target not found in: {ide_temp_dir}")
                print("Available files:")
                for file in sorted(ide_temp_dir.iterdir()):
                    print(f"  - {file.name}")
                return False

            safe_artifact = launch_path.resolve().is_relative_to(ide_temp_dir.resolve()) and not any(
                parent.is_symlink() for parent in launch_path.parents if parent.is_relative_to(ide_temp_dir)
            )
            if not safe_artifact or not self._artifact_is_fresh(launch_path, previous_artifacts):
                self._remember_failure("Build did not produce a fresh executable; refusing to launch an old build.")
                print(f"[ERROR] {self.last_failure_message}")
                return False

            print(f"[OK] Game packaged successfully: {launch_path}")

            # Step 3: Run the game binary directly.
            print("[RUN] Starting game...")

            self.game_process = self._start_game_process(launch_path)
            lease.bind_process(self.game_process.pid)

            print(f"[OK] Game started! PID: {self.game_process.pid}")

            # Create a persistent session so stop/status can find this process later
            session = self._session_manager.create_session(
                pid=self.game_process.pid,
                exe_path=str(launch_path),
                platform_target=platform_target,
                runtime_type=runtime_type,
            )
            machine_lock.release()

            if background:
                self._hold_lease_until_exit(self.game_process, lease)
                lease_owned_by_watcher = True
                # Background mode: return immediately without waiting
                print("[OK] Game running in background mode.")
                print(f"   Session ID: {session.run_id}")
                print("   Use gm_run_status to check if game is running.")
                print("   Use gm_run_stop to stop the game.")
                return {
                    "ok": True,
                    "background": True,
                    "pid": self.game_process.pid,
                    "run_id": session.run_id,
                    "exe_path": str(launch_path),
                    "message": f"Game started in background (PID: {self.game_process.pid})",
                }

            # Foreground mode: wait for game to finish
            print("   Game is running...")
            print("   Close the game window to return to console.")

            self.game_process.wait()

            # Clean up session after game exits
            stopped = self._session_manager.consume_stop_request(session.run_id)
            self._session_manager.clear_session(session.run_id)

            if stopped:
                print("[OK] Game stopped.")
                return True
            if self.game_process.returncode == 0:
                print("[OK] Game finished successfully!")
                return True
            self._remember_failure(
                f"The game exited with code {self.game_process.returncode}. A crash (or an error dialog closed "
                "with Abort) ends a game this way, and so does ending it outside gms-mcp, such as with Task "
                "Manager or taskkill. Stop a run with gm_run_stop or `gms run stop` to have it reported as stopped."
            )
            print(f"[ERROR] {self.last_failure_message}")
            return False

        except Exception as e:
            self._remember_failure(str(e))
            print(f"[ERROR] Error running project: {e}")
            return False
        finally:
            machine_lock.release()
            if lease is not None and not lease_owned_by_watcher:
                lease.release()

    def _run_project_classic_approach(self, platform_target="Windows", runtime_type="VM", background=False):
        """Run non-macOS targets through Igor; macOS uses the owned runtime engine."""
        platform_target = normalize_platform_target(platform_target)
        if platform_target == "macOS":
            return self.run_project_direct(platform_target, runtime_type, background, "project")
        machine_lock = GameMakerMachineLock("run-start", self.project_root)
        lease: Optional[DirectoryLock] = None
        lease_owned_by_watcher = False
        try:
            lease = self._acquire_project_run_lease()
            machine_lock.acquire()
            self._clear_last_result("local run")
            self._wait_for_igor_idle()
            cmd = self._build_platform_action_command("Run", platform_target, runtime_type)
            project_file = self.find_project_file()
            # Nobody reads a background run's pipe, so its Igor output goes to the session log instead.
            log_file = self._session_manager.new_log_path() if background else None
            self.game_process = self._run_igor_command(cmd, output_file=log_file)
            lease.bind_process(self.game_process.pid)
            session = self._session_manager.create_session(
                pid=self.game_process.pid,
                exe_path=str(project_file),
                platform_target=platform_target,
                runtime_type=runtime_type,
                log_file=str(log_file) if log_file else None,
            )
            machine_lock.release()
            if background:
                self._hold_lease_until_exit(self.game_process, lease)
                lease_owned_by_watcher = True
                return {
                    "ok": True,
                    "background": True,
                    "pid": self.game_process.pid,
                    "run_id": session.run_id,
                    "log_file": str(log_file),
                    "message": f"Game started in background (PID: {self.game_process.pid}); Igor output: {log_file}",
                }
            output_lines = self._stream_igor_output(self.game_process, "local run")
            self.game_process.wait()
            stopped = self._session_manager.consume_stop_request(session.run_id)
            self._session_manager.clear_session(session.run_id)
            if stopped or self.game_process.returncode == 0:
                return True
            failure_message = self._build_stage_failure_message("local run", self.game_process.returncode, output_lines)
            self._remember_failure(
                failure_message, retryable=self._is_retryable_igor_failure(self.game_process.returncode, output_lines)
            )
            return False
        except Exception as exc:
            self._remember_failure(str(exc))
            return False
        finally:
            machine_lock.release()
            if lease is not None and not lease_owned_by_watcher:
                lease.release()

    def stop_game(self) -> Dict[str, Any]:
        """
        Stop the running game.

        Uses the session manager to find and stop the game process,
        even if this is a new GameMakerRunner instance.

        Returns:
            Dict with result of stop operation
        """
        session = self._session_manager.get_current_session()
        if session and session.isolated_runtime:
            from .. import live_session

            result = live_session.stop(self.project_root)
            self.game_process = None
            return result
        if (
            session
            and session.platform_target == "macOS"
            and session.log_file
            and session.exe_path.endswith("game.ios")
        ):
            result = self._stop_macos_run_session(session)
        else:
            # First, try to use the session manager (works across instances)
            result = self._session_manager.stop_game()

        # Also clean up our local reference if we have one
        if self.game_process is not None:
            try:
                if self.game_process.poll() is None:
                    self.game_process.terminate()
                    try:
                        self.game_process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.game_process.kill()
            except Exception:
                pass
            self.game_process = None

        return result

    def is_game_running(self) -> bool:
        """
        Check if game is currently running.

        Uses the session manager to check, even if this is a new
        GameMakerRunner instance.

        Returns:
            True if game is running, False otherwise
        """
        status = self._session_manager.get_session_status()
        return status.get("running", False)

    def get_game_status(self) -> Dict[str, Any]:
        """
        Get detailed status of the running game.

        Returns:
            Dict with session info and running status
        """
        if (self.project_root / "gamemaker").is_dir():
            self.find_project_file()
        return self._session_manager.get_session_status()
