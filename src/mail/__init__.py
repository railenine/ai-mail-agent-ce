"""Mail package for IMAP monitoring and email processing."""

__all__ = ["IMAPClient", "EmailMonitor"]


def __getattr__(name: str):
    if name == "IMAPClient":
        from src.mail.imap_client import IMAPClient

        return IMAPClient
    if name == "EmailMonitor":
        from src.mail.monitor import EmailMonitor

        return EmailMonitor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
