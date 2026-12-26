import sys
from pathlib import Path
import os
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"

# Ensure gms_helpers package is importable in tests.
sys.path.insert(0, str(SRC_ROOT))

# Use one tracked project fixture so strict Git-workspace discovery remains
# deterministic and test collection never depends on ignored local artifacts.
GAMEMAKER_DIR = REPO_ROOT / "cli" / "tests" / "fixtures" / "mcp-conformance"

os.environ.setdefault("PROJECT_ROOT", str(GAMEMAKER_DIR))
os.environ.setdefault("GM_PROJECT_ROOT", str(GAMEMAKER_DIR))
os.environ.setdefault("GMS_MCP_POST_MUTATION_VERIFY", "off")


@pytest.fixture(scope="session", autouse=True)
def ensure_transaction_audit_hook():
    """Install the process-wide transaction audit hook once per worker process."""
    from gms_helpers.transactions import _ensure_transaction_audit_hook

    _ensure_transaction_audit_hook()


@pytest.fixture(autouse=True, scope="session")
def private_home(tmp_path_factory):
    """Give the tests, and every process they start, an empty home folder in place of the real one."""
    home = str(tmp_path_factory.mktemp("home"))
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv("HOME", home)
        patched.setenv("USERPROFILE", home)
        yield


@pytest.fixture(autouse=True)
def no_update_check_network(monkeypatch):
    """Keep tests and the servers they spawn from contacting PyPI or GitHub."""
    monkeypatch.setenv("GMS_MCP_DISABLE_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def private_run_session_state(tmp_path_factory, monkeypatch):
    """Keep host session and lock state outside tmp_path, which many tests use as the project root."""
    from gms_helpers.run_session import RunSessionManager

    host_state = tmp_path_factory.mktemp("host-state")
    monkeypatch.setattr(RunSessionManager, "_state_root", staticmethod(lambda: host_state / "host-sessions"))
    monkeypatch.setenv("GMS_MCP_LOCK_DIR", str(host_state / "host-locks"))


@pytest.fixture(autouse=True)
def private_test_home(tmp_path_factory, monkeypatch):
    """Isolate HOME/USERPROFILE per test so parallel workers never race on user config files."""
    home_dir = tmp_path_factory.mktemp("home")
    home_str = str(home_dir)
    monkeypatch.setenv("HOME", home_str)
    monkeypatch.setenv("USERPROFILE", home_str)
    drive, tail = os.path.splitdrive(home_str)
    if drive:
        monkeypatch.setenv("HOMEDRIVE", drive)
        monkeypatch.setenv("HOMEPATH", tail)
    else:
        monkeypatch.delenv("HOMEDRIVE", raising=False)
        monkeypatch.delenv("HOMEPATH", raising=False)
    return home_dir


@pytest.fixture(autouse=True)
def restore_cwd():
    """Ensure os.chdir calls never leak across tests sharing an xdist worker."""
    original = Path.cwd()
    try:
        yield
    finally:
        try:
            os.chdir(original)
        except OSError:
            os.chdir(REPO_ROOT)


@pytest.fixture(autouse=True)
def private_installer_state(tmp_path_factory, monkeypatch):
    """Keep installer config locks and backups out of the real ~/.gms-mcp."""
    from gms_mcp.install_support import common

    state_root = tmp_path_factory.mktemp("installer-state")
    monkeypatch.setattr(common, "_installer_state_root", lambda: state_root)
    return state_root


_STANDALONE_GATE_TESTS = frozenset({"test_final_verification.py"})


def _explicitly_targets_file(config: pytest.Config, filename: str) -> bool:
    for arg in getattr(config, "args", ()):
        raw = str(arg).split("::", 1)[0]
        if Path(raw).name == filename:
            return True
    return False


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Exclude standalone verification meta-tests from default full-suite collection."""
    if collection_path.name in _STANDALONE_GATE_TESTS and not _explicitly_targets_file(config, collection_path.name):
        return True
    return None


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Stabilize parametrized test order across xdist workers regardless of PYTHONHASHSEED."""
    base_order: dict[str, int] = {}
    for item in items:
        base = item.nodeid.split("[", 1)[0]
        base_order.setdefault(base, len(base_order))
    items.sort(key=lambda item: (base_order[item.nodeid.split("[", 1)[0]], item.nodeid))
