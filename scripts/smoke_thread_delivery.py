"""Exercise SMTP delivery and the IMAP sent archive on a disposable loopback network.

Build: docker build --target test -t panel-test .
Run: python scripts/smoke_thread_delivery.py panel-test
Requires Docker and the Dovecot, Mailpit and nginx images listed below.
"""

import secrets
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOVECOT = "dovecot/dovecot:2.3.21.1"
MAILPIT = "axllent/mailpit@sha256:81370195cd4a0eab9604d17c2617a7525b0486f9365555253b6c5376c6350f1a"
NGINX = "nginx@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3"


def docker(*args):
    if subprocess.run(["docker", *args]).returncode:
        raise SystemExit("Disposable delivery test failed")


def main(panel):
    prefix = "compose-smoke-" + secrets.token_hex(5)
    imap, smtp, proxy = prefix + "-imap", prefix + "-smtp", prefix + "-proxy"
    password = secrets.token_hex(16)
    started = []
    with tempfile.TemporaryDirectory() as temp:
        fixture = Path(temp)
        mount = f"type=bind,source={fixture},target=/fixture"
        (fixture/"nginx.conf").write_text("""
events {}
http {
    access_log off;
    server {
        listen 127.0.0.1:8443 ssl;
        ssl_certificate /fixture/cert.pem;
        ssl_certificate_key /fixture/key.pem;
        location / {
            include /test-deploy/compose-upload.nginx.conf;
            proxy_pass http://127.0.0.1:8000;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto $scheme;
        }
    }
}
""", encoding="ascii")
        (fixture/"dovecot.conf").write_text(f"""
protocols = imap
listen = 127.0.0.1
ssl = required
ssl_cert = </fixture/cert.pem
ssl_key = </fixture/key.pem
mail_home = /srv/mail/%u
mail_location = maildir:~/Mail
first_valid_uid = 1000
last_valid_uid = 1000
passdb {{
  driver = static
  args = password={password}
}}
userdb {{
  driver = static
  args = uid=1000 gid=1000 home=/srv/mail/%u
}}
log_path = /dev/stderr
""", encoding="ascii")
        try:
            docker("run", "--rm", "--network", "none", "--mount", mount, "--entrypoint", "openssl",
                   DOVECOT, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                   "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                   "-keyout", "/fixture/key.pem", "-out", "/fixture/cert.pem")
            docker("run", "-d", "--rm", "--network", "none", "--name", imap,
                   "--tmpfs", "/srv/mail:rw,uid=1000,gid=1000,mode=0700", "--mount", mount+",readonly",
                   "--entrypoint", "dovecot", DOVECOT, "-F", "-c", "/fixture/dovecot.conf")
            started.append(imap)
            docker("run", "-d", "--rm", "--name", smtp, "--user", "0:0", "--network", "container:"+imap,
                   "--mount", mount+",readonly", "-e", "MP_SMTP_BIND_ADDR=127.0.0.1:587",
                   "-e", "MP_SMTP_REQUIRE_STARTTLS=true", "-e", "MP_SMTP_AUTH=smoke:"+password,
                   "-e", "MP_SMTP_TLS_CERT=/fixture/cert.pem", "-e", "MP_SMTP_TLS_KEY=/fixture/key.pem", MAILPIT)
            started.append(smtp)
            docker("run", "-d", "--rm", "--name", proxy, "--network", "container:"+imap,
                   "--mount", mount+",readonly",
                   "--mount", f"type=bind,source={ROOT / 'deploy'},target=/test-deploy,readonly",
                   "--entrypoint", "nginx", NGINX, "-c", "/fixture/nginx.conf", "-g", "daemon off;")
            started.append(proxy)
            options = {
                "TEST_THREAD_DELIVERY": "1", "SSL_CERT_FILE": "/fixture/cert.pem", "IMAP_ENABLED": "true",
                "IMAP_HOST": "127.0.0.1", "IMAP_PORT": "993", "IMAP_USER": "smoke", "IMAP_PASSWORD": password,
                "SMTP_HOST": "127.0.0.1", "SMTP_PORT": "587", "SMTP_USER": "smoke", "SMTP_PASSWORD": password,
                "SMTP_FROM_ADDRESS": "owner@example.org", "SMTP_SENT_FOLDER": "Sent", "SMTP_SENT_COPY_MODE": "append",
                "MAIL_STORAGE_PATH": "/tmp/mail", "DATABASE_URL": "sqlite+aiosqlite:////tmp/compose.db",
                "MAIL_SYNC_ON_START": "true", "DATABASE_USE_POSTGRES": "false", "APP_AUTH_ENABLED": "true",
                "APP_AUTH_USERNAME": "test-owner", "APP_AUTH_PASSWORD": secrets.token_hex(16),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            def run_test(filename, environment):
                env = [arg for key, value in environment.items() for arg in ("-e", key+"="+value)]
                docker("run", "--rm", "--network", "container:"+imap, "--mount", mount+",readonly",
                       "-w", "/app", *env, panel,
                       "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", filename)

            run_test("tests/test_thread_delivery.py", options)
            run_test("tests/test_message_trash_delivery.py", {
                **options, "TEST_MESSAGE_TRASH": "1", "IMAP_MOVE_ENABLED": "true", "IMAP_USER": "trash-smoke",
            })
            run_test("tests/test_marks_delivery.py", {
                **options, "TEST_MESSAGE_MARKS": "1", "IMAP_USER": "marks-smoke",
            })
            run_test("tests/test_unread_delivery.py", {
                **options, "TEST_INBOX_COUNTS": "1", "IMAP_USER": "unread-smoke",
            })
            run_test("tests/test_search_delivery.py", {
                **options, "TEST_PANEL_SEARCH": "1", "IMAP_USER": "search-smoke",
            })
            run_test("tests/test_folder_delivery.py", {
                **options, "TEST_PANEL_FOLDERS": "1", "IMAP_MOVE_ENABLED": "true", "IMAP_USER": "folder-smoke",
            })
            run_test("tests/test_archive_delta_delivery.py", {
                **options, "TEST_ARCHIVE_DELTA": "1", "IMAP_MOVE_ENABLED": "true", "IMAP_USER": "delta-smoke",
            })
            run_test("tests/test_filing_delivery.py", {
                **options, "TEST_IMAP_FILING": "1", "IMAP_MOVE_ENABLED": "true", "IMAP_USER": "filing-smoke",
            })
        finally:
            for name in reversed(started):
                docker("stop", name)


if __name__ == "__main__":
    main(sys.argv[1])
