"""Input and connection checks for the installation wizard. Never send or select a message."""
import asyncio
import calendar
import json
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from ipaddress import ip_address
import re
from typing import Literal
from urllib.parse import urlsplit

import aiosmtplib
import httpx
from pydantic import BaseModel, ConfigDict, Field

from src.mail.imap_client import IMAPClient
from src.mail.import_policy import ImportPolicy
from src.mail.sync_preferences import SyncPreferences


class Problem(Exception):
    def __init__(self, detail: str, field: str | None = None, status=400):
        self.payload = {"detail": detail, **({"field": field} if field else {})}
        self.status = status


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, str_max_length=1024)


def hostname(value: str, field: str):
    try:
        if "%" not in value:
            return str(ip_address(value))
    except ValueError:
        pass
    try:
        host = value.encode("idna").decode("ascii").lower()
        if 0 < len(host) <= 253 and not re.fullmatch(r"[0-9.]+", host) and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")):
            return host
    except UnicodeError:
        pass
    raise Problem("Укажите имя сервера без протокола, пути, порта и адреса почты.", field)


def check_email(value: str, field: str):
    try:
        address = Address(addr_spec=value)
        if (value.isascii() and address.addr_spec == value and address.domain and address.username
                and "." in address.domain and ":" not in value and len(value) <= 254):
            hostname(address.domain, field)
            return
    except (ValueError, IndexError, HeaderParseError):
        pass
    raise Problem("Проверьте адрес. Используйте латинские буквы и символы ASCII.", field)


def credential(value: str, field: str):
    if not value.strip() or not value.isprintable() or value in {"changeme", "your-mail-app-password"}:
        raise Problem("Проверьте учётные данные.", field)


class Owner(Form):
    name: str = Field(min_length=1, max_length=160)
    email: str
    password: str
    two: bool

    def check(self):
        credential(self.name, "name")
        check_email(self.email, "email")
        if not (self.password.isascii() and self.password.isprintable() and len(self.password.strip()) >= 16):
            raise Problem("Введите не менее 16 символов ASCII без учёта пробелов по краям.", "password")


class Mail(Form):
    box: str
    app: str
    imapHost: str
    imapPort: int
    imapLogin: str
    same: bool = True
    smtpHost: str = ""
    smtpPort: int = 465
    smtpTLS: Literal["TLS", "STARTTLS"] = "TLS"
    smtpLogin: str = ""
    smtpPass: str = ""
    smtpMethod: Literal["auto", "cram-md5"] = "auto"
    receiveOnly: bool = False
    allowMove: bool = False

    def incoming(self):
        check_email(self.box, "box")
        credential(self.app, "app")
        credential(self.imapLogin, "imapLogin")
        if self.imapLogin == "user@example.com" or self.imapHost == "imap.example.com":
            raise Problem("Замените пример реквизитами почтового сервера.", "imapHost")
        if not 1 <= self.imapPort <= 65535:
            raise Problem("Укажите порт от 1 до 65535.", "imapPort")
        return dict(imap_user=self.imapLogin, imap_password=self.app, imap_port=self.imapPort,
                    imap_host=hostname(self.imapHost, "imapHost"), smtp_from_address=self.box)

    def outgoing(self):
        if self.receiveOnly:
            return dict(smtp_host="", smtp_user="", smtp_password="")
        login, password = (self.imapLogin, self.app) if self.same else (self.smtpLogin, self.smtpPass)
        credential(login, "smtpLogin")
        credential(password, "smtpPass")
        if not 1 <= self.smtpPort <= 65535 or (self.smtpPort == 465) != (self.smtpTLS == "TLS"):
            raise Problem("Для порта 465 нужен TLS, для остальных портов — STARTTLS.", "smtpPort")
        if self.smtpHost == "smtp.example.com" or login == "user@example.com":
            raise Problem("Замените пример реквизитами почтового сервера.", "smtpHost")
        return dict(smtp_host=hostname(self.smtpHost, "smtpHost"), smtp_port=self.smtpPort,
                    smtp_user=login, smtp_password=password, smtp_auth_method=self.smtpMethod)


class MailProbe(Mail):
    only: Literal["imap", "smtp", "both"] = "both"


