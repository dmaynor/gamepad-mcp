"""Verbose mode: per-tool call logging and the uvicorn log config."""

import logging

from gamepad_mcp.server import log_tool_calls, server_log_config


def test_log_tool_calls_logs_name_args_and_result(caplog):
    @log_tool_calls
    def press(button: str, hold_ms: int = 120) -> dict:
        return {"ok": True, "button": button}

    with caplog.at_level(logging.INFO, logger="gamepad_mcp.server"):
        out = press(button="cross", hold_ms=150)

    assert out == {"ok": True, "button": "cross"}
    assert "tool call: press(button='cross', hold_ms=150)" in caplog.text
    assert "tool result: press ok=True" in caplog.text


def test_log_tool_calls_reraises_and_logs_errors(caplog):
    @log_tool_calls
    def boom() -> dict:
        raise ValueError("nope")

    with caplog.at_level(logging.INFO, logger="gamepad_mcp.server"):
        try:
            boom()
        except ValueError:
            pass
        else:
            raise AssertionError("should have raised")

    assert "tool call: boom()" in caplog.text
    assert "tool error: boom" in caplog.text


def test_log_config_none_by_default():
    assert server_log_config(public=False, verbose=False) is None


def test_log_config_verbose_routes_sdk_and_package_loggers():
    config = server_log_config(public=False, verbose=True)
    assert config["disable_existing_loggers"] is False
    for name in ("mcp", "gamepad_mcp"):
        assert config["loggers"][name]["level"] == "INFO"
        assert config["loggers"][name]["handlers"] == ["default"]


def test_log_config_public_keeps_mask_filter():
    config = server_log_config(public=True, verbose=False)
    assert "public_ip" in config["filters"]
    for handler in config["handlers"].values():
        assert "public_ip" in handler["filters"]


def test_log_config_public_and_verbose_combines():
    config = server_log_config(public=True, verbose=True)
    assert "public_ip" in config["filters"]
    assert config["loggers"]["gamepad_mcp"]["level"] == "INFO"
