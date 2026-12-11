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

"""
Voice management domain.

Manages voice profiles under a voices/ directory.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.domains.voices.provenance import read_reference_provenance


@dataclass(frozen=True)
class VoiceReference:
    profile: str
    path: Path
    reference_id: str
    transcript: str


class InvalidReferenceError(ValueError):
    """The reference audio failed validation."""


class VoiceRegistry:
    """Manages voice profiles under a voices/ directory.

    Structure:
        voices/default/reference.wav   → profile "default" (preferred)
        voices/reference.wav           → profile "default" (backward-compat fallback)
        voices/profiles/<name>.wav     → named profile "<name>"
    """

    _VALID_NAME_PATTERN = re.compile(r'[a-zA-Z0-9_-]{1,100}')

    def __init__(self, voices_dir: Path, default_path: Path | None = None) -> None:
        self._voices_dir = voices_dir
        self._profiles_dir = voices_dir / 'profiles'
        self._default_path = default_path or voices_dir / 'default' / 'reference.wav'

    def _validate_name(self, name: str) -> None:
        """Validate that a profile name is alphanumeric (hyphens/underscores allowed)."""
        if not self._VALID_NAME_PATTERN.fullmatch(name):
            raise ValueError('Profile name must be alphanumeric (hyphens/underscores allowed)')

    def resolve(self, profile_name: str) -> Path:
        """Return Path to the WAV file for profile_name. Raises FileNotFoundError if not found."""
        if profile_name == 'default':
            new_path = self._default_path
            if new_path.is_file():
                return new_path
            fallback = self._voices_dir / 'reference.wav'
            if new_path == self._voices_dir / 'default' / 'reference.wav' and fallback.is_file():
                return fallback
            raise FileNotFoundError(
                'Voice profile not found: default. '
                'Place a reference.wav in voices/default/ or voices/'
            )
        self._validate_name(profile_name)
        path = self._profiles_dir / f'{profile_name}.wav'
        if not path.is_file():
            raise FileNotFoundError(f'Voice profile not found: {profile_name}')
        return path

    def identify(
        self, profile: str, *, snapshot: Path | None = None, validate: bool = False
    ) -> VoiceReference:
        """Hash the audio and the transcript used to build its clone prompt."""
        from app.config import VOICE_SAMPLE_REF_TEXT

        source = self.resolve(profile)
        transcript = VOICE_SAMPLE_REF_TEXT if profile == 'default' else ''
        if snapshot is not None:
            with source.open('rb') as original, open(snapshot, 'wb', opener=_private_open) as dest:
                shutil.copyfileobj(original, dest)
        path = snapshot or source
        with path.open('rb') as audio:
            if profile != 'default':
                try:
                    provenance = read_reference_provenance(audio)
                except ValueError as exc:
                    raise InvalidReferenceError('Reference provenance failed validation') from exc
                if provenance is not None:
                    transcript = provenance.transcript
            audio.seek(0)
            if validate:
                from app.domains.voices.validate import validate_reference_wav

                if validate_reference_wav(audio):
                    raise InvalidReferenceError('Reference WAV failed audio validation')
                audio.seek(0)
            reference_id = reference_fingerprint(audio, transcript)
        return VoiceReference(profile, path, reference_id, transcript)

    def has_references(self) -> bool:
        try:
            self.resolve('default')
        except FileNotFoundError:
            return any(p.is_file() for p in self._profiles_dir.glob('*.wav'))
        return True

    def profile_path(self, name: str) -> Path:
        """Return the path where a named profile WAV should be stored."""
        self._validate_name(name)
        self._profiles_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self._profiles_dir / f'{name}.wav'

    def list_profiles(self) -> list[str]:
        """Return list of available profile names including 'default'."""
        profiles = ['default']
        if self._profiles_dir.exists():
            profiles += sorted(p.stem for p in self._profiles_dir.glob('*.wav') if p.is_file())
        return profiles

    def delete_profile(self, profile_name: str) -> None:
        """Delete a named profile. Raises ValueError if trying to delete 'default'."""
        if profile_name == 'default':
            raise ValueError('Cannot delete the default voice profile')
        self._validate_name(profile_name)
        path = self.resolve(profile_name)
        path.unlink(missing_ok=True)


def reference_fingerprint(audio: BinaryIO, transcript: str = '') -> str:
    digest = hashlib.file_digest(audio, 'sha256')
    return hashlib.sha256(digest.digest() + transcript.encode('utf-8')).hexdigest()


def _private_open(path: str, flags: int) -> int:
    import os

    return os.open(path, flags, 0o600)


def get_voice_registry() -> VoiceRegistry:
    from app.config import VOICE_SAMPLE_PATH

    path = Path(VOICE_SAMPLE_PATH)
    return VoiceRegistry(path.parent.parent, default_path=path)
