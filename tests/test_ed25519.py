import os

import ed25519
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

# RFC 8032 Section 7.1 TEST 1-3
RFC_VECTORS = [
    (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
]


@pytest.mark.parametrize(("public", "message", "signature"), RFC_VECTORS)
def test_rfc_vectors(public, message, signature):
    assert ed25519.verify(bytes.fromhex(public), bytes.fromhex(message), bytes.fromhex(signature))


def _keypair():
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return private, public


@pytest.mark.parametrize("size", [0, 1, 64, 1000])
def test_matches_cryptography(size):
    private, public = _keypair()
    message = os.urandom(size)
    signature = private.sign(message)
    assert ed25519.verify(public, message, signature)
    assert not ed25519.verify(public, message + b"x", signature)


def test_rejects_tampered_signature_and_wrong_key():
    private, public = _keypair()
    _, other = _keypair()
    message = b"1700000000" + b'{"type":1}'
    signature = bytearray(private.sign(message))
    assert not ed25519.verify(other, message, bytes(signature))
    signature[10] ^= 1
    assert not ed25519.verify(public, message, bytes(signature))


def test_rejects_malformed_input():
    private, public = _keypair()
    signature = private.sign(b"m")
    assert not ed25519.verify(public[:31], b"m", signature)
    assert not ed25519.verify(public, b"m", signature[:63])
    # S >= L は不正
    s_too_large = signature[:32] + (ed25519.L).to_bytes(32, "little")
    assert not ed25519.verify(public, b"m", s_too_large)
