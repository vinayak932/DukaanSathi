import json
import wave
from pathlib import Path

import numpy as np
from flask import current_app

from database.db import db
from database.models import User, VoiceProfile

TARGET_SAMPLE_RATE = 16000
N_FFT = 512
FRAME_LEN = 400   # 25 ms at 16 kHz
FRAME_STEP = 160  # 10 ms at 16 kHz
N_MELS = 24
N_MFCC = 18
# Drop c1 (channel/mic tilt) -> keep c2..c18 (17 dims) + spectral centroid + spread = 19 dims
FEATURE_DIM = 19
DEFAULT_SIMILARITY_THRESHOLD = 0.62


def _hz_to_mel(hz):
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel):
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(sample_rate=TARGET_SAMPLE_RATE, n_fft=N_FFT, n_mels=N_MELS):
    low_mel = _hz_to_mel(100.0)
    high_mel = _hz_to_mel(sample_rate / 2.0)
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)

    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float64)
    for m in range(1, n_mels + 1):
        f_left, f_center, f_right = bins[m - 1], bins[m], bins[m + 1]
        if f_center > f_left:
            fbank[m - 1, f_left:f_center] = (
                (np.arange(f_left, f_center) - f_left) / (f_center - f_left)
            )
        if f_right > f_center:
            fbank[m - 1, f_center:f_right] = (
                (f_right - np.arange(f_center, f_right)) / (f_right - f_center)
            )
    return fbank


_MEL_FBANK = _build_mel_filterbank()
_HAMMING = np.hamming(FRAME_LEN)
_DCT_MATRIX = np.cos(
    np.pi * np.arange(1, N_MFCC + 1)[:, None] * (np.arange(N_MELS)[None, :] + 0.5) / N_MELS
) * np.sqrt(2.0 / N_MELS)
_FREQ_BINS = np.fft.rfftfreq(N_FFT, d=1.0 / TARGET_SAMPLE_RATE)


def _read_pcm_wav(wav_path):
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise ValueError("Expected mono 16-bit PCM WAV.")
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float64) / 32768.0
    if len(samples) == 0:
        raise ValueError("Audio is empty.")

    # Remove DC offset
    samples = samples - np.mean(samples)

    if sr != TARGET_SAMPLE_RATE:
        target_len = int(len(samples) * TARGET_SAMPLE_RATE / sr)
        samples = np.interp(
            np.linspace(0, len(samples) - 1, target_len),
            np.arange(len(samples)),
            samples,
        )

    # Volume-normalize so mic distance differences do not fail verification
    peak = float(np.percentile(np.abs(samples), 99.5))
    if peak < 1e-4:
        raise ValueError("Speech is too quiet or brief to recognise voice.")
    samples = np.clip(samples / peak, -1.0, 1.0)
    return samples


def _estimate_pitch_hz(voiced_frames):
    """Vectorized FFT autocorrelation pitch estimate (Hz) across voiced frames."""
    min_lag = int(TARGET_SAMPLE_RATE / 350)  # ~45 samples
    max_lag = int(TARGET_SAMPLE_RATE / 70)   # ~228 samples

    sub = voiced_frames[::2]
    if len(sub) == 0:
        return None
    centered = sub - np.mean(sub, axis=1, keepdims=True)
    spec = np.fft.rfft(centered, n=N_FFT * 2, axis=1)
    acf = np.fft.irfft(spec.real ** 2 + spec.imag ** 2, n=N_FFT * 2, axis=1)

    zero_lag = acf[:, 0]
    segment = acf[:, min_lag:max_lag]
    peak_idx = np.argmax(segment, axis=1)
    peak_val = segment[np.arange(len(sub)), peak_idx]

    valid = (zero_lag > 1e-6) & (peak_val > 0.42 * zero_lag)
    if np.sum(valid) < 3:
        return None

    pitches = TARGET_SAMPLE_RATE / (min_lag + peak_idx[valid])
    return float(np.median(pitches))


