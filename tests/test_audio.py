"""Unit and integration tests for Windows WASAPI audio capture and A/V finalization."""

from __future__ import annotations

import array
import ctypes
import json
import math
import subprocess
import sys
import time
import wave
from typing import TYPE_CHECKING

import pytest

from igpu_recorder.audio import (
    _WAVEFORMATEX,
    _WAVEFORMATEXTENSIBLE,
    AudioMode,
    SegmentAudioRecorder,
    _is_float_wave_format,
    compute_software_volume_gain,
    convert_wasapi_packet_to_s16_stereo,
    probe_audio_devices,
)
from igpu_recorder.ffmpeg import FrameRate, Resolution, probe_capabilities
from igpu_recorder.finalizer import Finalizer
from igpu_recorder.session import RecordingSession, SegmentInfo, SessionSnapshot, SessionState

if TYPE_CHECKING:
    from pathlib import Path


def _write_test_wav(path: Path, duration: float, freq: float = 440.0, rate: int = 48000) -> Path:
    """Create a deterministic stereo 16-bit sine wave WAV file for FFmpeg mux testing."""
    num_frames = int(duration * rate)
    samples = array.array("h")
    for i in range(num_frames):
        val = int(math.sin(2.0 * math.pi * freq * (i / rate)) * 12000)
        samples.append(val)
        samples.append(val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return path


def _make_test_mp4(ffmpeg_path: Path, path: Path, duration: float, fps: int = 60) -> Path:
    """Create a short synthetic 1080p60 H.264 MP4 without audio."""
    cmd = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration}:size=1920x1080:rate={fps}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Failed generating test mp4: {res.stderr}"
    return path


