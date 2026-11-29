import logging
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


class InvalidAudioError(ValueError):
    """Raised when uploaded audio is empty, silent/no-frames, or malformed."""


class STTUpstreamError(RuntimeError):
    """Raised when upstream Gnani STT fails or times out."""

try:
    from gnani.stt import GnaniSTTClient
    from gnani.tts import GnaniTTSClient, AudioConfig
except ImportError:  # pragma: no cover - allows app & unit tests when SDK is absent
    GnaniSTTClient = None
    GnaniTTSClient = None
    AudioConfig = None

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover
    imageio_ffmpeg = None

# Load environment variables
load_dotenv()

TTS_AUDIO_MIME = "audio/mpeg"

_STT_CLIENTS = {}
_TTS_CLIENTS = {}


def _get_stt_client(api_key):
    client = _STT_CLIENTS.get(api_key)
    if client is None:
        client = GnaniSTTClient(api_key)
        _STT_CLIENTS[api_key] = client
    return client


def _get_tts_client(api_key):
    client = _TTS_CLIENTS.get(api_key)
    if client is None:
        client = GnaniTTSClient(api_key=api_key)
        _TTS_CLIENTS[api_key] = client
    return client


def _resolve_ffmpeg_executable():
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    if imageio_ffmpeg is not None:
        return imageio_ffmpeg.get_ffmpeg_exe()
    raise RuntimeError(
        "FFmpeg is not installed or not available on PATH."
    )


def _is_ready_pcm_wav(audio_path):
    """Return True if audio_path is already non-empty 16kHz mono 16-bit PCM WAV."""
    if audio_path.suffix.lower() != ".wav":
        return False
    try:
        with wave.open(str(audio_path), "rb") as wf:
            return (
                wf.getnchannels() == 1
                and wf.getframerate() == 16000
                and wf.getsampwidth() == 2
                and wf.getcomptype() == "NONE"
                and wf.getnframes() > 0
            )
    except Exception:
        return False


def prepare_pcm_wav(audio_path):
    """
    Ensure audio_path is a 16 kHz mono 16-bit PCM WAV file.
    Returns (wav_path: Path, needs_cleanup: bool).
    """
    audio_path = Path(audio_path)

    if not audio_path.is_file():
        raise FileNotFoundError("Audio file not found.")

    if audio_path.stat().st_size == 0:
        raise InvalidAudioError("Uploaded audio file is empty.")

    if _is_ready_pcm_wav(audio_path):
        return audio_path, False

    with tempfile.NamedTemporaryFile(
        suffix=".wav", delete=False
    ) as wav_file:
        wav_path = Path(wav_file.name)

    try:
        ffmpeg_exe = _resolve_ffmpeg_executable()
        subprocess.run(
            [
                ffmpeg_exe,
                "-y",
                "-loglevel", "error",
                "-i", str(audio_path),
                "-vn", "-sn", "-dn",
                "-ac", "1",
                "-ar", "16000",
                "-c:a", "pcm_s16le",
                str(wav_path)
            ],
            check=True,
            capture_output=True,
            text=True
        )
        if not wav_path.exists() or wav_path.stat().st_size <= 44:
            if wav_path.exists():
                wav_path.unlink()
            raise InvalidAudioError("Uploaded audio contains no valid audio data.")
        return wav_path, True
    except FileNotFoundError as error:
        if wav_path.exists():
            wav_path.unlink()
        raise RuntimeError(
            "FFmpeg is not installed or not available on PATH."
        ) from error
    except subprocess.CalledProcessError as error:
        if wav_path.exists():
            wav_path.unlink()
        logger.warning("Invalid/malformed audio rejected during FFmpeg decode: %s", (error.stderr or "")[-300:])
        raise InvalidAudioError("Uploaded audio file is invalid or unreadable.") from error


def transcribe_audio(audio_path, language_code="hi-IN"):
    audio_path = Path(audio_path)

    api_key = os.getenv("GNANI_API_KEY")
    if not api_key:
        raise STTUpstreamError("GNANI_API_KEY is missing.")

    if GnaniSTTClient is None:
        raise STTUpstreamError("Gnani STT SDK is not installed.")

    target_wav, needs_cleanup = prepare_pcm_wav(audio_path)

    try:
        client = _get_stt_client(api_key)

        try:
            result = client.transcribe(
                str(target_wav),
                language_code=language_code
            )
        except Exception as err:
            logger.exception("Gnani STT upstream error")
            raise STTUpstreamError("Gnani speech recognition service failed.") from err

        if not isinstance(result, dict) or not result.get("success"):
            raise STTUpstreamError("Gnani transcription did not succeed.")

        return {
            "success": True,
            "transcript": (result.get("transcript") or "").strip(),
            "model": result.get("model"),
            "processing_time": result.get("processing_time"),
            "end_to_end_latency": result.get("end_to_end_latency")
        }

    finally:
        if needs_cleanup and target_wav.exists():
            target_wav.unlink()


def synthesize_speech(text):
    if not text or not text.strip():
        raise ValueError("Text cannot be empty.")

    api_key = os.getenv("GNANI_API_KEY")
    if not api_key:
        raise ValueError("GNANI_API_KEY is missing.")

    if GnaniTTSClient is None or AudioConfig is None:
        raise RuntimeError("Gnani TTS SDK is not installed.")

    client = _get_tts_client(api_key)

    audio = client.synthesize(
        text.strip(),
        voice="Nalini",
        model="timbre-v2.5",
        language="hi-IN",
        speed=1.0,
        audio_config=AudioConfig(
            container="mp3",
            sample_rate=24000,
            bitrate="64k"
        )
    )

    return audio