class Archive(Form):
    folders: list[str] = Field(max_length=4096)
    drafts: bool
    period: Literal["week", "month", "quarter", "year", "all"]
    interval: Literal[30, 60, 120, 300]
    reserve: Literal[2, 5, 10]

    def selection(self, catalog, free):
        if not self.folders and not (self.drafts and catalog["draftFolder"]):
            raise Problem("Выберите папки или отложите загрузку.")
        if not set(self.folders).issubset(catalog["folders"]) or (self.drafts and not catalog["draftFolder"]):
            raise Problem("Проверьте папки для загрузки.")
        if self.reserve >= free:
            raise Problem("Уменьшите резерв или отложите загрузку.", "reserve")
        today = datetime.now(UTC).date()
        since = None
        if self.period == "week":
            since = today - timedelta(days=7)
        elif self.period != "all":
            months = {"month": 1, "quarter": 3, "year": 12}[self.period]
            year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
            since = today.replace(year=year, month=month + 1,
                                  day=min(today.day, calendar.monthrange(year, month + 1)[1]))
        return (ImportPolicy(folders=self.folders, drafts=self.drafts, since=since),
                SyncPreferences(interval_seconds=self.interval, reserve_gb=self.reserve))


class HelperProbe(Form):
    assistant: str = ""
    apiKey: str = ""

    def connection(self, builtin):
        if not self.assistant:
            if not all(builtin):
                raise Problem("Серверный Hermes пока не подключён. Можно настроить его позже.")
            return builtin
        try:
            url = urlsplit(self.assistant)
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or url.query or url.fragment or "\\" in self.assistant or url.port == 0):
                raise ValueError()
            hostname(url.hostname, "assistant")
        except ValueError:
            raise Problem("Укажите HTTPS-адрес Hermes без ключей и параметров.", "assistant") from None
        if not self.apiKey.strip() or not self.apiKey.isascii() or not self.apiKey.isprintable():
            raise Problem("Укажите ключ отдельного Hermes.", "apiKey")
        return self.assistant.rstrip("/"), self.apiKey


class Helper(HelperProbe):
    bio: str = Field(default="", max_length=220)
    newMail: bool = False
    archive: bool = False

    @property
    def scope(self):
        if self.newMail:
            return "all" if self.archive else "new"
        return "archive" if self.archive else "off"


class Finish(Form):
    owner: Owner | None = None
    mail: Mail | None = None
    sync: Archive | None = None
    hermes: Helper | None = None


async def check_incoming(options):
    client = IMAPClient(options["imap_host"], options["imap_port"], options["imap_user"],
                        options["imap_password"], use_ssl=True)
    try:
        await client.connect(select_mailbox=False)
        folders = [f for f in await client.list_folders() if f.selectable and not f.folder_conflict]
        if len(folders) > 4096 or sum(len(f.path.encode()) for f in folders) > 800_000:
            raise Problem("Список папок слишком велик для настройки в браузере.")
        return dict(folders=[f.path for f in folders if f.kind != "drafts"],
                    delimiter=folders[0].delimiter if folders else None,
                    draftFolder=next((f.path for f in folders if f.kind == "drafts"), ""))
    finally:
        await client.disconnect(logout=False)


async def check_outgoing(options):
    tls = options["smtp_port"] == 465
    client = aiosmtplib.SMTP(hostname=options["smtp_host"], port=options["smtp_port"], use_tls=tls,
                             start_tls=not tls, validate_certs=True, timeout=12)
    try:
        await client.connect()
        if options["smtp_auth_method"] == "cram-md5":
            await client.ehlo()
        login = client.auth_crammd5 if options["smtp_auth_method"] == "cram-md5" else client.login
        await login(options["smtp_user"], options["smtp_password"])
    finally:
        client.close()


async def check_helper(url, key):
    # Discovery only. No prompts, addresses, profile or emails leave the panel here.
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        async with client.stream("GET", url.rstrip("/") + "/v1/models",
                                 headers={"Authorization": "Bearer " + key}) as response:
            if response.status_code != 200 or "json" not in response.headers.get("content-type", ""):
                raise Problem("Проверьте адрес и ключ Hermes. Настройку можно отложить.")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 256 * 1024:
                    raise Problem("Проверьте адрес сервера Hermes.")
                raw.extend(chunk)
            models = json.loads(raw)
            if not isinstance(models, dict) or not isinstance(models.get("data"), list) or "error" in models:
                raise Problem("Проверьте адрес и ключ Hermes. Настройку можно отложить.")


async def probe(operation, *args):
    try:
        async with asyncio.timeout(18):
            return await operation(*args)
    except Problem:
        raise
    except Exception:
        # Protocol exceptions may contain credentials, server banners or account names.
        return False
