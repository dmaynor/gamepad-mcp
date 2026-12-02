"""PlayStation client over chiaki-py (the libchiaki bindings).

M1 (2026-11-21, BUILDLOG-M1) proved connect + decoded frames from
our own code on the mini. M2 adds the rest of the contract:

- ``send_state`` drives libchiaki's controller-state path natively
  (PRD §4.3): per-button press/release calls, stick axes scaled to
  the installed build's own range (probed at connect — ±1023 on the
  0.3.3-era bundled lib, ±32767 on current builds), triggers to 0..255, then
  ``send_feedback_state()`` flushes the accumulated state to the
  console. Every call returns an InputAck with send/ack timestamps
  and emits a MoveLogger record — on failure it emits a FAILED
  record and raises a typed error (PRD §4.4: no silent inputs).
- ``wake`` sends the discovery wakeup packet and polls until the
  console reports Ready (PRD §4.1).
- ``connect`` requests 1080p60 on both the library's local and
  remote profile presets (defect D4: this connection is governed
  by the *remote* profile — sessions negotiated its 720p default
  while only the already-1080p local preset was being set), and
  ``negotiated_profile()`` reports what the console actually agreed
  to — the verified number, not the request.
- ``grab_frame`` reads the newest frame from a per-session pump
  thread that owns ONE persistent ``session.frames()`` iterator.
  Both simpler paths are proven dead ends (defect D1): a fresh
  iterator per grab wedged the frame event after ~2 grabs at pump
  cadence, and polling ``frame_handler.get_frame()`` with no
  subscription starved after the first buffered frame.

Axis convention (verified live in the M2 rehearsal, BUILDLOG-M2):
ControllerState axes are libchiaki's — -1.0 is stick fully up/left,
+1.0 fully down/right; in-game, left_y = -1.0 walks forward.

Registration values are credentials: they are read from the plist on
the host, held in memory, and never logged or printed.
"""

from __future__ import annotations

import plistlib
import threading
import time
from pathlib import Path
from typing import Optional

from .base import RemotePlayClient
from .errors import (
    ClientError,
    ConsoleAsleepError,
    ConsoleUnreachableError,
    FrameGrabError,
    InputChannelError,
    RegistrationError,
    SessionDownError,
)
from .state import ControllerState, FrameResult, InputAck, InputLogRecord

DEFAULT_PLIST = Path.home() / "Library/Preferences/com.chiaki.Chiaki.plist"

_AXIS_SCALE = 1023  # stick range of the 0.3.3-era bundled lib; PsClient
# probes the installed build's bindings for its real range at connect.
_TRIGGER_SCALE = 255

# ControllerState button name -> (press method, release method) on the
# pybind session. dpad names map to the library's directional calls.
_BUTTON_METHODS = {
    "cross": ("press_cross", "release_cross"),
    "circle": ("press_circle", "release_circle"),
    "square": ("press_square", "release_square"),
    "triangle": ("press_triangle", "release_triangle"),
    "l1": ("press_l1", "release_l1"),
    "r1": ("press_r1", "release_r1"),
    "l3": ("press_l3", "release_l3"),
    "r3": ("press_r3", "release_r3"),
    "dpad_up": ("press_up", "release_up"),
    "dpad_down": ("press_down", "release_down"),
    "dpad_left": ("press_left", "release_left"),
    "dpad_right": ("press_right", "release_right"),
    "ps": ("press_ps", "release_ps"),
    "touchpad": ("press_touchpad", "release_touchpad"),
    "create": ("press_create", "release_create"),
    "options": ("press_options", "release_options"),
    # l2/r2 have no press/release calls in libchiaki — they are the
    # analog triggers (set_l2/set_r2), handled in apply_state.
}