def _probe_audio_streams(ffprobe_path: Path, media_path: Path) -> list[dict[str, object]]:
    res = subprocess.run(
        [
            str(ffprobe_path),
            "-hide_banner",
            "-print_format",
            "json",
            "-show_streams",
            "-select_streams",
            "a",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout).get("streams", [])


class TestPcmConversion:
    """Verify WASAPI raw buffer conversion to 16-bit stereo PCM."""

    def test_float32_stereo_clamping_and_scaling(self) -> None:
        raw = array.array("f", [-1.5, -1.0, 0.0, 0.5, 1.0, 1.5]).tobytes()
        pcm = convert_wasapi_packet_to_s16_stereo(
            raw, 3, channels=2, bits_per_sample=32, is_float=True
        )
        out = array.array("h")
        out.frombytes(pcm)
        assert list(out) == [-32768, -32768, 0, 16383, 32767, 32767]

    def test_float32_mono_duplicates_to_stereo(self) -> None:
        raw = array.array("f", [0.5, -0.5]).tobytes()
        pcm = convert_wasapi_packet_to_s16_stereo(
            raw, 2, channels=1, bits_per_sample=32, is_float=True
        )
        out = array.array("h")
        out.frombytes(pcm)
        assert list(out) == [16383, 16383, -16383, -16383]

    def test_silent_flag_emits_zero_bytes(self) -> None:
        pcm = convert_wasapi_packet_to_s16_stereo(
            b"\xff" * 64, 8, channels=2, bits_per_sample=32, is_float=True, is_silent=True
        )
        assert pcm == bytes(32)

    def test_pcm16_stereo_passthrough(self) -> None:
        raw = array.array("h", [100, -100, 2000, -2000]).tobytes()
        pcm = convert_wasapi_packet_to_s16_stereo(
            raw, 2, channels=2, bits_per_sample=16, is_float=False
        )
        assert pcm == raw

    def test_waveformat_struct_packing_matches_windows_mmreg_abi(self) -> None:
        # Windows mmreg.h uses #pragma pack(1): WAVEFORMATEX=18 bytes, WAVEFORMATEXTENSIBLE=40 bytes
        assert ctypes.sizeof(_WAVEFORMATEX) == 18
        assert ctypes.sizeof(_WAVEFORMATEXTENSIBLE) == 40

        # Real 40-byte Windows 48kHz stereo 32-bit IEEE float WAVEFORMATEXTENSIBLE dump
        real_win_bytes = bytes.fromhex(
            "feff020080bb000000dc0500080020001600200003000000"
            "0300000000001000800000aa00389b71"
        )
        buf = ctypes.create_string_buffer(real_win_bytes, 40)
        pwfx = ctypes.cast(buf, ctypes.POINTER(_WAVEFORMATEX))
        assert _is_float_wave_format(pwfx) is True

    def test_software_volume_gain_compensation_math(self) -> None:
        # Hardware volume devices already tap loopback pre-volume -> gain must stay 1.0
        assert (
            compute_software_volume_gain(
                has_hardware_volume=True,
                is_muted=False,
                master_volume_db=-24.0,
                master_volume_scalar=0.20,
            )
            == 1.0
        )
        # Muted or ~0% volume -> gain stays 1.0 (never amplify silence/noise floor)
        assert (
            compute_software_volume_gain(
                has_hardware_volume=False,
                is_muted=True,
                master_volume_db=-24.0,
                master_volume_scalar=0.20,
            )
            == 1.0
        )
        assert (
            compute_software_volume_gain(
                has_hardware_volume=False,
                is_muted=False,
                master_volume_db=-96.0,
                master_volume_scalar=0.0,
            )
            == 1.0
        )
        # Software volume at -21.61 dB (24% on HDMI monitor) -> ~12.04x inverse gain
        gain = compute_software_volume_gain(
            has_hardware_volume=False,
            is_muted=False,
            master_volume_db=-21.61,
            master_volume_scalar=0.24,
        )
        assert abs(gain - (10.0 ** (21.61 / 20.0))) < 1e-4

        # Extreme low volume is capped at +48 dB (~251.19x)
        capped = compute_software_volume_gain(
            has_hardware_volume=False,
            is_muted=False,
            master_volume_db=-80.0,
            master_volume_scalar=0.02,
        )
        assert abs(capped - (10.0 ** (48.0 / 20.0))) < 1e-3

    def test_float32_gain_restores_attenuated_signal_and_clamps_safely(self) -> None:
        # Simulate signal attenuated by -20 dB (0.1x) restored by 10.0x gain
        raw = array.array("f", [0.05, -0.05, 0.2, -0.2, float("nan"), 0.0]).tobytes()
        pcm = convert_wasapi_packet_to_s16_stereo(
            raw, 3, channels=2, bits_per_sample=32, is_float=True, gain=10.0
        )
        out = array.array("h")
        out.frombytes(pcm)
        assert out[0] == 16383
        assert out[1] == -16383
        assert out[2] == 32767  # safely clamped
        assert out[3] == -32768  # safely clamped
        assert out[4] == 0  # NaN -> 0
        assert out[5] == 0


class TestFinalizerWithAudio:
    """Verify Finalizer muxes single & multi-segment audio with lossless -c:v copy."""

    def test_single_segment_mux_and_dual_track_amix(self, tmp_path: Path) -> None:
        caps = probe_capabilities()
        seg_mp4 = _make_test_mp4(caps.ffmpeg_path, tmp_path / "segment_000.mp4", duration=1.0)
        sys_wav = _write_test_wav(tmp_path / "segment_000_sys.wav", duration=1.0, freq=440.0)
        mic_wav = _write_test_wav(tmp_path / "segment_000_mic.wav", duration=1.0, freq=660.0)

        seg = SegmentInfo(
            index=0,
            path=seg_mp4,
            start_time=0.0,
            end_time=1.0,
            size_bytes=seg_mp4.stat().st_size,
            is_valid=True,
            audio_paths=(sys_wav, mic_wav),
        )
        out_mp4 = tmp_path / "out_dual_audio.mp4"

        class _StubSession:
            def get_snapshot(self) -> SessionSnapshot:
                return SessionSnapshot(
                    session_id="session_audio_1",
                    state=SessionState.STOPPED,
                    resolution=Resolution.R1080P,
                    fps=FrameRate.FPS60,
                    backend=caps.verified_backends[0],
                    output_target=out_mp4,
                    temp_dir=tmp_path,
                    segments=(seg,),
                    current_segment_index=0,
                    created_at=0.0,
                    is_active=False,
                    audio_mode=AudioMode.SYSTEM_AND_MIC,
                )

            def cleanup_temp_dir(self, force: bool = False) -> None:
                _ = force

        finalizer = Finalizer(caps.ffmpeg_path, caps.ffprobe_path)
        result = finalizer.finalize_session(_StubSession())  # type: ignore[arg-type]

        assert result.has_audio is True
        assert result.output_path.exists()
        audio_streams = _probe_audio_streams(caps.ffprobe_path, result.output_path)
        assert len(audio_streams) == 1
        assert audio_streams[0]["codec_name"] == "aac"
        assert int(str(audio_streams[0]["channels"])) == 2

    def test_multi_segment_cut_resume_with_audio_duration_locked(self, tmp_path: Path) -> None:
        caps = probe_capabilities()
        seg0_mp4 = _make_test_mp4(caps.ffmpeg_path, tmp_path / "segment_000.mp4", duration=1.0)
        seg1_mp4 = _make_test_mp4(caps.ffmpeg_path, tmp_path / "segment_001.mp4", duration=1.0)
        seg0_wav = _write_test_wav(tmp_path / "segment_000_sys.wav", duration=1.0, freq=440.0)
        seg1_wav = _write_test_wav(tmp_path / "segment_001_sys.wav", duration=1.0, freq=520.0)

        segs = (
            SegmentInfo(
                index=0,
                path=seg0_mp4,
                start_time=0.0,
                end_time=1.0,
                size_bytes=seg0_mp4.stat().st_size,
                is_valid=True,
                audio_paths=(seg0_wav,),
            ),
            SegmentInfo(
                index=1,
                path=seg1_mp4,
                start_time=2.0,
                end_time=3.0,
                size_bytes=seg1_mp4.stat().st_size,
                is_valid=True,
                audio_paths=(seg1_wav,),
            ),
        )
        out_mp4 = tmp_path / "out_multi_audio.mp4"

        class _StubSession:
            def get_snapshot(self) -> SessionSnapshot:
                return SessionSnapshot(
                    session_id="session_audio_2",
                    state=SessionState.STOPPED,
                    resolution=Resolution.R1080P,
                    fps=FrameRate.FPS60,
                    backend=caps.verified_backends[0],
                    output_target=out_mp4,
                    temp_dir=tmp_path,
                    segments=segs,
                    current_segment_index=1,
                    created_at=0.0,
                    is_active=False,
                    audio_mode=AudioMode.SYSTEM,
                )

            def cleanup_temp_dir(self, force: bool = False) -> None:
                _ = force

        finalizer = Finalizer(caps.ffmpeg_path, caps.ffprobe_path)
        result = finalizer.finalize_session(_StubSession())  # type: ignore[arg-type]

        assert result.has_audio is True
        assert result.num_segments == 2
        assert abs(result.duration - 2.0) < 0.25
        audio_streams = _probe_audio_streams(caps.ffprobe_path, result.output_path)
        assert len(audio_streams) == 1
        assert audio_streams[0]["codec_name"] == "aac"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows WASAPI hardware test")
class TestWindowsWasapiLiveEndToEnd:
    """Real Windows WASAPI Loopback + 60fps QSV ddagrab Start -> CUT -> Resume -> Stop test."""

    def test_real_60fps_recording_with_wasapi_desktop_audio(self, tmp_path: Path) -> None:
        summary = probe_audio_devices()
        if not summary.has_system_audio:
            pytest.skip("No Windows Render audio endpoint available")

        caps = probe_capabilities()
        if not caps.is_recording_supported or caps.primary_backend is None:
            pytest.skip("Hardware recording backend unavailable")

        # 1. Verify standalone SegmentAudioRecorder captures valid WAV
        standalone_wav_rec = SegmentAudioRecorder(tmp_path / "solo.mp4", AudioMode.SYSTEM)
        assert standalone_wav_rec.start_primed() == 1
        standalone_wav_rec.begin_writing()
        time.sleep(0.4)
        solo_wavs = standalone_wav_rec.stop()
        assert len(solo_wavs) == 1
        assert solo_wavs[0].stat().st_size > 10000

        # 2. Full real RecordingSession (1080p60 QSV + Desktop WASAPI Loopback) with CUT + Resume
        out_mp4 = tmp_path / "live_60fps_with_audio.mp4"
        session = RecordingSession(
            ffmpeg_path=caps.ffmpeg_path,
            resolution=Resolution.R1080P,
            fps=FrameRate.FPS60,
            backend=caps.primary_backend,
            output_target=out_mp4,
            audio_mode=AudioMode.SYSTEM,
            temp_base_dir=tmp_path,
        )
        session.start()
        time.sleep(1.0)
        seg0 = session.cut()
        assert len(seg0.audio_paths) == 1
        session.resume()
        time.sleep(1.0)
        segments = session.stop()
        assert len(segments) == 2
        assert len(segments[1].audio_paths) == 1

        finalizer = Finalizer(caps.ffmpeg_path, caps.ffprobe_path)
        result = finalizer.finalize_session(session)

        assert result.has_audio is True
        assert result.output_path.exists()
        assert result.duration >= 1.5
        audio_streams = _probe_audio_streams(caps.ffprobe_path, result.output_path)
        assert len(audio_streams) == 1
        assert audio_streams[0]["codec_name"] == "aac"
        assert int(str(audio_streams[0]["sample_rate"])) == 48000
