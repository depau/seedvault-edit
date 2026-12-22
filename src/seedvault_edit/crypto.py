"""Keys and file encoding of Seedvault's v2 app backup repository.

Format: https://github.com/seedvault-app/seedvault/blob/android17/doc/README.md
"""

import os
import struct
import unicodedata
from compression import zstd
from hashlib import pbkdf2_hmac, sha256

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF, HKDFExpand

VERSION = 2
AD = bytes([VERSION])

# Tink's AesGcmHkdfStreaming with a 256 bit key and 1 MiB ciphertext segments
SEGMENT = 1 << 20
TAG = 16
SALT = 32
PREFIX = 7
HEADER = 1 + SALT + PREFIX


class DecryptError(Exception):
    """Wrong recovery code, or a damaged file."""


def stream_key(mnemonic: str) -> bytes:
    words = unicodedata.normalize("NFKD", " ".join(mnemonic.lower().split()))
    seed = pbkdf2_hmac("sha512", words.encode(), b"mnemonic", 2048)
    return HKDFExpand(SHA256(), 32, b"app backup stream key").derive(seed[32:])


def _segment_cipher(key: bytes, salt: bytes) -> AESGCM:
    return AESGCM(HKDF(SHA256(), 32, salt, AD).derive(key))


def _nonce(prefix: bytes, index: int, last: bool) -> bytes:
    return prefix + struct.pack(">IB", index, last)


def encrypt(key: bytes, plain: bytes) -> bytes:
    salt, prefix = os.urandom(SALT), os.urandom(PREFIX)
    cipher = _segment_cipher(key, salt)
    out = [bytes([HEADER]), salt, prefix]
    pos, index, room = 0, 0, SEGMENT - HEADER - TAG
    while True:
        end = pos + room
        last = end >= len(plain)
        out.append(cipher.encrypt(_nonce(prefix, index, last), plain[pos:end], None))
        if last:
            return b"".join(out)
        pos, index, room = end, index + 1, SEGMENT - TAG


def decrypt(key: bytes, data: bytes) -> bytes:
    if len(data) < HEADER + TAG or data[0] != HEADER:
        raise DecryptError("not an encrypted Seedvault file")
    prefix = data[1 + SALT : HEADER]
    cipher = _segment_cipher(key, data[1 : 1 + SALT])
    out = []
    pos, index, room = HEADER, 0, SEGMENT - HEADER
    while True:
        end = pos + room
        last = end >= len(data)
        try:
            out.append(cipher.decrypt(_nonce(prefix, index, last), data[pos:end], None))
        except InvalidTag as e:
            raise DecryptError("wrong recovery code or damaged file") from e
        if last:
            return b"".join(out)
        pos, index, room = end, index + 1, SEGMENT


def _padded(size: int) -> int:
    """Padmé, as Seedvault pads blobs: https://lbarman.ch/blog/padme/"""
    e = size.bit_length() - 1
    mask = (1 << (e - e.bit_length())) - 1
    return (size + mask) & ~mask


def encode(key: bytes, content: bytes, pad: bool) -> bytes:
    """Compress and encrypt the content of one repository file."""
    packed = zstd.compress(content)
    padding = os.urandom(_padded(len(packed)) - len(packed)) if pad else b""
    return AD + encrypt(key, struct.pack(">i", len(packed)) + packed + padding)


def decode(key: bytes, data: bytes, expected_sha256: str) -> bytes:
    """Verify, decrypt and decompress one repository file."""
    if sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f"{expected_sha256}: content does not match the file name")
    if data[0] != VERSION:
        raise ValueError(f"{expected_sha256}: unsupported format version {data[0]}")
    plain = decrypt(key, data[1:])
    (size,) = struct.unpack(">i", plain[:4])
    return zstd.decompress(plain[4 : 4 + size])
