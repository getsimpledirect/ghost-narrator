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

"""Private provenance embedded in the WAV so replacement is atomic."""

from __future__ import annotations

import json
import struct
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

_CHUNK = b'vNR1'
_MAX_PROVENANCE_BYTES = 32 * 1024


@dataclass(frozen=True)
class ReferenceProvenance:
    source_format: str
    source_sha256: str
    consent_attested: bool
    transcript: str


def write_reference_provenance(path: Path, provenance: ReferenceProvenance) -> None:
    payload = json.dumps(asdict(provenance), ensure_ascii=False, separators=(',', ':')).encode()
    if len(payload) > _MAX_PROVENANCE_BYTES:
        raise ValueError('Reference provenance is too large')
    with path.open('r+b') as audio:
        header = audio.read(12)
        if len(header) != 12 or header[:4] != b'RIFF' or header[8:] != b'WAVE':
            raise ValueError('Expected normalized RIFF WAV')
        audio.seek(0, 2)
        audio.write(_CHUNK + struct.pack('<I', len(payload)) + payload)
        if len(payload) % 2:
            audio.write(bytes(1))
        size = audio.tell() - 8
        audio.seek(4)
        audio.write(struct.pack('<I', size))


def read_reference_provenance(audio: BinaryIO) -> ReferenceProvenance | None:
    """Read metadata from the same open file as audio validation and hashing."""
    audio.seek(0)
    header = audio.read(12)
    if len(header) != 12 or header[:4] != b'RIFF' or header[8:] != b'WAVE':
        return None
    riff_end = struct.unpack('<I', header[4:8])[0] + 8
    while audio.tell() + 8 <= riff_end:
        chunk_header = audio.read(8)
        if len(chunk_header) != 8:
            return None
        tag, size = struct.unpack('<4sI', chunk_header)
        end = audio.tell() + size + size % 2
        if tag == _CHUNK:
            if size > _MAX_PROVENANCE_BYTES or end > riff_end:
                raise ValueError('Invalid reference provenance size')
            try:
                data = json.loads(audio.read(size))
                result = ReferenceProvenance(**data)
                if not (
                    isinstance(result.transcript, str)
                    and isinstance(result.consent_attested, bool)
                    and result.source_format in ('wav', 'mp3', 'm4a')
                    and isinstance(result.source_sha256, str)
                    and len(result.source_sha256) == 64
                ):
                    raise ValueError('Invalid reference provenance fields')
            except (TypeError, ValueError) as exc:
                raise ValueError('Invalid reference provenance') from exc
            return result
        audio.seek(end)
    return None
