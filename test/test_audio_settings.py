from __future__ import annotations

from app.audio_settings import (
    audio_device_availability_view_model,
    backup_audio_settings,
    load_audio_settings,
    rollback_audio_settings,
    save_audio_settings,
)


def test_audio_settings_round_trip_is_private_and_atomic(tmp_path):
    path = tmp_path / "audio.conf"
    saved = save_audio_settings("USB Microphone", 48000, str(path))
    loaded = load_audio_settings(str(path))
    assert saved == loaded
    assert path.stat().st_mode & 0o777 == 0o600


def test_audio_settings_repairs_invalid_sample_rate(tmp_path):
    path = tmp_path / "audio.conf"
    path.write_text("[audio]\ndevice_name=Mic\nsample_rate=bad\n", encoding="utf-8")
    settings = load_audio_settings(str(path))
    assert settings.device_name == "Mic"
    assert settings.sample_rate == 44100


def test_audio_settings_backup_and_rollback(tmp_path):
    path = tmp_path / "audio.conf"
    save_audio_settings("Mic A", 44100, str(path))
    backup_audio_settings(str(path))
    save_audio_settings("Mic B", 48000, str(path), create_backup=False)
    preserved = rollback_audio_settings(str(path))
    assert load_audio_settings(str(path)).device_name == "Mic A"
    assert load_audio_settings(str(preserved)).device_name == "Mic B"


def test_audio_device_view_explains_missing_saved_device_without_mutating_it():
    devices = [
        {"name": "Laptop Mic", "is_default": True, "max_input_channels": 2}
    ]

    model = audio_device_availability_view_model("Disconnected Mic", devices)

    assert model["status"] == "fallback"
    assert model["available"] is True
    assert model["fallback_used"] is True
    assert "Laptop Mic" in model["message"]
    assert "不会自动改写" in model["message"]


def test_audio_device_view_distinguishes_configured_default_and_no_input():
    devices = [
        {"name": "USB Mic", "is_default": False, "max_input_channels": 1},
        {"name": "Laptop Mic", "is_default": True, "max_input_channels": 2},
    ]

    configured = audio_device_availability_view_model("USB Mic", devices)
    default = audio_device_availability_view_model("", devices)
    unavailable = audio_device_availability_view_model(
        "USB Mic",
        [{"error": "private backend failure"}],
    )

    assert configured["status"] == "configured"
    assert configured["fallback_used"] is False
    assert default["status"] == "system_default"
    assert "Laptop Mic" in default["message"]
    assert unavailable["status"] == "unavailable"
    assert "private backend failure" not in unavailable["message"]
