"""Native Windows WASAPI audio capture (Desktop Loopback & Microphone).

Uses Windows Core Audio (ole32 / MMDeviceEnumerator / IAudioClient / IAudioCaptureClient)
directly through Python's built-in `ctypes` with ZERO third-party dependencies.

Key reliability features:
- Captures Windows system/desktop audio natively via `AUDCLNT_STREAMFLAGS_LOOPBACK`
  on any output device (HDMI, Display Audio, Speakers, Headphones, Bluetooth) without
  requiring Stereo Mix or virtual audio drivers.
- Runs an OBS-style silent keep-alive `IAudioRenderClient` on the loopback device so
  Windows continuously ticks hardware audio packets even during desktop silence, backed
  by a monotonic wall-clock silence filler for guaranteed A/V synchronization.
- Supports `start_primed()` -> `begin_writing()` two-phase start so audio writing begins
  at the exact millisecond FFmpeg captures its first video frame.
"""

from __future__ import annotations

import array
import contextlib
import ctypes
import ctypes.wintypes as wt
import enum
import math
import sys
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from igpu_recorder.logging import get_logger

if TYPE_CHECKING:
    from pathlib import Path

logger = get_logger("audio")

# Windows Core Audio / COM constants
COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17
E_RENDER = 0
E_CAPTURE = 1
E_CONSOLE = 0
STGM_READ = 0
VT_LPWSTR = 31

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002

# IAudioEndpointVolume::QueryHardwareSupport flags
ENDPOINT_HARDWARE_SUPPORT_VOLUME = 0x00000001

# Cap automatic software master-volume compensation at +48 dB (~251x, down to ~3% slider)
# so tiny driver dither/noise near 1% volume is never amplified excessively.
MAX_SOFTWARE_VOLUME_COMPENSATION_DB = 48.0

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

# 100-nanosecond units (1 second = 10_000_000)
REFTIMES_PER_SEC = 10_000_000


class AudioMode(enum.Enum):
    """Supported audio recording modes."""

    NONE = "none"
    SYSTEM = "system"
    MICROPHONE = "mic"
    SYSTEM_AND_MIC = "both"

    @property
    def label(self) -> str:
        """Human-readable label for UI display."""
        match self:
            case AudioMode.NONE:
                return "Off (Video Only)"
            case AudioMode.SYSTEM:
                return "Desktop Audio"
            case AudioMode.MICROPHONE:
                return "Microphone"
            case AudioMode.SYSTEM_AND_MIC:
                return "Desktop + Mic"


@dataclass(frozen=True)
class AudioDeviceSummary:
    """Summary of available default Windows WASAPI audio endpoints."""

    has_system_audio: bool
    system_device_name: str | None
    has_microphone: bool
    microphone_device_name: str | None
    system_uses_software_volume: bool = False


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, guid_str: str | None = None) -> None:
        if guid_str:
            u = uuid.UUID(guid_str)
            super().__init__(
                u.time_low,
                u.time_mid,
                u.time_hi_version,
                (ctypes.c_ubyte * 8)(*u.bytes[8:]),
            )
        else:
            super().__init__()

    def to_uuid_str(self) -> str:
        raw = (
            self.Data1.to_bytes(4, "big")
            + self.Data2.to_bytes(2, "big")
            + self.Data3.to_bytes(2, "big")
            + bytes(self.Data4)
        )
        return str(uuid.UUID(bytes=raw)).lower()


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", wt.DWORD),
    ]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wt.WORD),
        ("wReserved1", wt.WORD),
        ("wReserved2", wt.WORD),
        ("wReserved3", wt.WORD),
        ("pwszVal", ctypes.c_wchar_p),
        ("padding", ctypes.c_void_p),
    ]


class _WAVEFORMATEX(ctypes.Structure):
    # Windows mmreg.h defines WAVEFORMATEX with #pragma pack(1) -> strictly 18 bytes!
    # Without _pack_ = 1, ctypes pads it to 20 bytes and corrupts WAVEFORMATEXTENSIBLE.SubFormat.
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEFORMATEXTENSIBLE(ctypes.Structure):
    # Strictly 40 bytes in Windows mmreg.h (#pragma pack(1))
    _pack_ = 1
    _fields_ = [
        ("Format", _WAVEFORMATEX),
        ("wValidBitsPerSample", wt.WORD),
        ("dwChannelMask", wt.DWORD),
        ("SubFormat", _GUID),
    ]