def extract_voice_features(wav_path):
    """
    Extract channel-robust, volume-invariant speaker features (~4-6 ms):
    - Per-frame MFCC c2..c18 (dropping c1 channel/mic tilt)
    - Spectral centroid & spread (normalized to kHz)
    - Median harmonic F0 pitch (Hz)
    Returns dict with mean, std, f0_median, and frame_count.
    """
    samples = _read_pcm_wav(wav_path)
    if len(samples) < FRAME_LEN * 8:
        raise ValueError("Audio too short for voice recognition.")

    # Pre-emphasis
    emphasized = np.append(samples[0], samples[1:] - 0.97 * samples[:-1])

    num_frames = 1 + (len(emphasized) - FRAME_LEN) // FRAME_STEP
    indices = np.arange(FRAME_LEN)[None, :] + np.arange(num_frames)[:, None] * FRAME_STEP
    frames = emphasized[indices]
    raw_frames = samples[indices]

    # Select strong voiced speech frames (energy + low zero-crossing rate)
    rms = np.sqrt(np.mean(raw_frames ** 2, axis=1))
    zcr = np.mean(np.abs(np.diff(np.signbit(raw_frames), axis=1)), axis=1)
    rms_gate = max(0.06, float(np.percentile(rms, 45)))
    voiced_mask = (rms >= rms_gate) & (zcr <= 0.28)

    if np.sum(voiced_mask) < 10:
        # Relax ZCR slightly for very short Hindi words
        voiced_mask = rms >= max(0.05, float(np.percentile(rms, 40)))

    voiced = frames[voiced_mask]
    raw_voiced = raw_frames[voiced_mask]
    if len(voiced) < 8:
        raise ValueError("Speech is too quiet or brief to recognise voice.")

    windowed = voiced * _HAMMING
    mag = np.abs(np.fft.rfft(windowed, n=N_FFT))
    power = (mag ** 2) / N_FFT
    mel_energy = np.maximum(np.dot(power, _MEL_FBANK.T), 1e-10)
    log_mel = np.log(mel_energy)
    mfcc_all = np.dot(log_mel, _DCT_MATRIX.T)

    # Drop c1 (index 0) to reduce shared laptop mic / room tilt bias
    mfcc_core = mfcc_all[:, 1:N_MFCC]

    # Spectral centroid & spread (kHz)
    mag_sum = np.sum(mag, axis=1, keepdims=True) + 1e-9
    centroid_khz = np.sum(mag * _FREQ_BINS[None, :], axis=1, keepdims=True) / mag_sum / 1000.0
    spread_khz = np.sqrt(
        np.sum(mag * ((_FREQ_BINS[None, :] / 1000.0 - centroid_khz) ** 2), axis=1, keepdims=True)
        / mag_sum
    )

    frame_matrix = np.hstack([mfcc_core, centroid_khz, spread_khz])
    mean_vec = np.mean(frame_matrix, axis=0)
    std_vec = np.maximum(np.std(frame_matrix, axis=0), 0.25)

    f0_median = _estimate_pitch_hz(raw_voiced)

    return {
        "mean": mean_vec.tolist(),
        "std": std_vec.tolist(),
        "f0_median": f0_median,
        "frame_count": int(len(voiced)),
    }


def extract_voice_embedding(wav_path):
    """Backward-compatible helper returning L2-normalized mean feature vector."""
    feats = extract_voice_features(wav_path)
    vec = np.asarray(feats["mean"], dtype=np.float64)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 1e-9 else vec


def cosine_similarity(vec_a, vec_b):
    a = np.asarray(vec_a, dtype=np.float64)
    b = np.asarray(vec_b, dtype=np.float64)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-9:
        return 0.0
    return float(np.dot(a, b) / denom)


def score_voice_match(probe_feats, enrolled_data):
    """
    Compute fused similarity score (0..1) combining:
    - Variance-normalized diagonal Mahalanobis similarity on vocal-tract features
    - Cosine similarity on c2..c18 + spectral shape
    - Harmonic pitch (F0) consistency check
    """
    probe_mean = np.asarray(probe_feats["mean"], dtype=np.float64)
    enroll_mean = np.asarray(enrolled_data["mean"], dtype=np.float64)
    enroll_std = np.maximum(np.asarray(enrolled_data["std"], dtype=np.float64), 0.25)

    z_dist = float(np.sqrt(np.mean(((probe_mean - enroll_mean) / enroll_std) ** 2)))
    z_sim = float(np.exp(-0.55 * (z_dist ** 2)))
    cos_sim = max(0.0, cosine_similarity(probe_mean, enroll_mean))

    f0_penalty = 0.0
    p_f0 = probe_feats.get("f0_median")
    e_f0 = enrolled_data.get("f0_median")
    if p_f0 and e_f0 and e_f0 > 0:
        f0_ratio = abs(p_f0 - e_f0) / e_f0
        if f0_ratio > 0.18:
            f0_penalty = min(0.45, (f0_ratio - 0.18) * 1.1)

    score = 0.60 * z_sim + 0.40 * cos_sim - f0_penalty
    return max(0.0, min(1.0, float(score)))


