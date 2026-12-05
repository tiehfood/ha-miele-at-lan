"""Miele@LAN — regenerate the derived translation sections and strings.json.

The base sections of `translations/en.json` and `translations/de.json` are hand-edited.
The alias state sections listed in ALIASES and `strings.json` (a byte copy of en.json)
are generated from them; edit the base section, then run:

  python tools/sync_translations.py           # rewrite the derived sections and strings.json
  python tools/sync_translations.py --check   # write nothing, exit 1 on drift
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = "custom_components/miele_lan"
EN_FILE = f"{COMPONENT}/translations/en.json"
DE_FILE = f"{COMPONENT}/translations/de.json"
STRINGS_FILE = f"{COMPONENT}/strings.json"

COPY = "copy"
TEXTS_ONLY = "texts_only"

ALIASES: tuple[tuple[tuple[str, str], tuple[str, str], str], ...] = (
    (("sensor", "program_id_raw"), ("sensor", "program_id"), COPY),
    (("sensor", "program_phase_raw"), ("sensor", "program_phase"), COPY),
    (("sensor", "drying_step_raw"), ("sensor", "drying_step"), COPY),
    *(
        (("sensor", f"plate_{zone}_step"), ("sensor", "plate_1_step"), COPY)
        for zone in range(2, 7)
    ),
    *(
        (
            ("sensor", f"plate_{zone}_remaining_heat"),
            ("sensor", "plate_1_remaining_heat"),
            COPY,
        )
        for zone in range(2, 7)
    ),
    (("select", "program"), ("sensor", "program_id"), TEXTS_ONLY),
    (("select", "drying_step"), ("sensor", "drying_step"), TEXTS_ONLY),
    (("sensor", "program_type_raw"), ("sensor", "program_type"), TEXTS_ONLY),
)


def _dump(data: dict) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _apply_aliases(name: str, source: dict) -> dict:
    data = copy.deepcopy(source)
    entity = data["entity"]
    for (alias_domain, alias_key), (src_domain, src_key), mode in ALIASES:
        src_state = entity[src_domain][src_key]["state"]
        alias = entity[alias_domain][alias_key]
        if mode == COPY:
            alias["state"] = dict(src_state)
            continue
        for key in alias["state"]:
            if key not in src_state:
                raise ValueError(
                    f"{name}: entity.{alias_domain}.{alias_key}.state has key '{key}' "
                    f"that entity.{src_domain}.{src_key}.state lacks"
                )
            alias["state"][key] = src_state[key]
    return data


def render(en: dict, de: dict) -> dict[str, bytes]:
    en_bytes = _dump(_apply_aliases(EN_FILE, en))
    return {
        EN_FILE: en_bytes,
        DE_FILE: _dump(_apply_aliases(DE_FILE, de)),
        STRINGS_FILE: en_bytes,
    }


def _diff_paths(actual: object, expected: object, path: tuple[str, ...] = ()):
    if not (isinstance(actual, dict) and isinstance(expected, dict)):
        if actual != expected:
            yield path
        return
    if list(actual) != list(expected) and set(actual) == set(expected):
        yield path
    for key in {**actual, **expected}:
        if key not in actual or key not in expected:
            yield path + (key,)
        else:
            yield from _diff_paths(actual[key], expected[key], path + (key,))


def describe_drift(actual: bytes, expected: bytes) -> list[str]:
    try:
        parsed = json.loads(actual.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        return [f"not valid JSON ({err})"]
    sections = dict.fromkeys(
        ".".join(path[:3]) or "(root)"
        for path in _diff_paths(parsed, json.loads(expected.decode("utf-8")))
    )
    if sections:
        return list(sections)
    offset = next(
        (i for i, (a, b) in enumerate(zip(actual, expected)) if a != b),
        min(len(actual), len(expected)),
    )
    line = expected[:offset].count(b"\n") + 1
    return [f"formatting from line {line}"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="write nothing, exit 1 on drift")
    args = parser.parse_args()

    en = json.loads((ROOT / EN_FILE).read_text(encoding="utf-8"))
    de = json.loads((ROOT / DE_FILE).read_text(encoding="utf-8"))
    try:
        expected = render(en, de)
    except ValueError as err:
        print(err, file=sys.stderr)
        return 1

    drift = False
    for name, data in expected.items():
        target = ROOT / name
        actual = target.read_bytes()
        if actual == data:
            continue
        if args.check:
            drift = True
            for section in describe_drift(actual, data):
                print(f"{name}: {section} is out of sync", file=sys.stderr)
        else:
            target.write_bytes(data)
            print(f"wrote {name}")
    if drift:
        print("run: virtenv/bin/python tools/sync_translations.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