def apply_state(cp, state: ControllerState, axis_scale: int = _AXIS_SCALE) -> None:
    """Push one complete ControllerState into a ChiakiPySession.

    Pure function of (cp, state) so tests can drive it with a
    recording fake. Applies every field — buttons are pressed or
    released to match the state exactly, sticks and triggers are set
    absolutely — then flushes with send_feedback_state(). Any library
    exception propagates to the caller.

    ``axis_scale`` is the library's stick range: ±1023 for the
    chiaki-py <= 0.3.3 bundled lib (verified live, M2 rehearsal),
    ±32767 for chiaki-lib >= 0.1.2 and for current bundled builds
    (their set_left/set_right stubs document [-32768, 32767]).
    PsClient probes the installed build's own binding docstring at
    connect; the package layout alone no longer distinguishes the
    ranges (see _axis_scale).
    """
    for name, (press, release) in _BUTTON_METHODS.items():
        getattr(cp, press if name in state.buttons else release)()
    cp.set_left(
        round(state.axes.get("left_x", 0.0) * axis_scale),
        round(state.axes.get("left_y", 0.0) * axis_scale),
    )
    cp.set_right(
        round(state.axes.get("right_x", 0.0) * axis_scale),
        round(state.axes.get("right_y", 0.0) * axis_scale),
    )
    # Analog triggers win; a bare l2/r2 button means fully pressed.
    l2 = state.triggers.get("l2", 1.0 if "l2" in state.buttons else 0.0)
    r2 = state.triggers.get("r2", 1.0 if "r2" in state.buttons else 0.0)
    cp.set_l2(round(l2 * _TRIGGER_SCALE))
    cp.set_r2(round(r2 * _TRIGGER_SCALE))
    cp.send_feedback_state()


def _state_dict(state: ControllerState) -> dict:
    return {
        "buttons": sorted(state.buttons),
        "axes": dict(state.axes),
        "triggers": dict(state.triggers),
    }


