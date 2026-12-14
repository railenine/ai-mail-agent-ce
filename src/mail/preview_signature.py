"""Stateless owner-action previews. Each action signs its own namespace."""
import base64
import hashlib
import hmac
import json

from src.config import settings
from src.mail.live_pdf import _signing_key


def packed(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def digest(value):
    return hashlib.sha256(packed(value)).hexdigest()


def signature(purpose, payload):
    # Keep previews issued with a strong deployment key valid across upgrades.
    secret = settings.secret_key
    key = secret.encode() if len(secret.strip()) >= 32 else _signing_key("owner-action-preview")
    return hmac.digest(key, purpose + payload, "sha256").hex()


def sign(purpose, claims):
    payload = base64.urlsafe_b64encode(packed(claims))
    return payload.decode() + "." + signature(purpose, payload)


def unpack(purpose, token):
    payload, supplied = token.encode("ascii").split(b".")
    if not hmac.compare_digest(supplied, signature(purpose, payload).encode()):
        raise ValueError("Invalid preview")
    return json.loads(base64.urlsafe_b64decode(payload))
