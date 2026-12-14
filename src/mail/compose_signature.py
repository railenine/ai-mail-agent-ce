"""Insert the signature once, when a draft is created, so the owner can edit it."""

from src.db.compose_signature import ComposeSignature
from src.mail.message_marks import owner_key


async def signed_body(db, original_body: str = "") -> str:
    signature = await db.get(ComposeSignature, owner_key())
    if not signature or not signature.enabled or not signature.text:
        return original_body
    body = "\n\n-- \n" + signature.text
    return body + "\n\n" + original_body.lstrip("\n") if original_body else body
