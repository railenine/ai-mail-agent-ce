"""Offline first-run wizard for a fresh checkout. Uses only Python's standard library."""

from __future__ import annotations

import argparse
import base64
from email.errors import HeaderParseError
from email.headerregistry import Address
import getpass
import hmac
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
import warnings

ROOT = Path(__file__).resolve().parents[1]
HEADER = "# Created by scripts/setup_env.py. Private file. Do not commit or share."


def quoted(value: str) -> str:
    """One line with the same meaning in Compose and python-dotenv."""
    if not value.isprintable() and value:
        raise ValueError("Управляющие символы и переносы строк недопустимы.")
    # python-dotenv expands variable references even in single quotes.
    if "${" in value or ("$" in value and "\\" in value):
        raise ValueError("Такое сочетание $ со скобкой или обратной косой чертой несовместимо с .env.")
    if "\\" in value:
        return json.dumps(value, ensure_ascii=False)
    if re.fullmatch(r"[a-zA-Z0-9._:/@+-]*", value):
        return value
    return "'" + value.replace("'", "\\'") + "'"


def build_env(values: dict[str, str]) -> str:
    lines = [HEADER]
    for key, value in values.items():
        lines.append(f"{key}={quoted(value)}")
    return "\n".join(lines) + "\n"


def field(prompt, default="", *, check=None, hidden=False, optional=False):
    while True:
        label = f"{prompt} [{default}]" if default else prompt
        if hidden:
            value = getpass.getpass(label + ": ")
        else:
            value = input(label + ": ").strip() or default
        try:
            if not value.strip():
                if optional and not value:
                    return ""
                raise ValueError("Заполни поле.")
            quoted(value)
            return check(value) if check else value
        except ValueError as error:
            print(error)


def pick(prompt, choices, default):
    while True:
        answer = field(prompt, default).casefold()
        if answer in choices:
            return answer
        print("Варианты ответа — " + ", ".join(choices))


def yes(prompt):
    return pick(prompt + " (да/нет)", ("да", "д", "yes", "y", "нет", "н", "no", "n"), "нет") in {
        "да", "д", "yes", "y"
    }


def port(value):
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError("Введи номер порта от 1 до 65535.")
    return str(int(value))


def hostname(value):
    try:
        return str(ip_address(value))
    except ValueError:
        pass
    try:
        host = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        host = ""
    if (len(host) > 253 or re.fullmatch(r"[0-9.]+", host)
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in host.split("."))):
        raise ValueError("Укажи имя сервера без протокола, пути и порта.")
    return host


def proxy_ip(value):
    try:
        addr = ip_address(value)
        if not addr.is_unspecified and not addr.is_multicast and "%" not in value:
            return str(addr)
    except ValueError:
        pass
    raise ValueError("Введи конкретный IP-адрес прокси, видимый приложению.")


def email(value):
    try:
        addr = Address(addr_spec=value)
        if addr.username and addr.username.isascii() and addr.domain and value != "user@example.com":
            return Address(username=addr.username, domain=hostname(addr.domain)).addr_spec
    except (ValueError, HeaderParseError, IndexError, UnicodeError):
        pass
    raise ValueError("Укажи один адрес отправителя без имени.")


def login(value):
    if not value.isascii() or ":" in value or len(value) > 254:
        raise ValueError("Для панели нужен логин до 254 символов ASCII без двоеточия.")
    return value


def panel_password(value):
    if value == "generate-at-least-16-ascii-characters":
        raise ValueError("Замени пример собственным паролем.")
    if not value.isascii() or len(value.strip()) < 16 or len(value) > 1024:
        raise ValueError("Пароль панели должен содержать от 16 до 1024 символов ASCII.")
    return value


def mail_value(value):
    if value in {"user@example.com", "changeme", "your-mail-app-password"}:
        raise ValueError("Замени пример своим значением.")
    return value


def mail_host(value):
    host = hostname(value)
    if host in {"imap.example.com", "smtp.example.com"}:
        raise ValueError("Укажи сервер своего почтового провайдера.")
    return host


def totp_seed():
    # Match the panel's TOTP parameters without importing the configured app.
    print("Добавь новый ключ Base32 из менеджера паролей в приложение-аутентификатор.")
    print("Используй 32 символа A–Z и 2–7, TOTP, SHA-1, 6 цифр, период 30 секунд.")
    while True:
        key = field("Ключ (скрытый ввод)", hidden=True).upper()
        if not re.fullmatch("[A-Z2-7]{32}", key):
            print("Нужен ключ из 32 символов Base32.")
            continue
        code = field("Текущий код из приложения", hidden=True)
        if re.fullmatch("[0-9]{6}", code):
            step = int(time.time()) // 30
            for counter in (step, step - 1, step + 1):
                mac = hmac.digest(base64.b32decode(key), counter.to_bytes(8, "big"), "sha1")
                start = mac[-1] & 15
                number = int.from_bytes(mac[start:start+4], "big") & 0x7fffffff
                if hmac.compare_digest(code, f"{number % 1_000_000:06d}"):
                    return key
        print("Код не подошёл. Сверь время и ключ, затем введи их заново.")


