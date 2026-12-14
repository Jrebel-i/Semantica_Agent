"""AEAD encryption, HKDF key derivation, and masking helpers for credential storage."""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError

_KEK_SALT = b"semantica-agent-credential-vault-v1"
_SIGNED_LINK_SALT = b"semantica-agent-signed-link-v1"


def derive_kek(material: str, version: str) -> bytes:
    """Derive a 256-bit AES-GCM Key Encryption Key for the specified version."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_KEK_SALT,
        info=f"semantica:credential-kek:{version}".encode(),
    )
    return hkdf.derive(material.encode("utf-8"))


def derive_signed_link_subkey(material: str, version: str) -> bytes:
    """Derive a domain-separated subkey for signed links, distinct from encryption KEKs."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_SIGNED_LINK_SALT,
        info=f"semantica:signed-link-subkey:{version}".encode(),
    )
    return hkdf.derive(material.encode("utf-8"))


def build_aad(
    *,
    owner_type: str,
    owner_id: str,
    purpose: str,
    key_version: str,
) -> bytes:
    """Construct canonical AEAD Associated Data binding owner, purpose, and key version."""
    return (
        f"v1|owner_type={owner_type}|owner_id={owner_id}"
        f"|purpose={purpose}|key_version={key_version}"
    ).encode()


def mask_secret(secret: str) -> str:
    """Return a non-reversible masked representation safe for API responses and UI."""
    cleaned = secret.strip()
    if len(cleaned) >= 10:
        return f"{cleaned[:3]}••••{cleaned[-4:]}"
    return "••••••••"


def encrypt_secret(
    plaintext: str,
    *,
    settings: Settings,
    owner_type: str,
    owner_id: str,
    purpose: str,
    key_version: str | None = None,
) -> tuple[str, str, str]:
    """Encrypt plaintext secret using AES-256-GCM with fresh 96-bit nonce and bound AAD."""
    resolved_version = key_version or settings.credential_active_key_version
    materials = settings.parsed_credential_master_key_materials
    material = materials.get(resolved_version)
    if not material:
        raise AppError(
            status_code=500,
            code="CREDENTIAL_KEK_UNAVAILABLE",
            message=f"Encryption master key version '{resolved_version}' is not configured",
        )
    kek = derive_kek(material, resolved_version)
    nonce = os.urandom(12)
    aad = build_aad(
        owner_type=owner_type,
        owner_id=owner_id,
        purpose=purpose,
        key_version=resolved_version,
    )
    ciphertext = AESGCM(kek).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return (
        resolved_version,
        base64.b64encode(nonce).decode("ascii"),
        base64.b64encode(ciphertext).decode("ascii"),
    )


def decrypt_secret(
    *,
    settings: Settings,
    owner_type: str,
    owner_id: str,
    purpose: str,
    key_version: str,
    nonce_b64: str,
    ciphertext_b64: str,
) -> str:
    """Decrypt secret and verify ownership/purpose/version via AES-GCM tag & AAD."""
    materials = settings.parsed_credential_master_key_materials
    material = materials.get(key_version)
    if not material:
        raise AppError(
            status_code=500,
            code="CREDENTIAL_INTEGRITY_ERROR",
            message="Credential decryption or integrity verification failed",
        )
    try:
        nonce = base64.b64decode(nonce_b64.encode("ascii"), validate=True)
        ciphertext = base64.b64decode(ciphertext_b64.encode("ascii"), validate=True)
        kek = derive_kek(material, key_version)
        aad = build_aad(
            owner_type=owner_type,
            owner_id=owner_id,
            purpose=purpose,
            key_version=key_version,
        )
        raw = AESGCM(kek).decrypt(nonce, ciphertext, aad)
        return raw.decode("utf-8")
    except (InvalidTag, ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise AppError(
            status_code=500,
            code="CREDENTIAL_INTEGRITY_ERROR",
            message="Credential decryption or integrity verification failed",
        ) from exc
