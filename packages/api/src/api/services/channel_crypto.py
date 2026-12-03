"""Platform callback cryptography for QQ / WeCom channel webhooks.

Isolated so the exact signature schemes can be verified against official
docs and fixture-tested without touching the webhook router. All verify
functions fail closed (return False / raise) on any malformed input.
"""
from __future__ import annotations

import base64
import hashlib
import struct

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PublicKey,
    Ed25519PrivateKey,
)


# ---------------------------------------------------------------------------
# QQ official bot (q.qq.com) — Ed25519 over timestamp + nonce + body
# ---------------------------------------------------------------------------

def verify_qq_signature(
    public_key_b64: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    signature_b64: str,
) -> bool:
    """Verify a QQ webhook callback signature.

    QQ signs ``timestamp + nonce + raw_body`` with the Ed25519 keypair the
    bot registered at q.qq.com; the public key is base64 in the app config.
    Any malformed key/signature → False (reject).
    """
    try:
        pub = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key_b64, validate=True)
        )
        sig = base64.b64decode(signature_b64, validate=True)
        message = timestamp.encode() + nonce.encode() + body
        pub.verify(sig, message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def verify_qq_url_challenge(
    public_key_b64: str,
    timestamp: str,
    nonce: str,
    echostr: str,
    signature_b64: str,
) -> bool:
    """Verify QQ's URL-verification challenge (GET echostr) the same way."""
    try:
        pub = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key_b64, validate=True)
        )
        sig = base64.b64decode(signature_b64, validate=True)
        message = timestamp.encode() + nonce.encode() + echostr.encode()
        pub.verify(sig, message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def sign_qq_message(
    private_key_b64: str, timestamp: str, nonce: str, body: bytes
) -> str:
    """Produce a base64 Ed25519 signature (test fixture helper)."""
    priv = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(private_key_b64, validate=True)
    )
    return base64.b64encode(
        priv.sign(timestamp.encode() + nonce.encode() + body)
    ).decode()


def generate_qq_keypair() -> tuple[str, str]:
    """Return (private_b64, public_b64) for tests / key generation."""
    priv = Ed25519PrivateKey.generate()
    private_b64 = base64.b64encode(
        priv.private_bytes_raw()
    ).decode()
    public_b64 = base64.b64encode(
        priv.public_key().public_bytes_raw()
    ).decode()
    return private_b64, public_b64


# ---------------------------------------------------------------------------
# WeCom (企业微信) — SHA1 signature + AES-256-CBC payload
# ---------------------------------------------------------------------------

def wecom_check_signature(
    token: str, timestamp: str, nonce: str, encrypt: str, msg_signature: str
) -> bool:
    """sha1(sort(token, timestamp, nonce, encrypt)) compared in constant time."""
    items = sorted([token, timestamp, nonce, encrypt])
    digest = hashlib.sha1("".join(items).encode()).hexdigest()
    import hmac

    return hmac.compare_digest(digest, msg_signature)


def _wecom_aes_key(encoding_aes_key: str) -> bytes:
    # WeCom's encoding_aes_key is base64 of 32 bytes with the trailing '='
    # stripped (43 chars); pad to a multiple of 4 either way.
    key_b64 = encoding_aes_key
    key_b64 += "=" * (-len(key_b64) % 4)
    key = base64.b64decode(key_b64)
    if len(key) != 32:
        raise ValueError("encoding_aes_key must decode to 32 bytes")
    return key


def wecom_decrypt(encoding_aes_key: str, encrypt_b64: str, receive_id: str) -> str:
    """Decrypt a WeCom callback payload.

    Layout after AES-256-CBC + PKCS7 unpad:
        random(16) + msg_len(4, big-endian) + msg + receive_id
    Raises ValueError on bad padding / length / receiveid mismatch (fail closed).
    """
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes,
    )

    key = _wecom_aes_key(encoding_aes_key)
    iv = key[:16]
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = base64.b64decode(encrypt_b64)
    if len(padded) == 0 or len(padded) % 16 != 0:
        raise ValueError("invalid ciphertext length")
    plain = decryptor.update(padded) + decryptor.finalize()
    # PKCS7 unpad
    pad_len = plain[-1]
    if pad_len < 1 or pad_len > 16 or plain[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("invalid PKCS7 padding")
    plain = plain[:-pad_len]
    if len(plain) < 20:
        raise ValueError("payload too short")
    msg_len = struct.unpack(">I", plain[16:20])[0]
    msg = plain[20:20 + msg_len]
    receiveid = plain[20 + msg_len:].decode()
    if receiveid != receive_id:
        raise ValueError("receiveid mismatch")
    return msg.decode()


def wecom_encrypt(encoding_aes_key: str, msg: str, receive_id: str) -> str:
    """Encrypt a payload the way WeCom does (tests / reply echo)."""
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes,
    )

    key = _wecom_aes_key(encoding_aes_key)
    iv = key[:16]
    msg_bytes = msg.encode()
    receive_bytes = receive_id.encode()
    plain = (
        b"\x00" * 16
        + struct.pack(">I", len(msg_bytes))
        + msg_bytes
        + receive_bytes
    )
    # PKCS7 pads to the AES block size (16), pad value 1..16.
    pad_len = 16 - (len(plain) % 16)
    plain += bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = encryptor.update(plain) + encryptor.finalize()
    return base64.b64encode(ct).decode()


def wecom_check_and_decrypt(
    encoding_aes_key: str, token: str, timestamp: str, nonce: str,
    encrypt: str, msg_signature: str, receive_id: str,
) -> str:
    """Verify SHA1 signature then decrypt; raises ValueError on any failure."""
    if not wecom_check_signature(token, timestamp, nonce, encrypt, msg_signature):
        raise ValueError("signature mismatch")
    return wecom_decrypt(encoding_aes_key, encrypt, receive_id)