def docker_settings():
    # Compose would otherwise share volumes between checkouts with the same directory name.
    return dict(COMPOSE_PROJECT_NAME="mail-" + secrets.token_hex(8),
                DATABASE_USE_POSTGRES="true", POSTGRES_HOST="db", POSTGRES_PORT="5432",
                POSTGRES_DB="mailagent", POSTGRES_USER="mailuser", POSTGRES_PASSWORD=secrets.token_urlsafe(32))


def installation(*, docker_install=False, web=False):
    print("\nУстановка · Настройка в браузере" if web else "\n1/5 · Установка")
    compose = docker_install or pick("1 — Docker Compose и PostgreSQL, 2 — Python и SQLite", ("1", "2"), "1") == "1"
    if compose and (os.environ.get("COMPOSE_PROJECT_NAME") or os.environ.get("COMPOSE_FILE")):
        raise FileExistsError("Обнаружены настройки Compose другого проекта.")
    values = {"APP_PORT": field("Локальный порт панели", "8000", check=port)}
    if compose:
        values.update(docker_settings())
    else:
        values.update(DATABASE_USE_POSTGRES="false", DATABASE_URL="sqlite+aiosqlite:///./mailagent.db")
    hosts = ["127.0.0.1", "localhost"]
    proxies = []
    print("По умолчанию доступ локальный или через SSH-туннель.")
    if yes("Есть настроенный обратный HTTPS-прокси с доменом"):
        hosts.append(field("Домен панели", check=hostname))
        proxies.append(field("IP доверенного прокси со стороны панели", check=proxy_ip))
    values.update(APP_ALLOWED_HOSTS=json.dumps(hosts), APP_TRUSTED_PROXIES=json.dumps(proxies))
    return values


def access(values):
    print("\n2/5 · Вход в панель")
    username = field("Логин панели", "admin", check=login)
    while True:
        password = field("Новый пароль панели (от 16 символов ASCII)", hidden=True, check=panel_password)
        if password == field("Повтори пароль", hidden=True):
            break
        print("Пароли не совпали. Введи заново.")
    seed = totp_seed() if yes("Включить подтверждение входа по коду TOTP") else ""
    values.update(APP_AUTH_ENABLED="true", APP_AUTH_USERNAME=username, APP_AUTH_PASSWORD=password,
                  APP_TOTP_REQUIRED=str(bool(seed)).lower(), APP_TOTP_SECRET=seed,
                  SECRET_KEY=secrets.token_urlsafe(32), DEBUG="false")


def mail_password(prompt, values):
    while True:
        password = field(prompt, hidden=True, check=mail_value)
        if password != values["APP_AUTH_PASSWORD"]:
            return password
        print("Используй разные пароли для почты и панели.")


def incoming(values):
    print("\n3/5 · Получение и архив")
    values.update(IMAP_ENABLED="false", IMAP_MOVE_ENABLED="false", MAIL_SYNC_ON_START="false")
    print("После запуска IMAP начнёт копировать письма из всех доступных папок. Проверь место на диске.")
    if not yes("Подключить ящик по IMAP с TLS"):
        return
    values.update(IMAP_ENABLED="true", MAIL_SYNC_ON_START="true",
                  IMAP_HOST=field("IMAP-сервер", check=mail_host),
                  IMAP_PORT=field("Порт IMAP с TLS", "993", check=port),
                  IMAP_USER=field("Логин IMAP", check=mail_value),
                  IMAP_PASSWORD=mail_password("Пароль IMAP или пароль приложения", values))
    if yes("Разрешить перемещение и удаление писем на IMAP из панели"):
        values["IMAP_MOVE_ENABLED"] = "true"


