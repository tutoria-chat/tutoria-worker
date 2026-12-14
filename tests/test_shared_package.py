"""tutoria_shared cannot silently diverge between tutoria-api and tutoria-worker.

The package is canonical in tutoria-api and copied into tutoria-worker by
tutoria-api/scripts/sync_shared.py, which also writes tutoria_shared/MANIFEST.json (SHA-256 of
every file). In tutoria-api a mismatch means the package was edited without running the
script; in tutoria-worker it means the copy was edited (edit tutoria-api instead) or a sync
was not committed. Both cases: run `python scripts/sync_shared.py` in tutoria-api.

The same test file lives in tutoria-api and tutoria-worker.
"""
import hashlib
import importlib
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "tutoria_shared"
MANIFEST = PACKAGE / "MANIFEST.json"
FIX = "run `python scripts/sync_shared.py` in tutoria-api (never edit the tutoria-worker copy)"


def _files_on_disk():
    out = {}
    for path in sorted(PACKAGE.rglob("*")):
        rel = path.relative_to(PACKAGE)
        if (not path.is_file() or rel.as_posix() == "MANIFEST.json" or "__pycache__" in rel.parts
                or path.suffix in (".pyc", ".pyo") or path.name == ".DS_Store"):
            continue
        out[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


@pytest.fixture(scope="module")
def manifest():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["files"]


def test_package_matches_its_manifest(manifest):
    on_disk = _files_on_disk()
    assert sorted(on_disk) == sorted(manifest), f"files added/removed without a sync: {FIX}"
    changed = sorted(rel for rel, digest in on_disk.items() if manifest[rel] != digest)
    assert not changed, f"tutoria_shared files differ from MANIFEST.json: {changed}; {FIX}"


def test_matches_the_other_checkout_when_present(manifest):
    """Locally, with both repos side by side, the two manifests must be the same."""
    other = REPO.parent / ("tutoria-worker" if REPO.name == "tutoria-api" else "tutoria-api")
    other_manifest = other / "tutoria_shared" / "MANIFEST.json"
    if not other_manifest.exists():
        pytest.skip(f"{other.name} not checked out next to this repo")
    assert json.loads(other_manifest.read_text(encoding="utf-8"))["files"] == manifest, FIX


def test_old_import_paths_are_aliases_of_the_shared_modules(manifest):
    """app.<path> must be the shared module itself (not a second, drifting copy)."""
    for rel in manifest:
        if not rel.endswith(".py") or rel.endswith("__init__.py"):
            continue
        dotted = rel[:-3].replace("/", ".")
        shared = importlib.import_module(f"tutoria_shared.{dotted}")
        legacy = importlib.import_module(f"app.{dotted}")
        assert legacy is shared, f"app.{dotted} is not an alias of tutoria_shared.{dotted}"
