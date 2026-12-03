"""Platform callback cryptography: WeCom AES/SHA1 + QQ Ed25519.

Roundtrips and fail-closed behavior — the webhook router rejects anything
these functions return False / raise on.
"""
from __future__ import annotations

import base64
import hashlib
import os

import pytest

from api.services import channel_crypto


def _aes_key() -> str:
    """A real WeCom encoding_aes_key: base64(32 bytes) minus padding (43 chars)."""
    return base64.b64encode(os.urandom(32)).decode().rstrip("=")


# ── WeCom ─────────────────────────────────────────────────────────────────────

def test_wecom_encrypt_decrypt_roundtrip():
    aes = _aes_key()
    plain = channel_crypto.wecom_encrypt(aes, "hello 群消息 @bot", "ww1234567890")
    out = channel_crypto.wecom_decrypt(aes, plain, "ww1234567890")
    assert out == "hello 群消息 @bot"


def test_wecom_decrypt_rejects_wrong_receiveid():
    """A payload encrypted for another corpid must not decrypt here."""
    aes = _aes_key()
    plain = channel_crypto.wecom_encrypt(aes, "msg", "wwCORPID")
    with pytest.raises(ValueError, match="receiveid"):
        channel_crypto.wecom_decrypt(aes, plain, "wwOTHER")


def test_wecom_decrypt_rejects_garbage():
    aes = _aes_key()
    with pytest.raises(ValueError):
        channel_crypto.wecom_decrypt(aes, base64.b64encode(b"short").decode(), "x")


def test_wecom_signature_pass_and_fail():
    aes = _aes_key()
    encrypt = channel_crypto.wecom_encrypt(aes, "msg", "ww1")
    items = sorted(["tok", "1700000000", "nonce", encrypt])
    good = hashlib.sha1("".join(items).encode()).hexdigest()
    assert channel_crypto.wecom_check_signature(
        "tok", "1700000000", "nonce", encrypt, good
    )
    assert not channel_crypto.wecom_check_signature(
        "tok", "1700000000", "nonce", encrypt, "0" * 40
    )
    assert not channel_crypto.wecom_check_signature(
        "wrong-token", "1700000000", "nonce", encrypt, good
    )


def test_wecom_check_and_decrypt_happy_path():
    aes = _aes_key()
    encrypt = channel_crypto.wecom_encrypt(aes, "payload", "ww1")
    items = sorted(["tok", "1", "n", encrypt])
    sig = hashlib.sha1("".join(items).encode()).hexdigest()
    out = channel_crypto.wecom_check_and_decrypt(
        aes, "tok", "1", "n", encrypt, sig, "ww1"
    )
    assert out == "payload"


def test_wecom_check_and_decrypt_bad_signature_fails_before_decrypt():
    aes = _aes_key()
    encrypt = channel_crypto.wecom_encrypt(aes, "payload", "ww1")
    with pytest.raises(ValueError, match="signature"):
        channel_crypto.wecom_check_and_decrypt(
            aes, "tok", "1", "n", encrypt, "f" * 40, "ww1"
        )


def test_wecom_aes_key_length_guard():
    with pytest.raises(ValueError, match="32 bytes"):
        channel_crypto._wecom_aes_key(base64.b64encode(b"tooshort").decode())


# ── QQ ────────────────────────────────────────────────────────────────────────

def test_qq_signature_verify_and_reject():
    priv, pub = channel_crypto.generate_qq_keypair()
    body = b'{"t":"GROUP_AT_MESSAGE_CREATE","content":"@bot hi"}'
    sig = channel_crypto.sign_qq_message(priv, "1700000000", "nonce1", body)
    assert channel_crypto.verify_qq_signature(pub, "1700000000", "nonce1", body, sig)
    # Tampered body / wrong nonce / wrong key all fail closed.
    assert not channel_crypto.verify_qq_signature(
        pub, "1700000000", "nonce1", b"other", sig
    )
    assert not channel_crypto.verify_qq_signature(
        pub, "1700000000", "other-nonce", body, sig
    )
    _, other_pub = channel_crypto.generate_qq_keypair()
    assert not channel_crypto.verify_qq_signature(
        other_pub, "1700000000", "nonce1", body, sig
    )


def test_qq_signature_rejects_malformed_inputs():
    _, pub = channel_crypto.generate_qq_keypair()
    assert not channel_crypto.verify_qq_signature(
        pub, "1", "n", b"x", "not-base64!!"
    )
    assert not channel_crypto.verify_qq_signature(
        "!!!not-a-key!!!", "1", "n", b"x", "AAAA"
    )


def test_qq_url_challenge_roundtrip():
    priv, pub = channel_crypto.generate_qq_keypair()
    sig = channel_crypto.sign_qq_message(priv, "9", "n", b"echostr-value")
    assert channel_crypto.verify_qq_url_challenge(pub, "9", "n", "echostr-value", sig)
    assert not channel_crypto.verify_qq_url_challenge(pub, "9", "n", "other", sig)