def _profile_file_path(shop_id, user_id):
    base = Path(current_app.instance_path) / "voice_profiles"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"shop_{shop_id}_user_{user_id}.json"


def enroll_user_voice(user, wav_path, reset_existing=False):
    """Extract and store a verified voice profile for the given user."""
    feats = extract_voice_features(wav_path)
    out_path = _profile_file_path(user.shop_id, user.id)

    existing = VoiceProfile.query.filter_by(user_id=user.id, is_verified=True).first()
    if not reset_existing and existing and Path(existing.embedding_path).is_file():
        try:
            old = json.loads(Path(existing.embedding_path).read_text(encoding="utf-8"))
            if "mean" in old and len(old["mean"]) == len(feats["mean"]):
                n = int(old.get("samples", 1))
                old_mean = np.asarray(old["mean"], dtype=np.float64)
                old_std = np.asarray(old["std"], dtype=np.float64)
                new_mean = np.asarray(feats["mean"], dtype=np.float64)
                new_std = np.asarray(feats["std"], dtype=np.float64)

                merged_mean = (old_mean * n + new_mean) / (n + 1)
                merged_std = np.sqrt((old_std ** 2 * n + new_std ** 2) / (n + 1))

                old_f0 = old.get("f0_median")
                new_f0 = feats.get("f0_median")
                if old_f0 and new_f0:
                    merged_f0 = (float(old_f0) * n + float(new_f0)) / (n + 1)
                else:
                    merged_f0 = new_f0 or old_f0

                feats = {
                    "mean": merged_mean.tolist(),
                    "std": merged_std.tolist(),
                    "f0_median": merged_f0,
                    "samples": n + 1,
                }
            else:
                feats["samples"] = 1
        except Exception:
            feats["samples"] = 1
    else:
        feats["samples"] = 1

    out_path.write_text(json.dumps(feats), encoding="utf-8")

    if existing:
        existing.embedding_path = str(out_path)
        existing.is_verified = True
    else:
        db.session.add(
            VoiceProfile(
                user_id=user.id,
                embedding_path=str(out_path),
                is_verified=True,
            )
        )
    db.session.commit()
    return feats["samples"]


def reset_user_voice(user_id):
    profiles = VoiceProfile.query.filter_by(user_id=user_id).all()
    for prof in profiles:
        p = Path(prof.embedding_path)
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
        db.session.delete(prof)
    db.session.commit()


def get_shop_verified_profiles(shop_id):
    return (
        VoiceProfile.query
        .join(User, VoiceProfile.user_id == User.id)
        .filter(
            User.shop_id == shop_id,
            User.is_active == True,
            VoiceProfile.is_verified == True,
        )
        .all()
    )


def verify_shop_speaker(shop_id, wav_path, threshold=DEFAULT_SIMILARITY_THRESHOLD):
    """
    Verify speaker against verified shop VoiceProfiles.
    If no voice profile is enrolled for the shop yet, returns authorized=True (unlocked).
    """
    profiles = get_shop_verified_profiles(shop_id)
    if not profiles:
        return {"enrolled": False, "authorized": True, "score": None}

    probe = extract_voice_features(wav_path)
    best_score = -1.0
    matched_user_id = None

    for prof in profiles:
        p = Path(prof.embedding_path)
        if not p.is_file():
            continue
        try:
            stored = json.loads(p.read_text(encoding="utf-8"))
            if "mean" not in stored or "std" not in stored:
                continue
            score = score_voice_match(probe, stored)
            if score > best_score:
                best_score = score
                matched_user_id = prof.user_id
        except Exception:
            continue

    if matched_user_id is None:
        return {"enrolled": False, "authorized": True, "score": None}

    return {
        "enrolled": True,
        "authorized": best_score >= threshold,
        "score": round(best_score, 4),
        "matched_user_id": matched_user_id,
    }