def outgoing(values):
    print("\n4/5 · Отправка")
    values.update(SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="")
    if values["IMAP_ENABLED"] != "true":
        print("Отправка пропущена. Для работы с отправленными письмами нужен IMAP.")
        return
    if not yes("Настроить отправку по SMTP"):
        return
    values["SMTP_HOST"] = field("SMTP-сервер", check=mail_host)
    values["SMTP_PORT"] = field("Порт SMTP (465 — TLS, остальные — STARTTLS)", "587", check=port)
    values["SMTP_USER"] = field("Логин SMTP", values["IMAP_USER"], check=mail_value)
    if yes("Использовать для SMTP тот же пароль, что и для IMAP"):
        values["SMTP_PASSWORD"] = values["IMAP_PASSWORD"]
    else:
        values["SMTP_PASSWORD"] = mail_password("Отдельный пароль SMTP", values)
    values["SMTP_AUTH_METHOD"] = pick("Метод SMTP (auto или cram-md5)", ("auto", "cram-md5"), "auto")
    try:
        sender = email(values["SMTP_USER"])
    except ValueError:
        sender = ""
    values["SMTP_FROM_ADDRESS"] = field("Адрес отправителя", sender, check=email)
    print("append — панель сохраняет копию, server — копию уже сохраняет провайдер.")
    values["SMTP_SENT_COPY_MODE"] = pick("Кто сохраняет отправленное письмо", ("append", "server"), "append")
    values["SMTP_SENT_FOLDER"] = field("Папка отправленных (Enter — автоматически)", optional=True)


def assistant(values):
    print("\n5/5 · ИИ")
    print("Hermes подключается отдельно. Провайдер и подписка выбираются в самом Hermes.")
    learn = yes("После подключения Hermes разрешить фоновый анализ старой и новой почты у его провайдера")
    values["HERMES_BACKGROUND_LEARNING_ENABLED"] = str(learn).lower()


def summary(values):
    compose = values["DATABASE_USE_POSTGRES"] == "true"
    hosts = json.loads(values["APP_ALLOWED_HOSTS"])
    print("\nПроверь перед сохранением")
    print("  Запуск —", "Docker Compose + PostgreSQL" if compose else "Python + SQLite")
    if compose:
        print("  Новый проект Docker —", values["COMPOSE_PROJECT_NAME"])
    print(f"  Панель — http://127.0.0.1:{values['APP_PORT']}/")
    if len(hosts) > 2:
        print("  HTTPS-прокси —", hosts[-1], "через", json.loads(values["APP_TRUSTED_PROXIES"])[0])
    print("  Вход — пароль" + (" и код TOTP" if values["APP_TOTP_SECRET"] else ""))
    if values["IMAP_ENABLED"] == "true":
        print(f"  Архив всех папок — {values['IMAP_HOST']}:{values['IMAP_PORT']}")
        print("  Перенос на IMAP —", "включён" if values["IMAP_MOVE_ENABLED"] == "true" else "выключен")
    else:
        print("  IMAP — выключен")
    if values["SMTP_HOST"]:
        print(f"  SMTP — {values['SMTP_HOST']}:{values['SMTP_PORT']}, {values['SMTP_AUTH_METHOD']}")
        print("  Копию сохраняет", "сервер" if values["SMTP_SENT_COPY_MODE"] == "server" else "панель")
    else:
        print("  SMTP — выключен")
    print("  Фоновый анализ после подключения Hermes —",
          "разрешён" if values["HERMES_BACKGROUND_LEARNING_ENABLED"] == "true" else "выключен")


def require_fresh(root):
    # lexists also catches dangling symlinks. Never open an existing configuration.
    if "APP_ENV_FILE" in os.environ or any(os.path.lexists(root / name) for name in (
            ".env", "mailagent.db", "mailagent.db-wal", "mailagent.db-shm", "mail-storage")):
        raise FileExistsError("Обнаружена конфигурация или данные предыдущей установки.")


def save_new(root, values):
    content = build_env(values)
    require_fresh(root)
    target = root / ".env"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                     prefix=".env.setup-", dir=root, delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            require_fresh(root)
            if os.name == "nt":
                # Windows rename fails if the destination appeared while prompting.
                os.rename(pending, target)
            else:
                # A normal POSIX rename could replace a concurrently created .env.
                os.link(pending, target)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)


