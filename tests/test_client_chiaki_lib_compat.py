"""chiaki-py 0.3.4 compat: the bindings moved to ``chiaki_lib``.

0.3.4 split the pybind bindings out of ``chiaki_py.lib`` into the
separate ``chiaki_lib`` package (same Settings / DiscoveryManager /
preset names), and its sticks are ±32767 where the 0.3.3 bundled
lib's were ±1023. PsClient must resolve whichever is installed —
reading ``chiaki_py.lib`` on 0.3.4 was the AttributeError that
broke connect() on 2026-12-02.
"""

import sys
import types

import pytest


@pytest.fixture()
def fake_pair(monkeypatch):
    """A 0.3.4-shaped chiaki_py (no .lib) plus a chiaki_lib module."""
    chiaki_py = types.ModuleType("chiaki_py")
    chiaki_lib = types.ModuleType("chiaki_lib")
    monkeypatch.setitem(sys.modules, "chiaki_py", chiaki_py)
    monkeypatch.setitem(sys.modules, "chiaki_lib", chiaki_lib)
    return chiaki_py, chiaki_lib


def test_native_falls_back_to_chiaki_lib(fake_pair):
    from gamepad_mcp.client.ps import PsClient

    chiaki_py, chiaki_lib = fake_pair
    assert PsClient._native(chiaki_py) is chiaki_lib


def test_native_prefers_bundled_lib(fake_pair):
    from gamepad_mcp.client.ps import PsClient

    chiaki_py, _ = fake_pair
    bundled = types.SimpleNamespace()
    chiaki_py.lib = bundled
    assert PsClient._native(chiaki_py) is bundled


def test_axis_scale_follows_library(fake_pair):
    from gamepad_mcp.client.ps import PsClient

    chiaki_py, _ = fake_pair
    client = PsClient()
    assert client._axis_scale(chiaki_py) == 32767  # chiaki_lib range
    chiaki_py.lib = types.SimpleNamespace()
    assert client._axis_scale(chiaki_py) == 1023  # 0.3.3 bundled range


def test_apply_state_honours_axis_scale():
    from gamepad_mcp.client.ps import apply_state
    from gamepad_mcp.client.state import ControllerState

    class CP:
        def __init__(self):
            self.left = None

        def __getattr__(self, name):
            if name.startswith(("press_", "release_")):
                return lambda: None
            raise AttributeError(name)

        def set_left(self, x, y):
            self.left = (x, y)

        def set_right(self, x, y):
            pass

        def set_l2(self, v):
            pass

        def set_r2(self, v):
            pass

        def send_feedback_state(self):
            pass

    cp = CP()
    apply_state(cp, ControllerState(axes={"left_y": -1.0}),
                axis_scale=32767)
    assert cp.left == (0, -32767)
