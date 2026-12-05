"""Tests for the provisioning CLI's key generation + payload shapes.

`tools/*` is gitignored — the directory holds RE scratch work — but the CLI is
allowlisted back in, so it is present in a fresh checkout. What is not
guaranteed is its third-party imports: it needs aiohttp and pyyaml, which the
integration itself does not, so a checkout without them skips this module
rather than failing collection.
"""

import asyncio
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

prov = pytest.importorskip(
    "miele_lan_provision",
    reason="miele_lan_provision needs aiohttp + pyyaml; skip where they are absent",
)


def test_generate_keys_format() -> None:
    gid, gkey = prov.generate_keys()
    assert re.fullmatch(r"[0-9A-F]{16}", gid), gid
    assert re.fullmatch(r"[0-9A-F]{128}", gkey), gkey


def test_generate_keys_unique() -> None:
    seen = {prov.generate_keys() for _ in range(20)}
    assert len(seen) == 20  # all distinct (cryptographic randomness)


def test_redact_short() -> None:
    out = prov.redact("ABCD1234EFGH5678")
    assert "ABCD" in out and "5678" in out and "16 chars" in out
    assert "1234EFGH" not in out  # interior must be hidden


def test_redact_empty() -> None:
    assert prov.redact("") == ""


GROUP_ID = "0123456789abcdef"
GROUP_KEY = "0123456789abcdef" * 8


@pytest.mark.parametrize(
    ("group_id", "group_key"),
    [(GROUP_ID, GROUP_KEY), (GROUP_ID.upper(), GROUP_KEY.upper())],
)
def test_supplied_keys_valid_accepts_hex(group_id: str, group_key: str) -> None:
    assert prov.supplied_keys_valid(group_id, group_key)


@pytest.mark.parametrize(
    ("group_id", "group_key"),
    [
        (GROUP_ID, "O" + GROUP_KEY[1:]),
        (GROUP_ID, GROUP_KEY[:-1] + "G"),
        ("O123456789ABCDEF", GROUP_KEY),
        (GROUP_ID[:-1], GROUP_KEY),
        (GROUP_ID + "0", GROUP_KEY),
        (GROUP_ID, GROUP_KEY[:-1]),
        (GROUP_ID, GROUP_KEY + "0"),
        (GROUP_ID, GROUP_KEY[:-1] + "\n"),
    ],
)
def test_supplied_keys_valid_rejects(group_id: str, group_key: str) -> None:
    assert not prov.supplied_keys_valid(group_id, group_key)


@pytest.mark.parametrize(
    "argv",
    [
        ["commission", "--device", "192.0.2.1"],
        ["commission", "--device", "192.0.2.1", "--enable-only"],
        ["commission", "--device", "192.0.2.1", "--use-cloud-tan"],
        ["pair", "--ssid", "test", "--psk", "test"],
    ],
)
def test_invalid_supplied_key_stops_before_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, argv: list[str],
) -> None:
    # The tool catches Exception around these calls, so a raise alone could be
    # swallowed into the expected return 1; the recorded calls are what count.
    calls: list[str] = []

    def _no_network(*_args, **_kwargs):
        calls.append("session")
        raise AssertionError("network session opened for invalid keys")

    async def _no_tan(*_args, **_kwargs):
        calls.append("tan")
        raise AssertionError("cloud TAN fetched for invalid keys")

    monkeypatch.setattr(prov.aiohttp, "ClientSession", _no_network)
    monkeypatch.setattr(prov, "_fetch_cloud_tan", _no_tan)
    args = prov.build_parser().parse_args(
        [*argv, "--out", str(tmp_path / "keys.yaml"),
         "--group-id", GROUP_ID, "--group-key", "O" + GROUP_KEY[1:]],
    )
    assert asyncio.run(args.func(args)) == 1
    assert calls == []
    assert not (tmp_path / "keys.yaml").exists()


def test_verify_prints_routes_and_tech_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from custom_components.miele_lan.api import MieleLanClient
    from tests.support import FakeSession, attach_wire

    route = "000000000001"
    answers = {
        "/Devices/": b'{"000000000001": {}}',
        f"/Devices/{route}/Ident": b'{"DeviceIdentLabel": {"TechType": "H7264B"}}',
    }
    wire = FakeSession(lambda request: (200, answers[request.path]))
    real_from_hex = MieleLanClient.from_hex.__func__
    monkeypatch.setattr(
        MieleLanClient, "from_hex",
        classmethod(lambda cls, *a, **kw: attach_wire(real_from_hex(cls, *a, **kw), wire)),
    )
    keys = tmp_path / "keys.yaml"
    keys.write_text(
        "endpoints:\n  oven:\n    host: 192.0.2.1\n"
        f"    groupId: '{GROUP_ID}'\n    groupKey: '{GROUP_KEY}'\n    route: '{route}'\n"
    )
    args = prov.build_parser().parse_args(["verify", "--keys", str(keys)])

    assert asyncio.run(args.func(args)) == 0
    out = capsys.readouterr().out
    assert f"routes: ['{route}']" in out
    assert f"Ident: H7264B  route={route}" in out
    assert [r.path for r in wire.requests] == ["/Devices/", f"/Devices/{route}/Ident"]
