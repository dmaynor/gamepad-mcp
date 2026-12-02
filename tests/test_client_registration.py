"""Registration normalization: chiaki-ng plist shapes -> chiaki-py.

chiaki-ng (Qt) stores ``rp_key`` in its plist as raw data (bytes);
chiaki-py 0.3.4 validates ``HostRegistration.morning`` as ``str``
(0.3.3 took bytes via a HexBytes field), so the raw plist value
fails validation — the live RegistrationError of 2026-12-02.
``PsClient._registration`` must hand chiaki-py the hex string form
(the library's own serialization of these keys) while leaving
string values untouched.
"""

import plistlib
import sys
import types

import pytest


class _StrictRegistration:
    """Stand-in for chiaki-py >= 0.3.4's HostRegistration: the key
    and nickname fields must be str, exactly as pydantic enforces."""

    def __init__(self, host, target, regist_key, nickname, morning,
                 initial_login_pin="", ps5=True):
        for field, value in (("regist_key", regist_key),
                             ("nickname", nickname),
                             ("morning", morning),
                             ("initial_login_pin", initial_login_pin)):
            if not isinstance(value, str):
                raise ValueError(f"{field}: not a str ({type(value).__name__})")
        self.host = host
        self.target = target
        self.regist_key = regist_key
        self.nickname = nickname
        self.morning = morning
        self.initial_login_pin = initial_login_pin
        self.ps5 = ps5


@pytest.fixture()
def fake_chiaki_py(monkeypatch):
    module = types.ModuleType("chiaki_py")
    module.HostRegistration = _StrictRegistration
    module.find_host = lambda name, timeout=3.0: types.SimpleNamespace(
        host_addr="10.10.10.156")
    monkeypatch.setitem(sys.modules, "chiaki_py", module)
    return module


def _write_plist(tmp_path, values):
    path = tmp_path / "com.chiaki.Chiaki.plist"
    with open(path, "wb") as fh:
        plistlib.dump(values, fh)
    return path


def test_registration_normalizes_bytes_rp_key(tmp_path, fake_chiaki_py):
    from gamepad_mcp.client.ps import PsClient

    rp_key = bytes(range(16))
    path = _write_plist(tmp_path, {
        "registered_hosts.1.target": 1000100,
        "registered_hosts.1.rp_regist_key": "0123456789abcdef",
        "registered_hosts.1.server_nickname": "PS5-582",
        "registered_hosts.1.rp_key": rp_key,
    })
    reg = PsClient(plist_path=path)._registration()
    assert reg.morning == rp_key.hex()
    assert reg.regist_key == "0123456789abcdef"  # string passes through
    assert reg.nickname == "PS5-582"
    assert reg.target == 1000100
    assert reg.initial_login_pin == ""


def test_registration_normalizes_bytes_regist_key(tmp_path, fake_chiaki_py):
    from gamepad_mcp.client.ps import PsClient

    path = _write_plist(tmp_path, {
        "registered_hosts.1.target": 1000100,
        "registered_hosts.1.rp_regist_key": b"\x01\x23\x45\x67\x89\xab\xcd\xef",
        "registered_hosts.1.server_nickname": "PS5-582",
        "registered_hosts.1.rp_key": b"\x00" * 16,
    })
    reg = PsClient(plist_path=path)._registration()
    assert reg.regist_key == "0123456789abcdef"
    assert reg.morning == "00" * 16
