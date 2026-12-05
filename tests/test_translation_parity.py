"""Repo-wide key-path parity between strings.json and every translations/*.json file,
and byte equality of the files tools/sync_translations.py generates."""
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
COMPONENT_ROOT = REPO_ROOT / "custom_components/miele_lan"
SYNC_COMMAND = "virtenv/bin/python tools/sync_translations.py"

_spec = importlib.util.spec_from_file_location(
    "miele_lan_sync_translations", REPO_ROOT / "tools" / "sync_translations.py"
)
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)


def _leaf_paths(node: object, prefix: str = "") -> set[str]:
    if not isinstance(node, dict):
        return {prefix}
    paths: set[str] = set()
    for key, value in node.items():
        full = f"{prefix}.{key}" if prefix else key
        paths |= _leaf_paths(value, full)
    return paths


def _translation_files() -> dict[str, Path]:
    files = {"strings.json": COMPONENT_ROOT / "strings.json"}
    for path in sorted((COMPONENT_ROOT / "translations").glob("*.json")):
        files[f"translations/{path.name}"] = path
    return files


def test_all_translation_files_have_matching_key_paths():
    files = _translation_files()
    paths_by_file = {
        name: _leaf_paths(json.loads(path.read_text(encoding="utf-8")))
        for name, path in files.items()
    }
    all_paths: set[str] = set().union(*paths_by_file.values())

    failures = []
    for key_path in sorted(all_paths):
        present_in = [name for name, paths in paths_by_file.items() if key_path in paths]
        missing_from = [name for name in paths_by_file if name not in present_in]
        for name in missing_from:
            failures.append(
                f"{name}: missing key path '{key_path}' (present in {', '.join(present_in)})"
            )
    assert not failures, "\n" + "\n".join(failures)


def test_generated_translation_files_match_sync_script():
    en = json.loads((REPO_ROOT / sync.EN_FILE).read_text(encoding="utf-8"))
    de = json.loads((REPO_ROOT / sync.DE_FILE).read_text(encoding="utf-8"))
    try:
        expected = sync.render(en, de)
    except ValueError as err:
        pytest.fail(f"{err}\nFix the source section, then run {SYNC_COMMAND}")

    failures = [
        f"{name}: {section} is out of sync"
        for name, data in expected.items()
        if (actual := (REPO_ROOT / name).read_bytes()) != data
        for section in sync.describe_drift(actual, data)
    ]
    assert not failures, "\n" + "\n".join(failures) + f"\nRun {SYNC_COMMAND}"