_CLSID_MMDEVICE_ENUMERATOR = _GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDEVICE_ENUMERATOR = _GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAUDIO_CLIENT = _GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
_IID_IAUDIO_CAPTURE_CLIENT = _GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
_IID_IAUDIO_RENDER_CLIENT = _GUID("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
_IID_IAUDIO_ENDPOINT_VOLUME = _GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
_PKEY_DEVICE_FRIENDLY_NAME = _PROPERTYKEY(
    _GUID("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"),
    14,
)
_SUBTYPE_IEEE_FLOAT = "00000003-0000-0010-8000-00aa00389b71"
_SUBTYPE_PCM = "00000001-0000-0010-8000-00aa00389b71"


def _ole32() -> Any:
    """Return ole32 DLL handle on Windows."""
    return ctypes.windll.ole32  # type: ignore[attr-defined]


def _vcall(obj: ctypes.c_void_p, idx: int, restype: Any, *argtypes: Any) -> Any:
    """Bind a COM interface vtable method at index `idx`."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])  # type: ignore[attr-defined]
    return lambda *args: fn(obj, *args)


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    """Safely call IUnknown::Release on a non-null COM pointer."""
    if ptr and ptr.value:
        with contextlib.suppress(Exception):
            _vcall(ptr, 2, wt.ULONG)()


def _is_float_wave_format(pwfx: Any) -> bool:
    """Determine whether a WASAPI WAVEFORMATEX/WAVEFORMATEXTENSIBLE buffer is IEEE float."""
    wfx = pwfx.contents
    if wfx.wFormatTag == WAVE_FORMAT_IEEE_FLOAT:
        return True
    if wfx.wFormatTag == WAVE_FORMAT_EXTENSIBLE and wfx.cbSize >= 22:
        ext = ctypes.cast(pwfx, ctypes.POINTER(_WAVEFORMATEXTENSIBLE)).contents
        return ext.SubFormat.to_uuid_str() == _SUBTYPE_IEEE_FLOAT
    return False


def compute_software_volume_gain(
    *,
    has_hardware_volume: bool,
    is_muted: bool,
    master_volume_db: float,
    master_volume_scalar: float,
) -> float:
    """Compute linear gain needed to undo Windows software Master Volume attenuation.

    On endpoints without hardware volume (e.g., HDMI / Intel Display Audio), Windows
    attenuates the digital mix in software *before* WASAPI Loopback taps it. Because
    the mix stream is 32-bit IEEE float (~144 dB dynamic range), multiplying by the
    exact inverse gain restores 100% original loudness losslessly even when speakers
    are set low (e.g., 20%).
    """
    if has_hardware_volume or is_muted:
        return 1.0
    if not math.isfinite(master_volume_db) or not math.isfinite(master_volume_scalar):
        return 1.0
    if master_volume_scalar <= 0.005 or master_volume_db >= -0.05:
        return 1.0
    clamped_db = max(master_volume_db, -MAX_SOFTWARE_VOLUME_COMPENSATION_DB)
    return float(10.0 ** (-clamped_db / 20.0))


def _query_device_uses_software_volume(device_ptr: ctypes.c_void_p) -> bool:
    """Return True if an IMMDevice render endpoint lacks hardware volume support."""
    ep_vol_ptr = ctypes.c_void_p()
    try:
        hr = _vcall(
            device_ptr,
            3,
            ctypes.c_long,
            ctypes.POINTER(_GUID),
            wt.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )(ctypes.byref(_IID_IAUDIO_ENDPOINT_VOLUME), CLSCTX_ALL, None, ctypes.byref(ep_vol_ptr))
        if hr < 0 or not ep_vol_ptr.value:
            return False
        hw_mask = wt.DWORD(0)
        hr_hw = _vcall(
            ep_vol_ptr,
            19,
            ctypes.c_long,
            ctypes.POINTER(wt.DWORD),
        )(ctypes.byref(hw_mask))
        if hr_hw < 0:
            return False
        return not bool(hw_mask.value & ENDPOINT_HARDWARE_SUPPORT_VOLUME)
    except Exception:
        return False
    finally:
        _com_release(ep_vol_ptr)


def convert_wasapi_packet_to_s16_stereo(
    raw_bytes: bytes,
    num_frames: int,
    channels: int,
    bits_per_sample: int,
    is_float: bool,
    is_silent: bool = False,
    gain: float = 1.0,
) -> bytes:
    """Convert raw WASAPI audio packet frames into standard 16-bit signed stereo PCM.

    Args:
        raw_bytes: Raw audio bytes read from IAudioCaptureClient::GetBuffer.
        num_frames: Number of audio frames in this packet.
        channels: Number of channels in device mix format.
        bits_per_sample: Bit depth per sample (16 or 32).
        is_float: True if samples are 32-bit IEEE float in [-1.0, 1.0].
        is_silent: True if WASAPI flagged AUDCLNT_BUFFERFLAGS_SILENT.
        gain: Linear amplitude multiplier applied prior to 16-bit clamping (default 1.0).

    Returns:
        Packed little-endian signed 16-bit stereo PCM bytes (`num_frames * 4` bytes).
    """
    if num_frames <= 0:
        return b""
    if is_silent or not raw_bytes or gain == 0.0:
        return bytes(num_frames * 4)

    safe_channels = max(1, channels)
    safe_gain = gain if (math.isfinite(gain) and gain > 0.0) else 1.0

    if is_float and bits_per_sample == 32:
        floats = array.array("f")
        floats.frombytes(raw_bytes[: num_frames * safe_channels * 4])
        scale = 32767.0 * safe_gain
        hi = 1.0 / safe_gain
        lo = -hi
        if safe_channels == 2:
            out = array.array(
                "h",
                (
                    32767
                    if v >= hi
                    else (-32768 if v <= lo else (int(v * scale) if v == v else 0))
                    for v in floats
                ),
            )
            return out.tobytes()

        out_vals: list[int] = []
        if safe_channels == 1:
            for v in floats:
                s = (
                    32767
                    if v >= hi
                    else (-32768 if v <= lo else (int(v * scale) if v == v else 0))
                )
                out_vals.append(s)
                out_vals.append(s)
        else:
            # Multi-channel (e.g. 5.1 / 7.1): fold Front-Left & Front-Right (plus center if present)
            has_center = safe_channels >= 6
            for i in range(0, len(floats), safe_channels):
                fl = floats[i]
                fr = floats[i + 1]
                if has_center:
                    c_mix = floats[i + 2] * 0.5
                    fl += c_mix
                    fr += c_mix
                sl = (
                    32767
                    if fl >= hi
                    else (-32768 if fl <= lo else (int(fl * scale) if fl == fl else 0))
                )
                sr = (
                    32767
                    if fr >= hi
                    else (-32768 if fr <= lo else (int(fr * scale) if fr == fr else 0))
                )
                out_vals.append(sl)
                out_vals.append(sr)
        return array.array("h", out_vals).tobytes()

    if not is_float and bits_per_sample == 16:
        if safe_channels == 2 and safe_gain == 1.0:
            return raw_bytes[: num_frames * 4]
        samples = array.array("h")
        samples.frombytes(raw_bytes[: num_frames * safe_channels * 2])
        if safe_channels == 2:
            return array.array(
                "h",
                (
                    max(-32768, min(32767, int(s * safe_gain)))
                    for s in samples
                ),
            ).tobytes()
        if safe_channels == 1:
            stereo: list[int] = []
            for s in samples:
                v = s if safe_gain == 1.0 else max(-32768, min(32767, int(s * safe_gain)))
                stereo.append(v)
                stereo.append(v)
            return array.array("h", stereo).tobytes()
        stereo_multi: list[int] = []
        for i in range(0, len(samples), safe_channels):
            sl = samples[i]
            sr = samples[i + 1]
            if safe_gain != 1.0:
                sl = max(-32768, min(32767, int(sl * safe_gain)))
                sr = max(-32768, min(32767, int(sr * safe_gain)))
            stereo_multi.append(sl)
            stereo_multi.append(sr)
        return array.array("h", stereo_multi).tobytes()

    if not is_float and bits_per_sample == 32:
        ints = array.array("i")
        ints.frombytes(raw_bytes[: num_frames * safe_channels * 4])
        if safe_channels == 2:
            if safe_gain == 1.0:
                return array.array("h", (v >> 16 for v in ints)).tobytes()
            return array.array(
                "h",
                (max(-32768, min(32767, int((v >> 16) * safe_gain))) for v in ints),
            ).tobytes()
        out_i: list[int] = []
        if safe_channels == 1:
            for v in ints:
                s = v >> 16
                if safe_gain != 1.0:
                    s = max(-32768, min(32767, int(s * safe_gain)))
                out_i.append(s)
                out_i.append(s)
        else:
            for i in range(0, len(ints), safe_channels):
                sl = ints[i] >> 16
                sr = ints[i + 1] >> 16
                if safe_gain != 1.0:
                    sl = max(-32768, min(32767, int(sl * safe_gain)))
                    sr = max(-32768, min(32767, int(sr * safe_gain)))
                out_i.append(sl)
                out_i.append(sr)
        return array.array("h", out_i).tobytes()

    # Fallback: emit silence of exact frame length rather than crashing recording
    return bytes(num_frames * 4)


def _read_device_friendly_name(device_ptr: ctypes.c_void_p) -> str | None:
    """Read PKEY_Device_FriendlyName from an IMMDevice."""
    store_ptr = ctypes.c_void_p()
    hr = _vcall(
        device_ptr,
        4,
        ctypes.c_long,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    )(STGM_READ, ctypes.byref(store_ptr))
    if hr < 0 or not store_ptr.value:
        return None
    try:
        pv = _PROPVARIANT()
        hr_val = _vcall(
            store_ptr,
            5,
            ctypes.c_long,
            ctypes.POINTER(_PROPERTYKEY),
            ctypes.POINTER(_PROPVARIANT),
        )(ctypes.byref(_PKEY_DEVICE_FRIENDLY_NAME), ctypes.byref(pv))
        if hr_val >= 0 and pv.vt == VT_LPWSTR and pv.pwszVal:
            name = str(pv.pwszVal)
            with contextlib.suppress(Exception):
                _ole32().PropVariantClear(ctypes.byref(pv))
            return name
        with contextlib.suppress(Exception):
            _ole32().PropVariantClear(ctypes.byref(pv))
        return None
    finally:
        _com_release(store_ptr)


def probe_audio_devices() -> AudioDeviceSummary:
    """Discover default Windows WASAPI Desktop (Render) and Microphone (Capture) endpoints."""
    if sys.platform != "win32":
        return AudioDeviceSummary(False, None, False, None)

    ole32 = _ole32()
    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    should_uninit = hr_init in (0, 1)

    enum_ptr = ctypes.c_void_p()
    render_ptr = ctypes.c_void_p()
    capture_ptr = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR),
            None,
            CLSCTX_ALL,
            ctypes.byref(_IID_IMMDEVICE_ENUMERATOR),
            ctypes.byref(enum_ptr),
        )
        if hr < 0 or not enum_ptr.value:
            return AudioDeviceSummary(False, None, False, None)

        get_default = _vcall(
            enum_ptr,
            4,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        )

        has_sys = False
        sys_name: str | None = None
        sys_sw_vol = False
        if get_default(E_RENDER, E_CONSOLE, ctypes.byref(render_ptr)) >= 0 and render_ptr.value:
            has_sys = True
            sys_name = _read_device_friendly_name(render_ptr) or "Default Output Device"
            sys_sw_vol = _query_device_uses_software_volume(render_ptr)

        has_mic = False
        mic_name: str | None = None
        if get_default(E_CAPTURE, E_CONSOLE, ctypes.byref(capture_ptr)) >= 0 and capture_ptr.value:
            has_mic = True
            mic_name = _read_device_friendly_name(capture_ptr) or "Default Microphone"

        return AudioDeviceSummary(
            has_system_audio=has_sys,
            system_device_name=sys_name,
            has_microphone=has_mic,
            microphone_device_name=mic_name,
            system_uses_software_volume=sys_sw_vol,
        )
    except Exception as exc:
        logger.debug("Audio device probe failed: %s", exc)
        return AudioDeviceSummary(False, None, False, None)
    finally:
        _com_release(render_ptr)
        _com_release(capture_ptr)
        _com_release(enum_ptr)
        if should_uninit:
            with contextlib.suppress(Exception):
                ole32.CoUninitialize()


class WasapiAudioStream:
    """Single-endpoint Windows WASAPI capture stream writing synchronized 16-bit stereo WAV."""

    def __init__(
        self,
        output_wav: Path,
        loopback: bool = True,
        compensate_software_volume: bool = True,
    ) -> None:
        self._output_wav = output_wav
        self._loopback = loopback
        self._compensate_software_volume = compensate_software_volume

        self._ready_event = threading.Event()
        self._writing_event = threading.Event()
        self._stop_event = threading.Event()

        self._thread: threading.Thread | None = None
        self._startup_error: str | None = None
        self._frames_written = 0
        self._sample_rate = 48000
        self._device_name: str | None = None
        self._write_start_monotonic: float | None = None
        self._software_volume_compensated = False

    @property
    def output_wav(self) -> Path:
        return self._output_wav

    @property
    def frames_written(self) -> int:
        return self._frames_written

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def device_name(self) -> str | None:
        return self._device_name

    @property
    def software_volume_compensated(self) -> bool:
        return self._software_volume_compensated

    def start_primed(self, timeout: float = 3.0) -> bool:
        """Open WASAPI endpoint and begin draining packets without writing yet.

        Call `begin_writing()` when FFmpeg captures its first video frame.
        Returns True if the stream initialized successfully, False otherwise.
        """
        if sys.platform != "win32":
            self._startup_error = "WASAPI audio capture is Windows-only."
            return False

        self._output_wav.parent.mkdir(parents=True, exist_ok=True)
        self._ready_event.clear()
        self._writing_event.clear()
        self._stop_event.clear()
        self._startup_error = None
        self._frames_written = 0
        self._write_start_monotonic = None

        kind = "Loopback" if self._loopback else "Mic"
        self._thread = threading.Thread(
            target=self._capture_loop,
            name=f"WASAPI-{kind}",
            daemon=True,
        )
        self._thread.start()
        self._ready_event.wait(timeout=timeout)
        if self._startup_error:
            logger.warning("WASAPI %s failed to start: %s", kind, self._startup_error)
            return False
        return True

    def begin_writing(self) -> None:
        """Signal capture loop to begin writing audio frames to the WAV file."""
        if not self._writing_event.is_set():
            self._write_start_monotonic = time.perf_counter()
            self._writing_event.set()

    def stop(self) -> Path | None:
        """Stop capturing, finalize WAV file header, and return output path if valid."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

        if self._output_wav.exists() and self._output_wav.stat().st_size > 44:
            return self._output_wav
        return None

    def _capture_loop(self) -> None:
        """Background COM thread reading WASAPI audio packets and writing stereo s16le WAV."""
        ole32 = _ole32()
        hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        should_uninit = hr_init in (0, 1)

        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        ac_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        ep_vol_ptr = ctypes.c_void_p()
        keepalive_ac_ptr = ctypes.c_void_p()
        keepalive_rc_ptr = ctypes.c_void_p()
        pwfx = ctypes.POINTER(_WAVEFORMATEX)()
        wav_file: wave.Wave_write | None = None

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR),
                None,
                CLSCTX_ALL,
                ctypes.byref(_IID_IMMDEVICE_ENUMERATOR),
                ctypes.byref(enum_ptr),
            )
            if hr < 0 or not enum_ptr.value:
                self._startup_error = f"CoCreateInstance failed ({hr:#x})"
                self._ready_event.set()
                return

            flow = E_RENDER if self._loopback else E_CAPTURE
            hr = _vcall(
                enum_ptr,
                4,
                ctypes.c_long,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )(flow, E_CONSOLE, ctypes.byref(dev_ptr))
            if hr < 0 or not dev_ptr.value:
                self._startup_error = f"No default audio endpoint found ({hr:#x})"
                self._ready_event.set()
                return

            self._device_name = _read_device_friendly_name(dev_ptr)

            # Activate capture IAudioClient
            hr = _vcall(
                dev_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(_GUID),
                wt.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )(ctypes.byref(_IID_IAUDIO_CLIENT), CLSCTX_ALL, None, ctypes.byref(ac_ptr))
            if hr < 0 or not ac_ptr.value:
                self._startup_error = f"IMMDevice::Activate failed ({hr:#x})"
                self._ready_event.set()
                return

            # GetMixFormat
            hr = _vcall(
                ac_ptr,
                8,
                ctypes.c_long,
                ctypes.POINTER(ctypes.POINTER(_WAVEFORMATEX)),
            )(ctypes.byref(pwfx))
            if hr < 0 or not pwfx:
                self._startup_error = f"IAudioClient::GetMixFormat failed ({hr:#x})"
                self._ready_event.set()
                return

            wfx = pwfx.contents
            sample_rate = int(wfx.nSamplesPerSec) or 48000
            channels = int(wfx.nChannels) or 2
            bits = int(wfx.wBitsPerSample) or 32
            block_align = int(wfx.nBlockAlign) or (channels * (bits // 8))
            is_float = _is_float_wave_format(pwfx)
            self._sample_rate = sample_rate

            # Initialize capture IAudioClient (1 second ring buffer)
            stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self._loopback else 0
            hr = _vcall(
                ac_ptr,
                3,
                ctypes.c_long,
                ctypes.c_int,
                wt.DWORD,
                ctypes.c_longlong,
                ctypes.c_longlong,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )(AUDCLNT_SHAREMODE_SHARED, stream_flags, REFTIMES_PER_SEC, 0, pwfx, None)
            if hr < 0:
                self._startup_error = f"IAudioClient::Initialize failed ({hr:#x})"
                self._ready_event.set()
                return

            # Get IAudioCaptureClient
            hr = _vcall(
                ac_ptr,
                14,
                ctypes.c_long,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )(ctypes.byref(_IID_IAUDIO_CAPTURE_CLIENT), ctypes.byref(cap_ptr))
            if hr < 0 or not cap_ptr.value:
                self._startup_error = f"GetService(IAudioCaptureClient) failed ({hr:#x})"
                self._ready_event.set()
                return

            # OBS-style silent keep-alive render stream for loopback so Windows emits
            # steady hardware-clock packets even during complete desktop silence.
            if self._loopback:
                with contextlib.suppress(Exception):
                    hr_ka = _vcall(
                        dev_ptr,
                        3,
                        ctypes.c_long,
                        ctypes.POINTER(_GUID),
                        wt.DWORD,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p),
                    )(
                        ctypes.byref(_IID_IAUDIO_CLIENT),
                        CLSCTX_ALL,
                        None,
                        ctypes.byref(keepalive_ac_ptr),
                    )
                    if hr_ka >= 0 and keepalive_ac_ptr.value:
                        hr_ka_init = _vcall(
                            keepalive_ac_ptr,
                            3,
                            ctypes.c_long,
                            ctypes.c_int,
                            wt.DWORD,
                            ctypes.c_longlong,
                            ctypes.c_longlong,
                            ctypes.c_void_p,
                            ctypes.c_void_p,
                        )(AUDCLNT_SHAREMODE_SHARED, 0, REFTIMES_PER_SEC, 0, pwfx, None)
                        if hr_ka_init >= 0:
                            buf_frames = wt.UINT(0)
                            _vcall(
                                keepalive_ac_ptr,
                                4,
                                ctypes.c_long,
                                ctypes.POINTER(wt.UINT),
                            )(ctypes.byref(buf_frames))
                            hr_rc = _vcall(
                                keepalive_ac_ptr,
                                14,
                                ctypes.c_long,
                                ctypes.POINTER(_GUID),
                                ctypes.POINTER(ctypes.c_void_p),
                            )(
                                ctypes.byref(_IID_IAUDIO_RENDER_CLIENT),
                                ctypes.byref(keepalive_rc_ptr),
                            )
                            if hr_rc >= 0 and keepalive_rc_ptr.value and buf_frames.value > 0:
                                p_silent = ctypes.c_void_p()
                                hr_gb = _vcall(
                                    keepalive_rc_ptr,
                                    3,
                                    ctypes.c_long,
                                    wt.UINT,
                                    ctypes.POINTER(ctypes.c_void_p),
                                )(buf_frames.value, ctypes.byref(p_silent))
                                if hr_gb >= 0:
                                    _vcall(
                                        keepalive_rc_ptr,
                                        4,
                                        ctypes.c_long,
                                        wt.UINT,
                                        wt.DWORD,
                                    )(buf_frames.value, AUDCLNT_BUFFERFLAGS_SILENT)
                                    _vcall(keepalive_ac_ptr, 10, ctypes.c_long)()

            # Activate IAudioEndpointVolume for loopback devices to detect software-only
            # Windows Master Volume (e.g., HDMI / Intel Display Audio) and undo it live.
            get_master_db: Any = None
            get_master_scalar: Any = None
            get_mute: Any = None
            sw_vol_compensation = False
            self._software_volume_compensated = False
            if self._loopback and self._compensate_software_volume:
                with contextlib.suppress(Exception):
                    hr_ev = _vcall(
                        dev_ptr,
                        3,
                        ctypes.c_long,
                        ctypes.POINTER(_GUID),
                        wt.DWORD,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p),
                    )(
                        ctypes.byref(_IID_IAUDIO_ENDPOINT_VOLUME),
                        CLSCTX_ALL,
                        None,
                        ctypes.byref(ep_vol_ptr),
                    )
                    if hr_ev >= 0 and ep_vol_ptr.value:
                        hw_mask = wt.DWORD(0)
                        hr_hw = _vcall(
                            ep_vol_ptr,
                            19,
                            ctypes.c_long,
                            ctypes.POINTER(wt.DWORD),
                        )(ctypes.byref(hw_mask))
                        has_hw_vol = hr_hw >= 0 and bool(
                            hw_mask.value & ENDPOINT_HARDWARE_SUPPORT_VOLUME
                        )
                        if hr_hw >= 0 and not has_hw_vol:
                            get_master_db = _vcall(
                                ep_vol_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_float)
                            )
                            get_master_scalar = _vcall(
                                ep_vol_ptr, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_float)
                            )
                            get_mute = _vcall(
                                ep_vol_ptr, 15, ctypes.c_long, ctypes.POINTER(wt.BOOL)
                            )
                            sw_vol_compensation = True
                            self._software_volume_compensated = True
                        else:
                            _com_release(ep_vol_ptr)
                            ep_vol_ptr = ctypes.c_void_p()

            # Prepare WAV file (16-bit stereo PCM at native device sample rate)
            wav_file = wave.open(str(self._output_wav), "wb")  # noqa: SIM115
            wav_file.setnchannels(2)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)

            # Start capture client
            hr = _vcall(ac_ptr, 10, ctypes.c_long)()
            if hr < 0:
                self._startup_error = f"IAudioClient::Start failed ({hr:#x})"
                self._ready_event.set()
                return

            vol_db_buf = ctypes.c_float(0.0)
            vol_scalar_buf = ctypes.c_float(1.0)
            vol_mute_buf = wt.BOOL(0)

            def _read_current_gain() -> float:
                if not sw_vol_compensation:
                    return 1.0
                if (
                    get_mute(ctypes.byref(vol_mute_buf)) < 0
                    or get_master_db(ctypes.byref(vol_db_buf)) < 0
                    or get_master_scalar(ctypes.byref(vol_scalar_buf)) < 0
                ):
                    return 1.0
                return compute_software_volume_gain(
                    has_hardware_volume=False,
                    is_muted=bool(vol_mute_buf.value),
                    master_volume_db=float(vol_db_buf.value),
                    master_volume_scalar=float(vol_scalar_buf.value),
                )

            initial_gain = _read_current_gain()
            logger.info(
                "WASAPI %s started: %s (%d Hz, %dch, %d-bit %s, auto_vol_comp=%s, gain=%.2fx)",
                "loopback" if self._loopback else "mic",
                self._device_name or "default",
                sample_rate,
                channels,
                bits,
                "float" if is_float else "pcm",
                sw_vol_compensation,
                initial_gain,
            )
            self._ready_event.set()

            get_next_pkt = _vcall(
                cap_ptr,
                5,
                ctypes.c_long,
                ctypes.POINTER(wt.UINT),
            )
            get_buffer = _vcall(
                cap_ptr,
                3,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(wt.UINT),
                ctypes.POINTER(wt.DWORD),
                ctypes.POINTER(ctypes.c_uint64),
                ctypes.POINTER(ctypes.c_uint64),
            )
            release_buffer = _vcall(cap_ptr, 4, ctypes.c_long, wt.UINT)

            pkt_len = wt.UINT(0)
            data_ptr = ctypes.c_void_p()
            num_frames = wt.UINT(0)
            flags = wt.DWORD(0)
            dev_pos = ctypes.c_uint64(0)
            qpc_pos = ctypes.c_uint64(0)

            pad_threshold = max(480, int(sample_rate * 0.03))  # 30ms wall-clock drift guard

            while not self._stop_event.is_set():
                got_any_frames = False
                current_gain = _read_current_gain()
                while True:
                    hr_pkt = get_next_pkt(ctypes.byref(pkt_len))
                    if hr_pkt < 0 or pkt_len.value == 0:
                        break

                    hr_buf = get_buffer(
                        ctypes.byref(data_ptr),
                        ctypes.byref(num_frames),
                        ctypes.byref(flags),
                        ctypes.byref(dev_pos),
                        ctypes.byref(qpc_pos),
                    )
                    if hr_buf < 0:
                        break

                    frames_n = int(num_frames.value)
                    if frames_n > 0:
                        got_any_frames = True
                        if self._writing_event.is_set():
                            is_silent = bool(flags.value & AUDCLNT_BUFFERFLAGS_SILENT)
                            raw = (
                                b""
                                if (is_silent or not data_ptr.value)
                                else ctypes.string_at(data_ptr.value, frames_n * block_align)
                            )
                            pcm = convert_wasapi_packet_to_s16_stereo(
                                raw,
                                frames_n,
                                channels,
                                bits,
                                is_float,
                                is_silent=is_silent,
                                gain=current_gain,
                            )
                            wav_file.writeframesraw(pcm)
                            self._frames_written += frames_n

                    release_buffer(num_frames.value)

                # Wall-clock silence fallback if driver paused packet delivery during silence
                if (
                    not got_any_frames
                    and self._writing_event.is_set()
                    and self._write_start_monotonic is not None
                ):
                    elapsed = max(0.0, time.perf_counter() - self._write_start_monotonic)
                    expected = int(elapsed * sample_rate)
                    deficit = expected - self._frames_written
                    if deficit >= pad_threshold:
                        wav_file.writeframesraw(bytes(deficit * 4))
                        self._frames_written += deficit

                time.sleep(0.008)

            # Finalize trailing wall-clock gap so WAV duration matches recording stop cleanly
            if self._writing_event.is_set() and self._write_start_monotonic is not None:
                elapsed = max(0.0, time.perf_counter() - self._write_start_monotonic)
                expected = int(elapsed * sample_rate)
                deficit = expected - self._frames_written
                if deficit > 0:
                    wav_file.writeframesraw(bytes(deficit * 4))
                    self._frames_written += deficit

            with contextlib.suppress(Exception):
                _vcall(ac_ptr, 11, ctypes.c_long)()
            if keepalive_ac_ptr.value:
                with contextlib.suppress(Exception):
                    _vcall(keepalive_ac_ptr, 11, ctypes.c_long)()

        except Exception as exc:
            self._startup_error = str(exc)
            logger.error("Unexpected WASAPI capture error: %s", exc)
            self._ready_event.set()
        finally:
            if wav_file is not None:
                with contextlib.suppress(Exception):
                    wav_file.close()
            if pwfx:
                with contextlib.suppress(Exception):
                    ole32.CoTaskMemFree(pwfx)
            _com_release(keepalive_rc_ptr)
            _com_release(keepalive_ac_ptr)
            _com_release(ep_vol_ptr)
            _com_release(cap_ptr)
            _com_release(ac_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if should_uninit:
                with contextlib.suppress(Exception):
                    ole32.CoUninitialize()


class SegmentAudioRecorder:
    """Manages synced WASAPI audio stream(s) for one recording segment."""

    def __init__(self, segment_video_path: Path, audio_mode: AudioMode) -> None:
        self._audio_mode = audio_mode
        self._segment_video_path = segment_video_path
        self._streams: list[WasapiAudioStream] = []

    @property
    def active_stream_count(self) -> int:
        return len(self._streams)

    def start_primed(self) -> int:
        """Start primed WASAPI stream(s) for the configured AudioMode.

        Returns the number of audio streams successfully initialized.
        """
        if self._audio_mode == AudioMode.NONE:
            return 0

        stem = self._segment_video_path.stem
        parent = self._segment_video_path.parent

        want_sys = self._audio_mode in (AudioMode.SYSTEM, AudioMode.SYSTEM_AND_MIC)
        want_mic = self._audio_mode in (AudioMode.MICROPHONE, AudioMode.SYSTEM_AND_MIC)

        if want_sys:
            sys_wav = parent / f"{stem}_sys.wav"
            stream = WasapiAudioStream(sys_wav, loopback=True)
            if stream.start_primed():
                self._streams.append(stream)
            else:
                logger.warning("Desktop WASAPI loopback unavailable for %s.", stem)

        if want_mic:
            mic_wav = parent / f"{stem}_mic.wav"
            stream = WasapiAudioStream(mic_wav, loopback=False)
            if stream.start_primed():
                self._streams.append(stream)
            else:
                logger.warning("Microphone WASAPI capture unavailable for %s.", stem)

        return len(self._streams)

    def begin_writing(self) -> None:
        """Start writing samples across all active streams in lockstep."""
        for stream in self._streams:
            stream.begin_writing()

    def stop(self) -> tuple[Path, ...]:
        """Stop all streams and return tuple of valid recorded WAV file paths."""
        recorded: list[Path] = []
        for stream in self._streams:
            wav_path = stream.stop()
            if wav_path is not None:
                recorded.append(wav_path)
        self._streams.clear()
        return tuple(recorded)
