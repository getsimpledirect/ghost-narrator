# MIT License
#
# Copyright (c) 2026 Ayush Naik
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Decode, validate, and atomically publish private voice references."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from app.core.exceptions import TTSEngineError
from app.domains.voices.provenance import (
    ReferenceProvenance,
    read_reference_provenance,
    write_reference_provenance,
)
from app.domains.voices.registry import reference_fingerprint
from app.domains.voices.validate import validate_reference_wav

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 4096
VOICE_FORMATS = {'wav': 'wav', 'mp3': 'mp3', 'm4a': 'mov'}
_MAX_DURATION_SECONDS = 120
_MIN_WAV_SAMPLE_RATE = 16000
_NORMALIZED_SAMPLE_RATE = 24000
_DECODER_TIMEOUT_SECONDS = 20


def _validate_wav_source(source: Path | BinaryIO) -> None:
    # Preserve the existing WAV sample-rate requirement before resampling.
    import soundfile as sf

    try:
        info = sf.info(source)
    except (OSError, RuntimeError) as exc:
        raise TTSEngineError('Cannot read WAV reference') from exc
    if info.format not in ('WAV', 'WAVEX', 'RF64') or info.samplerate < _MIN_WAV_SAMPLE_RATE:
        raise TTSEngineError('WAV references require at least a 16 kHz sample rate')


def _normalize(source: Path, dest: Path, source_format: str) -> None:
    if source_format == 'wav':
        _validate_wav_source(source)

    input_options = ['-enable_drefs', '0'] if source_format == 'm4a' else []
    try:
        subprocess.run(
            [
                'ffmpeg',
                '-nostdin',
                '-v',
                'error',
                '-xerror',
                '-y',
                '-protocol_whitelist',
                'file',
                '-threads',
                '1',
                *input_options,
                '-f',
                VOICE_FORMATS[source_format],
                '-i',
                str(source),
                '-map',
                '0:a:0',
                '-map_metadata',
                '-1',
                '-map_chapters',
                '-1',
                # Decode one extra second so the validator rejects overlong
                # inputs while the temporary PCM file stays bounded.
                '-t',
                str(_MAX_DURATION_SECONDS + 1),
                '-ac',
                '1',
                '-ar',
                str(_NORMALIZED_SAMPLE_RATE),
                '-c:a',
                'pcm_s16le',
                '-fflags',
                '+bitexact',
                '-f',
                'wav',
                str(dest),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=_DECODER_TIMEOUT_SECONDS,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise TTSEngineError('Could not decode reference audio') from exc


def _trim_m4a_padding(source: Path, normalized: Path) -> None:
    """Trim a bounded AAC frame overrun only when stream timing proves the limit."""
    import soundfile as sf

    with sf.SoundFile(normalized, mode='r+') as audio:
        if audio.frames <= _MAX_DURATION_SECONDS * audio.samplerate:
            return
        try:
            result = subprocess.run(
                [
                    'ffprobe',
                    '-v',
                    'error',
                    '-protocol_whitelist',
                    'file',
                    '-enable_drefs',
                    '0',
                    '-f',
                    'mov',
                    '-i',
                    str(source),
                    '-select_streams',
                    'a:0',
                    '-show_entries',
                    'stream=codec_name,duration_ts,time_base,sample_rate',
                    '-of',
                    'json',
                ],
                capture_output=True,
                text=True,
                timeout=_DECODER_TIMEOUT_SECONDS,
                check=True,
            )
            stream = json.loads(result.stdout)['streams'][0]
            if stream['codec_name'] != 'aac':
                return
            source_rate = int(stream['sample_rate'])
            duration = int(stream['duration_ts']) * Fraction(stream['time_base'])
            if source_rate <= 0 or not 0 < duration <= _MAX_DURATION_SECONDS:
                return
            content_frames = int(duration * audio.samplerate)
            # An AAC frame contains 1024 samples before resampling.
            max_padding = (1024 * audio.samplerate + source_rate - 1) // source_rate
            if 0 < audio.frames - content_frames <= max_padding:
                audio.truncate(content_frames)
        except (
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            ZeroDivisionError,
        ):
            # Missing or invalid timing does not relax the decoded-duration check.
            return


def _same_legacy_wav_receipt(path: Path, source_sha256: str) -> str | None:
    """Keep an existing byte-identical legacy WAV and its queued reference ID."""
    try:
        audio = path.open('rb')
    except FileNotFoundError:
        return None
    with audio:
        if hashlib.file_digest(audio, 'sha256').hexdigest() != source_sha256:
            return None
        try:
            if read_reference_provenance(audio) is not None:
                return None
        except ValueError:
            return None
        audio.seek(0)
        _validate_wav_source(audio)
        audio.seek(0)
        if validate_reference_wav(audio):
            raise TTSEngineError('Reference failed audio quality validation')
        audio.seek(0)
        return reference_fingerprint(audio)


def validate_and_save(
    source_path: Path,
    dest_path: Path,
    *,
    overwrite: bool = True,
    source_format: str = 'wav',
    consent_attested: bool = False,
    transcript: str = '',
) -> str:
    """Normalize into a private staged file, then publish audio and provenance together."""
    if source_format not in VOICE_FORMATS or source_path.stat().st_size > MAX_UPLOAD_BYTES:
        raise TTSEngineError('Reference format or size is outside the supported bounds')
    if not consent_attested and (source_format != 'wav' or transcript):
        raise TTSEngineError('Voice consent is required')
    if len(transcript.encode()) > MAX_TRANSCRIPT_BYTES:
        raise TTSEngineError('Reference transcript is too large')
    with source_path.open('rb') as original:
        source_sha256 = hashlib.file_digest(original, 'sha256').hexdigest()
    if overwrite and source_format == 'wav' and not consent_attested and not transcript:
        if receipt := _same_legacy_wav_receipt(dest_path, source_sha256):
            return receipt
    dest_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dest_path.parent, delete=False) as staged:
        staged_path = Path(staged.name)
    try:
        _normalize(source_path, staged_path, source_format)
        if source_format == 'm4a':
            _trim_m4a_padding(source_path, staged_path)
        if validate_reference_wav(str(staged_path)):
            raise TTSEngineError('Reference failed audio quality validation')
        write_reference_provenance(
            staged_path,
            ReferenceProvenance(source_format, source_sha256, consent_attested, transcript),
        )
        staged_path.chmod(0o600)
        with staged_path.open('rb') as audio:
            reference_id = reference_fingerprint(audio, transcript)
        if overwrite:
            staged_path.replace(dest_path)
        else:
            dest_path.hardlink_to(staged_path)
    finally:
        staged_path.unlink(missing_ok=True)
    logger.info('A private voice reference was saved from a %s upload.', source_format.upper())
    return reference_id
