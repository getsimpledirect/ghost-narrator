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
Custom exceptions for TTS service.

This module defines domain-specific exceptions that provide clear error
semantics throughout the application.
"""

from __future__ import annotations

from typing import Optional


class TTSServiceError(Exception):
    """Base exception for all TTS service errors."""

    def __init__(self, message: str, details: Optional[str] = None) -> None:
        self.message = message
        self.details = details
        super().__init__(self.message)

    def __str__(self) -> str:
        if self.details:
            return f'{self.message}: {self.details}'
        return self.message


class TTSEngineError(TTSServiceError):
    """Raised when the TTS engine fails to initialize or process audio."""

    pass


class SynthesisError(TTSServiceError):
    """Raised when audio synthesis fails for a text chunk."""

    pass


class AudioProcessingError(TTSServiceError):
    """Raised when audio concatenation or processing fails."""

    pass


class StorageError(TTSServiceError):
    """Raised when file storage operations fail (local or GCS)."""

    pass


class StorageUploadError(StorageError):
    """Raised when any storage backend upload fails."""

    pass


# Backward-compatible alias
GCSUploadError = StorageUploadError


class JobNotFoundError(TTSServiceError):
    """Raised when a requested job does not exist."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f'Job not found: {job_id}')


class JobAlreadyExistsError(TTSServiceError):
    """Raised when attempting to create a job that already exists."""

    def __init__(self, job_id: str, status: str) -> None:
        self.job_id = job_id
        self.status = status
        super().__init__(f'Job already exists with status: {status}')


class JobStoreError(TTSServiceError):
    """Raised when job store operations fail."""

    pass


class ValidationError(TTSServiceError):
    """Raised when input validation fails."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(message, details=f'field={field}')


class VoiceSampleNotFoundError(TTSServiceError):
    """Raised when the voice sample file is not available."""

    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f'Voice sample not found at {path}')


class NotificationError(TTSServiceError):
    """Raised when webhook notification fails."""

    def __init__(self, url: str, message: str) -> None:
        self.url = url
        super().__init__(message, details=f'url={url}')


class JobDeletedError(TTSServiceError):
    """Raised when a job is explicitly deleted while processing."""

    pass


class NarrationError(TTSServiceError):
    """Narration-related errors (LLM, text transformation)."""

    pass


class ConfigurationError(TTSServiceError):
    """Configuration-related errors."""

    pass


class HardwareError(TTSServiceError):
    """Hardware detection or allocation errors."""

    pass


class ExternalServiceError(TTSServiceError):
    """External service errors (n8n callbacks, Ghost API)."""

    pass


class JobCancelledError(TTSServiceError):
    """Job was cancelled."""

    pass


class ChunkExhaustedError(SynthesisError):
    """Raised when a chunk fails all retry attempts after quality validation.

    chunk_idx: zero-based index of the exhausted chunk in the synthesis batch.
    """

    def __init__(self, message: str, chunk_idx: int) -> None:
        self.chunk_idx = chunk_idx
        super().__init__(message, details=f'chunk_idx={chunk_idx}')


class VerificationUnavailableError(ChunkExhaustedError):
    """A required segment check could not be performed."""


class InvalidArtifactError(AudioProcessingError):
    """The final file is missing, invalid or undecodable."""