class PsClient(RemotePlayClient):
    name = "ps-chiaki-py"
    console = "ps5"

    def __init__(
        self,
        host_name: str = "PS5-582",
        plist_path: Path = DEFAULT_PLIST,
        host_index: int = 1,
    ):
        super().__init__()
        self.host_name = host_name
        self.plist_path = Path(plist_path)
        self.host_index = host_index
        self._session = None
        self._active_axis_scale = _AXIS_SCALE
        # Frame pump state (see grab_frame): one thread per session
        # owns the frames() iterator and keeps the newest frame in
        # this slot; _frame_error records why the pump died, if it did.
        self._frame_cond = threading.Condition()
        self._latest_frame: Optional[tuple] = None  # (array, time.time())
        self._frame_error: Optional[str] = None
        self._frame_stop = threading.Event()
        self._frame_thread: Optional[threading.Thread] = None

    # -- internals ------------------------------------------------------
    @staticmethod
    def _lib():
        try:
            import chiaki_py
        except ImportError as exc:
            raise SessionDownError(
                "chiaki_py is not installed (TestPyPI: chiaki-py)"
            ) from exc
        return chiaki_py

    @staticmethod
    def _native(chiaki_py):
        """The low-level bindings module for the installed chiaki-py.

        chiaki-py <= 0.3.3 bundles them as ``chiaki_py.lib``; 0.3.4
        split them into the separate ``chiaki_lib`` package (its
        Settings / DiscoveryManager / preset enums keep the same
        names and methods). Reading ``chiaki_py.lib`` on 0.3.4 is
        the AttributeError that broke connect() on 2026-12-02.
        """
        lib = getattr(chiaki_py, "lib", None)
        if lib is not None:
            return lib
        try:
            import chiaki_lib
        except ImportError as exc:
            raise SessionDownError(
                "chiaki_lib is not installed (chiaki-py 0.3.4 needs it)"
            ) from exc
        return chiaki_lib

    def _axis_scale(self, chiaki_py) -> int:
        # The stick range lives in the installed build's own binding
        # docstring (litgen copies the C++ header comment): ±1023 on
        # the 0.3.3-era bundled lib, ±32767 on chiaki_lib AND on
        # current bundled builds. The package layout stopped being a
        # reliable tell on 2026-12-02: a fresh bundled-lib install
        # whose stub documents [-32768, 32767] got 1023 from the
        # layout heuristic, so every stick sat at ~3% deflection —
        # the left stick barely crept and the right stick never
        # cleared Cyberpunk's camera deadzone. Probe the docstring;
        # fall back to the layout heuristic when it says nothing
        # (test fakes, hypothetical future builds). Neutral is 0 at
        # either scale.
        doc = ""
        try:
            session_cls = getattr(self._native(chiaki_py), "ChiakiPySession", None)
            doc = getattr(getattr(session_cls, "set_left", None), "__doc__", "") or ""
        except Exception:
            doc = ""
        if "32767" in doc:
            return 32767
        if "1023" in doc:
            return _AXIS_SCALE
        return _AXIS_SCALE if getattr(chiaki_py, "lib", None) is not None else 32767

    def _plist(self) -> dict:
        if not self.plist_path.exists():
            raise RegistrationError(f"no chiaki settings at {self.plist_path}")
        with open(self.plist_path, "rb") as fh:
            return plistlib.load(fh)

    def _plist_get(self, pl: dict, key: str):
        return pl.get(f"registered_hosts.{self.host_index}." + key)

    @staticmethod
    def _key_str(value):
        """Normalize a stored key value to chiaki-py's string form.

        chiaki-ng's plist stores both keys as raw data (bytes) — Qt
        writes QByteArray values as plist data. chiaki-py 0.3.3
        accepted that for ``morning`` via a HexBytes field, but
        0.3.4 validates ``morning``/``regist_key`` as plain ``str``
        and rejects bytes with a ValidationError (the live
        RegistrationError of 2026-12-02).

        The two keys store DIFFERENTLY, proven on the wire
        2026-12-02: ``rp_regist_key``'s bytes are the ASCII text of
        the key itself (a digit string) — hex-encoding them
        double-encoded the key, and the console answered the
        session init ``403 Forbidden`` with RP-Application-Reason
        80108b26. ASCII-hex bytes therefore pass through as their
        decoded text. ``rp_key`` (morning) is true binary (16 raw
        bytes), which hex-encodes — hex is the library's own string
        representation of it (0.3.3's serializer emitted
        ``bytes.hex()``). Strings pass through unchanged, and None
        passes through so a missing value still fails as the same
        typed RegistrationError.
        """
        if isinstance(value, (bytes, bytearray)):
            raw = bytes(value)
            try:
                text = raw.decode("ascii")
            except UnicodeDecodeError:
                text = ""
            if text and all(c in "0123456789abcdefABCDEF" for c in text):
                return text
            return raw.hex()
        if isinstance(value, (list, tuple)):
            return bytes(value).hex()
        return value

    @staticmethod
    def _regist_key_str(value):
        """Normalize the stored ``rp_regist_key`` to its text form.

        The regist key is a short ASCII string (8 chars on this
        console's registration) — libchiaki's regist response yields
        it as text, and session init hex-encodes that text into the
        RP-Registkey header (chiaki-ng's accepted init, captured
        2026-12-02, carries exactly hex of the 8-char text).
        chiaki-ng's plist, however, stores a fixed 16-byte field:
        the ASCII key followed by 8 non-ASCII bytes (measured
        2026-12-02: byte classes dddddhddxxxxxxxx). Hex-encoding
        the whole field — or passing it whole — sends a key the
        console rejects (403, RP-Application-Reason 80108b26).

        So: bytes contribute their leading printable-ASCII run;
        strings pass through; anything else falls back to the
        generic _key_str normalization.
        """
        if isinstance(value, (bytes, bytearray)):
            head = bytearray()
            for b in bytes(value):
                if 0x20 <= b <= 0x7E:
                    head.append(b)
                else:
                    break
            if head:
                return head.decode("ascii")
            return PsClient._key_str(value)
        return PsClient._key_str(value)

    @staticmethod
    def _pin_str(value):
        if not value:
            return ""
        return value if isinstance(value, str) else str(value)

    def _registration(self):
        pl = self._plist()  # missing material is a RegistrationError first
        chiaki_py = self._lib()
        get = lambda k: self._plist_get(pl, k)  # noqa: E731
        disc = chiaki_py.find_host(self.host_name, timeout=3.0)
        if disc is None:
            raise ConsoleUnreachableError(
                f"{self.host_name} not answering discovery on the LAN"
            )
        nickname = get("server_nickname")
        if isinstance(nickname, (bytes, bytearray)):
            nickname = bytes(nickname).decode("utf-8", "replace")
        try:
            return chiaki_py.HostRegistration(
                host=disc.host_addr,
                target=get("target"),
                regist_key=self._regist_key_str(get("rp_regist_key")),
                nickname=nickname,
                morning=self._key_str(get("rp_key")),
                initial_login_pin=self._pin_str(get("console_pin")),
                ps5=True,
            )
        except Exception as exc:
            raise RegistrationError(
                f"stored registration did not validate ({type(exc).__name__})"
            ) from exc

    # -- session --------------------------------------------------------
    def wake(self, timeout: float = 30.0) -> None:
        """Wake the console from rest mode (PRD §4.1).

        Sends the libchiaki discovery wakeup packet (registered host
        address + the stored regist key, which never leaves the host),
        then polls discovery until the console reports Ready. Raises
        ConsoleUnreachableError if it never answers, ConsoleAsleepError
        if it answers but does not wake within ``timeout``.
        """
        chiaki_py = self._lib()
        disc = chiaki_py.find_host(self.host_name, timeout=3.0)
        if disc is None:
            raise ConsoleUnreachableError(
                f"{self.host_name} not answering discovery on the LAN"
            )
        if self._is_ready(disc):
            return
        pl = self._plist()
        regist_key = self._regist_key_str(self._plist_get(pl, "rp_regist_key"))
        if not regist_key:
            raise RegistrationError("no stored regist key to wake with")
        manager = self._native(chiaki_py).DiscoveryManager()
        try:
            manager.send_wakeup(disc.host_addr, regist_key, True)
        except Exception as exc:
            raise ConsoleAsleepError(
                f"wakeup packet failed ({type(exc).__name__}): {exc}"
            ) from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(1.0)
            disc = chiaki_py.find_host(self.host_name, timeout=2.0)
            if disc is not None and self._is_ready(disc):
                return
        raise ConsoleAsleepError(
            f"{self.host_name} did not report Ready within {timeout:.0f} s of wakeup"
        )

    @staticmethod
    def _is_ready(disc) -> bool:
        state = getattr(disc, "state", "")
        name = getattr(state, "name", None)  # enum form (chiaki_lib)
        if name:
            return name in ("Ready", "Running")
        return "Ready" in str(state) or "Running" in str(state)

    def connect(self) -> None:
        chiaki_py = self._lib()
        lib = self._native(chiaki_py)
        reg = self._registration()
        settings = lib.Settings()
        # D4 (BUILDLOG-M2R/M2F): the library governs this connection
        # with its REMOTE video profile — every session negotiated
        # the remote default (1280x720@60, bitrate 10000, verified
        # against Settings.get_video_profile_remote_ps5()) while the
        # code set only the local preset, which already defaults to
        # 1080p and changed nothing. Set both presets so the request
        # is identical whichever the library applies;
        # negotiated_profile() remains the truth about the answer.
        settings.set_resolution_local_ps5(
            lib.VideoResolutionPreset.Resolution1080p
        )
        settings.set_resolution_remote_ps5(
            lib.VideoResolutionPreset.Resolution1080p
        )
        settings.set_fpslocal_ps5(lib.VideoFPSPreset.FPS60)
        settings.set_fpsremote_ps5(lib.VideoFPSPreset.FPS60)
        session = chiaki_py.Session(reg, settings=settings)
        try:
            session.connect()
        except Exception as exc:
            raise SessionDownError(
                f"session connect failed ({type(exc).__name__}): {exc}"
            ) from exc
        self._session = session
        self._active_axis_scale = self._axis_scale(chiaki_py)
        self._start_frame_pump()

    def disconnect(self) -> None:
        self._frame_stop.set()
        if self._session is not None:
            try:
                # Dead-man rule (PRD §6): release everything before the
                # session goes down, best effort — a dying session must
                # not leave a button held on the console.
                try:
                    apply_state(self._session.cp_session, ControllerState.neutral())
                except Exception:
                    pass
                self._session.disconnect()
            finally:
                self._session = None

    @property
    def connected(self) -> bool:
        return self._session is not None and bool(self._session.is_active)

    def negotiated_profile(self) -> Optional[dict]:
        """The video profile the console actually negotiated.

        This reading is the record, never the request (D4): through
        the M2 rehearsal it reported 1280x720@60/bitrate 10000 —
        the library's remote-profile default — while connect() was
        requesting 1080p on the local preset only. If a future
        reading disagrees with the request in connect(), the
        disagreement is reported, not smoothed over.
        """
        if self._session is None:
            return None
        try:
            vp = self._session.cp_session.get_video_profile()
        except Exception:
            return None
        return {
            "width": vp.width,
            "height": vp.height,
            "max_fps": vp.max_fps,
            "bitrate": vp.bitrate,
            "codec": str(vp.codec),
        }

    # -- frames -----------------------------------------------------------
    def _start_frame_pump(self) -> None:
        """(Re)start the per-session frame pump on the current session."""
        with self._frame_cond:
            self._latest_frame = None
            self._frame_error = None
        self._frame_stop.clear()
        self._frame_thread = threading.Thread(
            target=self._pump_frames, name="ps-frame-pump", daemon=True
        )
        self._frame_thread.start()

    def _pump_frames(self) -> None:
        """Own the session's ONE persistent frames() iterator.

        Every decoded frame lands in the slot with its arrival time.
        If the iterator ends or raises, the cause is recorded in
        _frame_error and grab_frame callers raise it typed — the
        pump dying is a disclosed state, never a silent freeze.
        """
        session = self._session
        try:
            for frame in session.frames():
                if self._frame_stop.is_set():
                    break
                with self._frame_cond:
                    self._latest_frame = (frame, time.time())
                    self._frame_cond.notify_all()
        except Exception as exc:
            with self._frame_cond:
                self._frame_error = f"{type(exc).__name__}: {exc}"
                self._frame_cond.notify_all()

    def grab_frame(self, path: str, timeout: float = 2.0) -> FrameResult:
        """Capture the newest decoded frame, waiting at most ``timeout``.

        Reads the pump thread's slot: returns the newest frame if it
        is no older than ``timeout``, waits for a fresher one until
        the deadline, then raises FrameGrabError. ``captured_ts`` is
        when the frame arrived from the decoder, not when it was
        read out — frame timestamps stay honest for latency work.

        Why a pump thread owns a persistent iterator (defect D1,
        BUILDLOG-M2R/M2F — both simpler paths died live):
        - ``next(iter(session.frames()))`` per grab (the original):
          a fresh event subscription per call, waited on with no
          timeout. At the panel's 0.2 s cadence the frame event
          stopped arriving after ~2 grabs and the wait blocked
          forever — no exception, a frozen frame served as live.
        - Polling ``frame_handler.get_frame()`` with no subscription
          (the first fix attempt): the handler delivered its one
          buffered frame, then None forever — frames only flow
          while the event machinery is engaged by an iterator.
        The persistent iterator is the library's intended path; the
        slot makes the caller's wait bounded whatever it does.
        """
        self._require_connected()
        deadline = time.monotonic() + timeout
        frame = None
        captured_ts = 0.0
        with self._frame_cond:
            while True:
                latest = self._latest_frame
                if latest is not None and time.time() - latest[1] <= timeout:
                    frame, captured_ts = latest
                    break
                if self._frame_error is not None:
                    raise FrameGrabError(
                        f"frame source failed: {self._frame_error}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FrameGrabError(
                        f"no decoded frame within {timeout:.1f} s"
                    )
                self._frame_cond.wait(timeout=min(remaining, 0.25))
        try:
            from PIL import Image
        except ImportError as exc:
            raise FrameGrabError("Pillow is required to save frames") from exc
        img = Image.fromarray(frame)
        img.save(path)
        return FrameResult(
            path=path, captured_ts=captured_ts, width=img.width, height=img.height
        )

    # -- input --------------------------------------------------------------
    def send_state(self, state: ControllerState, why: str = "") -> InputAck:
        sent = time.monotonic()
        try:
            self._require_connected()
            cp = self._session.cp_session
            if not cp.is_connected():
                raise SessionDownError("session reports not connected")
            apply_state(cp, state, axis_scale=self._active_axis_scale)
        except ClientError as exc:
            self._emit_failed(state, why, exc)
            raise
        except Exception as exc:
            error = InputChannelError(
                f"controller state hand-off failed ({type(exc).__name__}): {exc}"
            )
            self._emit_failed(state, why, error)
            raise error from exc
        ack = InputAck(sent_ts=sent, ack_ts=time.monotonic(), ok=True)
        self._emit(
            InputLogRecord.now(
                input={"tool": "send_state", "state": _state_dict(state)},
                why=why,
                result="state handed to libchiaki session",
                ack=ack,
            )
        )
        return ack

    def _emit_failed(self, state: ControllerState, why: str, exc: Exception) -> None:
        self._emit(
            InputLogRecord.now(
                input={"tool": "send_state", "state": _state_dict(state)},
                why=why,
                result=f"FAILED: {type(exc).__name__}: {exc}",
                outcome="failed",
            )
        )