def run(root, *, docker_install=False):
    require_fresh(root)
    print("AI Mail Agent · Первая настройка")
    print("Только для новой установки. Не используй существующие тома PostgreSQL или почтовый архив.")
    if docker_install:
        print("После подтверждения установщик запустит панель и PostgreSQL через Docker Compose.")
        print("При включённом IMAP сразу начнётся загрузка всех папок. Ctrl+C отменяет ввод.")
    else:
        print("Мастер не запускает сервисы и не подключается к почте. Ctrl+C отменяет ввод.")
    while True:
        values = installation(docker_install=docker_install)
        access(values)
        incoming(values)
        outgoing(values)
        assistant(values)
        summary(values)
        action = "сохранить .env и запустить Docker Compose" if docker_install else "сохранить новый .env"
        choice = pick(f"1 — {action}, 2 — заполнить заново, 0 — отменить", ("1", "2", "0"), "0")
        if choice == "0":
            print("Отменено. Настройки не записаны.")
            # The launcher must only start Compose after successful publication.
            return 2 if docker_install else 0
        if choice == "1":
            break
    save_new(root, values)
    print("\nФайл .env создан в корне проекта. Храни его в закрытом каталоге и не отправляй в чат.")
    print("Проверен формат параметров. Доступность серверов и пароли почты не проверялись.")
    if docker_install:
        print(f"Для отдельной установки Hermes используй сеть MAIL_HERMES_NETWORK={values['COMPOSE_PROJECT_NAME']}_hermes.")
        return 0
    print("Для запуска из корня проекта в чистом окружении выполни")
    if values["DATABASE_USE_POSTGRES"] == "true":
        project = values["COMPOSE_PROJECT_NAME"]
        print(f"docker compose -p {project} up -d --build --wait")
        print(f"Для отдельной установки Hermes используй сеть MAIL_HERMES_NETWORK={project}_hermes.")
        print("Инструкция для Hermes — deploy/hermes-mail/README.md")
    else:
        print("python -m venv .venv")
        print(r".\.venv\Scripts\Activate.ps1" if os.name == "nt" else ". .venv/bin/activate")
        print("python -m pip install -r requirements.txt")
        print("python -m uvicorn src.main:app --no-proxy-headers --host 127.0.0.1 --port " + values["APP_PORT"])
    print(f"Открой http://127.0.0.1:{values['APP_PORT']}/ и войди с выбранным логином и паролем.")
    if values["DATABASE_USE_POSTGRES"] == "false":
        print("Для подключения Hermes к Python потребуется отдельно доступный API Hermes.")
    return 0


def installation_code(key):
    issued = str(int(time.time() * 1000))
    mac = hmac.digest(bytes.fromhex(key), ("community-setup/v1:" + issued).encode(), "sha256")
    return issued + "-" + base64.urlsafe_b64encode(mac[:18]).decode("ascii")


def show_code(key):
    print("Одноразовый код установки на 2 часа. Введи его только в окне первоначальной настройки.")
    print(installation_code(key))


def web_settings(values):
    values.update(APP_SETUP_KEY=secrets.token_hex(32), APP_AUTH_ENABLED="true",
                  APP_AUTH_USERNAME="pending", APP_AUTH_PASSWORD=secrets.token_urlsafe(32),
                  SECRET_KEY=secrets.token_urlsafe(32), DEBUG="false", IMAP_ENABLED="false",
                  MAIL_SYNC_ON_START="false", SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="")
    return values


def prepare_web(root, docker_install):
    require_fresh(root)
    if os.environ.get("APP_SETUP_KEY"):
        raise FileExistsError()
    if docker_install:
        print("После завершения ввода будут запущены Community и PostgreSQL. Для отмены нажми Ctrl+C.")
    values = web_settings(installation(docker_install=docker_install, web=True))
    save_new(root, values)
    show_code(values["APP_SETUP_KEY"])
    print("После запуска открой http://127.0.0.1:" + values["APP_PORT"] + "/")
    if not docker_install:
        print("Запусти приложение по инструкции в README для выбранного способа установки.")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Первая настройка AI Mail Agent в новой папке проекта")
    parser.add_argument("--docker-install", action="store_true", help=argparse.SUPPRESS)
    web = parser.add_mutually_exclusive_group()
    web.add_argument("--web", action="store_true", help="Завершить настройку в браузере")
    web.add_argument("--show-code", action="store_true", help="Повторно показать код до создания владельца")
    args = parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            if args.web:
                return prepare_web(ROOT, args.docker_install)
            if args.show_code:
                path = ROOT / ".env"
                if path.is_file() and not path.is_symlink():
                    for line in path.read_text("utf-8").splitlines():
                        if re.fullmatch(r"APP_SETUP_KEY=[a-f0-9]{64}", line):
                            show_code(line.partition("=")[2])
                            return 0
                print("Установка через браузер не настроена.", file=sys.stderr)
                return 1
            return run(ROOT, docker_install=args.docker_install)
    except FileExistsError:
        print("Обнаружены .env, настройки окружения или данные установки. Мастер ничего не заменяет.",
              file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print("\nВвод прерван.", file=sys.stderr)
    except getpass.GetPassWarning:
        print("Для скрытого ввода паролей нужен интерактивный терминал.", file=sys.stderr)
    except (OSError, UnicodeError):
        print("Не удалось завершить настройку. Проверь терминал, доступ к папке и файловую систему.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
