"""chiaki-py 0.3.4 compat: the bindings moved to ``chiaki_lib``.

0.3.4 split the pybind bindings out of ``chiaki_py.lib`` into the
separate ``chiaki_lib`` package (same Settings / DiscoveryManager /
preset names), and its sticks are ±32767 where the 0.3.3 bundled
lib's were ±1023. PsClient must resolve whichever is installed —
reading ``chiaki_py.lib`` on 0.3.4 was the AttributeError that
broke connect() on 2026-12-02.

Later the same day the layout heuristic broke the other way: a
fresh bundled-lib install turned out to carry ±32767 sticks too
(its generated stub documents [-32768, 32767]), so scale-by-layout
left both sticks at ~3% deflection and the right stick never
cleared the game's camera deadzone. _axis_scale now probes the
installed binding's own docstring first.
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


class _Session32767:
    def set_left(self, x, y):
        """Set the left stick's x and y values [-32768, 32767], 0 is centered."""


class _Session1023:
    def set_left(self, x, y):
        """Set the left stick's x and y values [-1023, 1023], 0 is centered."""


def test_axis_scale_probes_binding_docstring(fake_pair):
    """Regression (2026-12-02): a bundled-lib install whose bindings
    document ±32767 must get 32767, not the layout heuristic's 1023 —
    at 1023 the right stick sat at ~3% and the camera never moved."""
    from gamepad_mcp.client.ps import PsClient

    chiaki_py, chiaki_lib = fake_pair
    client = PsClient()
    chiaki_py.lib = types.SimpleNamespace(ChiakiPySession=_Session32767)
    assert client._axis_scale(chiaki_py) == 32767
    chiaki_py.lib = types.SimpleNamespace(ChiakiPySession=_Session1023)
    assert client._axis_scale(chiaki_py) == 1023
    # The probe applies to the chiaki_lib layout too.
    del chiaki_py.lib
    chiaki_lib.ChiakiPySession = _Session1023
    assert client._axis_scale(chiaki_py) == 1023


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
