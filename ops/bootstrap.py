#!/usr/bin/env python3
"""Idempotent project-scoped bootstrap for ColdRoute.

Generates into .secrets/<project>/:
- Development root CA and localhost TLS certificate
- Separate random passwords for PostgreSQL roles and RabbitMQ users
- Session secret, staging user passwords, and device credentials
- RabbitMQ definitions.json with least-privilege users, exchanges, queues
- PostgreSQL initialization SQL creating scoped runtime roles
- Non-secret project configuration env file

Refuses to overwrite existing secrets or certificates.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def _validate_project_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,40}", name):
        raise SystemExit(
            f"Invalid project name '{name}'. Use 2-41 chars: lowercase letters, digits, '-' or '_'."
        )
    return name


def _rabbit_password_hash(password: str) -> str:
    salt = os.urandom(4)
    digest = hashlib.sha256(salt + password.encode("utf-8")).digest()
    return base64.b64encode(salt + digest).decode("ascii")


def _write_once(path: Path, content: str | bytes, mode: int = 0o600) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8", newline="\n")
    else:
        path.write_bytes(content)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return True


def _find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    win_candidates = [
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\mingw64\bin\openssl.exe",
    ]
    for candidate in win_candidates:
        if Path(candidate).exists():
            return candidate
    return None


def _generate_certs_with_cryptography(secrets_dir: Path) -> None:
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    ca_key_path = secrets_dir / "ca.key"
    ca_crt_path = secrets_dir / "ca.crt"
    srv_key_path = secrets_dir / "server.key"
    srv_crt_path = secrets_dir / "server.crt"

    now = datetime.datetime.now(datetime.UTC)
    if not ca_key_path.exists() or not ca_crt_path.exists():
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "ColdRoute Dev Root CA"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ColdRoute Local Staging"),
            ]
        )
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        _write_once(
            ca_key_path,
            ca_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            ),
        )
        _write_once(ca_crt_path, ca_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)
    else:
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)  # type: ignore[assignment]
        ca_cert = x509.load_pem_x509_certificate(ca_crt_path.read_bytes())

    if not srv_key_path.exists() or not srv_crt_path.exists():
        srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        srv_name = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ColdRoute Local Staging"),
            ]
        )
        san = x509.SubjectAlternativeName(
            [
                x509.DNSName("localhost"),
                x509.DNSName("gateway"),
                x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                x509.IPAddress(ipaddress.IPv6Address("::1")),
            ]
        )
        srv_cert = (
            x509.CertificateBuilder()
            .subject_name(srv_name)
            .issuer_name(ca_cert.subject)
            .public_key(srv_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(san, critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        _write_once(
            srv_key_path,
            srv_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            ),
        )
        _write_once(srv_crt_path, srv_cert.public_bytes(serialization.Encoding.PEM), mode=0o644)


def _generate_certs_with_openssl(secrets_dir: Path, openssl_bin: str) -> None:
    ca_key = secrets_dir / "ca.key"
    ca_crt = secrets_dir / "ca.crt"
    srv_key = secrets_dir / "server.key"
    srv_csr = secrets_dir / "server.csr"
    srv_crt = secrets_dir / "server.crt"
    ext_file = secrets_dir / "server.ext"

    if not ca_key.exists() or not ca_crt.exists():
        subprocess.run(
            [
                openssl_bin,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(ca_key),
                "-out",
                str(ca_crt),
                "-days",
                "365",
                "-subj",
                "/CN=ColdRoute Dev Root CA/O=ColdRoute Local Staging",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign,digitalSignature",
                "-addext",
                "subjectKeyIdentifier=hash",
                "-addext",
                "authorityKeyIdentifier=keyid:always,issuer",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    if not srv_key.exists() or not srv_crt.exists():
        ext_file.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid,issuer\n"
            "subjectAltName=DNS:localhost,DNS:gateway,IP:127.0.0.1,IP:::1\n",
            encoding="utf-8",
            newline="\n",
        )
        subprocess.run(
            [
                openssl_bin,
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(srv_key),
                "-out",
                str(srv_csr),
                "-subj",
                "/CN=localhost/O=ColdRoute Local Staging",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                openssl_bin,
                "x509",
                "-req",
                "-in",
                str(srv_csr),
                "-CA",
                str(ca_crt),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-out",
                str(srv_crt),
                "-days",
                "365",
                "-extfile",
                str(ext_file),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        for tmp in (srv_csr, ext_file, secrets_dir / "ca.srl"):
            if tmp.exists():
                tmp.unlink()


def generate_certs(secrets_dir: Path) -> str:
    if (
        (secrets_dir / "ca.crt").exists()
        and (secrets_dir / "ca.key").exists()
        and (secrets_dir / "server.crt").exists()
        and (secrets_dir / "server.key").exists()
    ):
        return "existing"
    try:
        _generate_certs_with_cryptography(secrets_dir)
        return "cryptography"
    except ImportError:
        openssl_bin = _find_openssl()
        if not openssl_bin:
            raise SystemExit(
                "Neither Python 'cryptography' nor 'openssl' CLI was found. "
                "Install cryptography or Git for Windows OpenSSL and retry."
            )
        _generate_certs_with_openssl(secrets_dir, openssl_bin)
        return "openssl"


def build_rabbitmq_definitions(secrets_map: dict[str, str]) -> dict[str, Any]:
    return {
        "rabbit_version": "4.0",
        "users": [
            {
                "name": "coldroute_admin",
                "password_hash": _rabbit_password_hash(secrets_map["rmq_admin_password"]),
                "hashing_algorithm": "rabbit_password_hashing_sha256",
                "tags": ["administrator"],
            },
            {
                "name": "coldroute_relay",
                "password_hash": _rabbit_password_hash(secrets_map["rmq_relay_password"]),
                "hashing_algorithm": "rabbit_password_hashing_sha256",
                "tags": [],
            },
            {
                "name": "coldroute_rules",
                "password_hash": _rabbit_password_hash(secrets_map["rmq_rules_password"]),
                "hashing_algorithm": "rabbit_password_hashing_sha256",
                "tags": [],
            },
            {
                "name": "coldroute_monitor",
                "password_hash": _rabbit_password_hash(secrets_map["rmq_monitor_password"]),
                "hashing_algorithm": "rabbit_password_hashing_sha256",
                "tags": ["monitoring"],
            },
        ],
        "vhosts": [{"name": "/"}],
        "permissions": [
            {
                "user": "coldroute_admin",
                "vhost": "/",
                "configure": ".*",
                "write": ".*",
                "read": ".*",
            },
            {
                "user": "coldroute_relay",
                "vhost": "/",
                "configure": "^$",
                "write": r"^coldroute\.v1$",
                "read": "^$",
            },
            {
                "user": "coldroute_rules",
                "vhost": "/",
                "configure": "^$",
                "write": r"^coldroute\.(retry|parking)\.v1$",
                "read": r"^rules\.(v1|retry\.(5s|30s|120s)|parking\.v1)$",
            },
            {
                "user": "coldroute_monitor",
                "vhost": "/",
                "configure": "^$",
                "write": "^$",
                "read": r"^rules\.(v1|parking\.v1|retry\.(5s|30s|120s))$",
            },
        ],
        "exchanges": [
            {
                "name": "coldroute.v1",
                "vhost": "/",
                "type": "direct",
                "durable": True,
                "auto_delete": False,
                "internal": False,
                "arguments": {},
            },
            {
                "name": "coldroute.retry.v1",
                "vhost": "/",
                "type": "direct",
                "durable": True,
                "auto_delete": False,
                "internal": False,
                "arguments": {},
            },
            {
                "name": "coldroute.parking.v1",
                "vhost": "/",
                "type": "direct",
                "durable": True,
                "auto_delete": False,
                "internal": False,
                "arguments": {},
            },
        ],
        "queues": [
            {
                "name": "rules.v1",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": "classic"},
            },
            {
                "name": "rules.retry.5s",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "arguments": {
                    "x-queue-type": "classic",
                    "x-message-ttl": 5000,
                    "x-dead-letter-exchange": "coldroute.v1",
                    "x-dead-letter-routing-key": "reading.accepted.v1",
                },
            },
            {
                "name": "rules.retry.30s",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "arguments": {
                    "x-queue-type": "classic",
                    "x-message-ttl": 30000,
                    "x-dead-letter-exchange": "coldroute.v1",
                    "x-dead-letter-routing-key": "reading.accepted.v1",
                },
            },
            {
                "name": "rules.retry.120s",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "arguments": {
                    "x-queue-type": "classic",
                    "x-message-ttl": 120000,
                    "x-dead-letter-exchange": "coldroute.v1",
                    "x-dead-letter-routing-key": "reading.accepted.v1",
                },
            },
            {
                "name": "rules.parking.v1",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": "classic"},
            },
        ],
        "bindings": [
            {
                "source": "coldroute.v1",
                "vhost": "/",
                "destination": "rules.v1",
                "destination_type": "queue",
                "routing_key": "reading.accepted.v1",
                "arguments": {},
            },
            {
                "source": "coldroute.retry.v1",
                "vhost": "/",
                "destination": "rules.retry.5s",
                "destination_type": "queue",
                "routing_key": "retry.5s",
                "arguments": {},
            },
            {
                "source": "coldroute.retry.v1",
                "vhost": "/",
                "destination": "rules.retry.30s",
                "destination_type": "queue",
                "routing_key": "retry.30s",
                "arguments": {},
            },
            {
                "source": "coldroute.retry.v1",
                "vhost": "/",
                "destination": "rules.retry.120s",
                "destination_type": "queue",
                "routing_key": "retry.120s",
                "arguments": {},
            },
            {
                "source": "coldroute.parking.v1",
                "vhost": "/",
                "destination": "rules.parking.v1",
                "destination_type": "queue",
                "routing_key": "reading.parked.v1",
                "arguments": {},
            },
        ],
    }


def build_postgres_init_sql(secrets_map: dict[str, str], db_name: str) -> str:
    # Roles are created idempotently on first DB volume initialization.
    roles = [
        ("coldroute_migrate", secrets_map["pg_migrate_password"]),
        ("coldroute_api", secrets_map["pg_api_password"]),
        ("coldroute_relay", secrets_map["pg_relay_password"]),
        ("coldroute_rules", secrets_map["pg_rules_password"]),
        ("coldroute_scheduler", secrets_map["pg_scheduler_password"]),
        ("coldroute_notifier", secrets_map["pg_notifier_password"]),
        ("coldroute_telemetry", secrets_map["pg_telemetry_password"]),
    ]
    lines = ["-- Generated by ops/bootstrap.py; do not commit."]
    for role, pwd in roles:
        safe_pwd = pwd.replace("'", "''")
        lines.append(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
            f"THEN CREATE ROLE {role} LOGIN PASSWORD '{safe_pwd}'; END IF; END $$;"
        )
    lines.append(f"GRANT ALL PRIVILEGES ON DATABASE {db_name} TO coldroute_migrate;")
    lines.append("GRANT ALL ON SCHEMA public TO coldroute_migrate;")
    return "\n".join(lines) + "\n"


def _make_url(user: str, password: str, host: str, port: int, db: str) -> str:
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{db}"


def _make_amqp(user: str, password: str, host: str, port: int) -> str:
    return f"amqp://{user}:{password}@{host}:{port}/%2F"


def bootstrap(
    project: str,
    profile: str,
    gateway_port: int,
    mailpit_port: int,
    db_name: str,
) -> None:
    secrets_dir = REPO_ROOT / ".secrets" / project
    secrets_dir.mkdir(parents=True, exist_ok=True)
    keys_dir = secrets_dir / "telemetry_keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    (secrets_dir / "telemetry_ca").mkdir(parents=True, exist_ok=True)

    secrets_file = secrets_dir / "credentials.json"
    if secrets_file.exists():
        creds: dict[str, str] = json.loads(secrets_file.read_text(encoding="utf-8"))
        created_creds = False
    else:
        creds = {
            "pg_super_password": secrets.token_urlsafe(24),
            "pg_migrate_password": secrets.token_urlsafe(24),
            "pg_api_password": secrets.token_urlsafe(24),
            "pg_relay_password": secrets.token_urlsafe(24),
            "pg_rules_password": secrets.token_urlsafe(24),
            "pg_scheduler_password": secrets.token_urlsafe(24),
            "pg_notifier_password": secrets.token_urlsafe(24),
            "pg_telemetry_password": secrets.token_urlsafe(24),
            "rmq_admin_password": secrets.token_urlsafe(24),
            "rmq_relay_password": secrets.token_urlsafe(24),
            "rmq_rules_password": secrets.token_urlsafe(24),
            "rmq_monitor_password": secrets.token_urlsafe(24),
            "session_secret": secrets.token_urlsafe(32),
        }
        _write_once(secrets_file, json.dumps(creds, indent=2) + "\n")
        created_creds = True

    seed_users_file = secrets_dir / "seed_passwords.json"
    if not seed_users_file.exists():
        seed_passwords = {
            login: secrets.token_urlsafe(18)
            for login in ("n1", "n2", "s1", "r1", "a1", "q1")
        }
        _write_once(seed_users_file, json.dumps(seed_passwords, indent=2) + "\n")
        created_users = True
    else:
        created_users = False

    device_secrets_file = secrets_dir / "device_secrets.json"
    if not device_secrets_file.exists():
        # 32-byte random device credentials (base64url encoded) per vehicle V01..V12
        device_secrets = {
            f"DEV-{i:02d}": base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
            for i in range(1, 13)
        }
        _write_once(device_secrets_file, json.dumps(device_secrets, indent=2) + "\n")
        created_devices = True
    else:
        device_secrets = json.loads(device_secrets_file.read_text(encoding="utf-8"))
        created_devices = False

    cert_status = generate_certs(secrets_dir)

    _write_once(
        secrets_dir / "rabbitmq_definitions.json",
        json.dumps(build_rabbitmq_definitions(creds), indent=2) + "\n",
        mode=0o644,
    )
    _write_once(
        secrets_dir / "postgres_init.sql",
        build_postgres_init_sql(creds, db_name),
        mode=0o644,
    )

    # Docker Compose env files per service role (least privilege)
    _write_once(
        secrets_dir / "db.env",
        f"POSTGRES_DB={db_name}\n"
        f"POSTGRES_USER=postgres\n"
        f"POSTGRES_PASSWORD={creds['pg_super_password']}\n",
    )
    _write_once(
        secrets_dir / "common.env",
        f"COLDROUTE_ENV={profile}\n"
        f"COLDROUTE_PROJECT={project}\n"
        f"COLDROUTE_DB_NAME={db_name}\n"
        f"COLDROUTE_SESSION_SECRET={creds['session_secret']}\n"
        f"COLDROUTE_ALLOWED_ORIGIN=https://localhost:{gateway_port}\n"
        f"COLDROUTE_SMTP_HOST=mailpit\n"
        f"COLDROUTE_SMTP_PORT=1025\n"
        f"COLDROUTE_MAIL_FROM=alerts@coldroute.test\n"
        f"COLDROUTE_LINK_BASE_URL=https://localhost:{gateway_port}\n"
        f"COLDROUTE_TELEMETRY_ENABLED=false\n",
    )
    _write_once(
        secrets_dir / "setup.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_migrate', creds['pg_migrate_password'], 'db', 5432, db_name)}\n"
        f"COLDROUTE_SEED_PASSWORDS_FILE=/run/coldroute/seed_passwords.json\n"
        f"COLDROUTE_DEVICE_SECRETS_FILE=/run/coldroute/device_secrets.json\n",
    )
    _write_once(
        secrets_dir / "api.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_api', creds['pg_api_password'], 'db', 5432, db_name)}\n"
        f"COLDROUTE_AMQP_MONITOR_URL=http://broker:15672\n"
        f"COLDROUTE_AMQP_MONITOR_USER=coldroute_monitor\n"
        f"COLDROUTE_AMQP_MONITOR_PASSWORD={creds['rmq_monitor_password']}\n",
    )
    _write_once(
        secrets_dir / "relay.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_relay', creds['pg_relay_password'], 'db', 5432, db_name)}\n"
        f"COLDROUTE_AMQP_URL={_make_amqp('coldroute_relay', creds['rmq_relay_password'], 'broker', 5672)}\n",
    )
    _write_once(
        secrets_dir / "rules.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_rules', creds['pg_rules_password'], 'db', 5432, db_name)}\n"
        f"COLDROUTE_AMQP_URL={_make_amqp('coldroute_rules', creds['rmq_rules_password'], 'broker', 5672)}\n",
    )
    _write_once(
        secrets_dir / "scheduler.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_scheduler', creds['pg_scheduler_password'], 'db', 5432, db_name)}\n",
    )
    _write_once(
        secrets_dir / "notifier.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_notifier', creds['pg_notifier_password'], 'db', 5432, db_name)}\n",
    )
    _write_once(
        secrets_dir / "telemetry.env",
        f"COLDROUTE_DATABASE_URL={_make_url('coldroute_telemetry', creds['pg_telemetry_password'], 'db', 5432, db_name)}\n"
        f"COLDROUTE_AMQP_MONITOR_URL=http://broker:15672\n"
        f"COLDROUTE_AMQP_MONITOR_USER=coldroute_monitor\n"
        f"COLDROUTE_AMQP_MONITOR_PASSWORD={creds['rmq_monitor_password']}\n"
        f"COLDROUTE_TELEMETRY_KEYS_DIR=/run/telemetry_keys\n",
    )
    _write_once(
        secrets_dir / "edge.env",
        f"COLDROUTE_EDGE_API_URL=https://gateway:8447\n"
        f"COLDROUTE_EDGE_CA_FILE=/run/coldroute/ca.crt\n"
        f"COLDROUTE_EDGE_DEVICE_REF=DEV-07\n"
        f"COLDROUTE_EDGE_DEVICE_TOKEN={device_secrets['DEV-07']}\n"
        f"COLDROUTE_EDGE_DB_PATH=/data/edge/edge.sqlite3\n"
        f"COLDROUTE_EDGE_MODE=fixture\n"
        f"COLDROUTE_EDGE_INTERVAL_SECONDS=10\n",
    )
    _write_once(
        keys_dir / "README.txt",
        "Mount one read-only key file per SentinelAI service here before enabling --profile monitoring.\n"
        "Expected filenames:\n"
        "  api.key\n"
        "  relay.key\n"
        "  rules.key\n"
        "  notifications.key\n"
        "  access.key\n"
        "  ready_messages.key\n"
        "  oldest_work.key\n"
        "  missing_contact.key\n"
        "  pending_export.key\n"
        "Never commit key files.\n",
        mode=0o644,
    )
    _write_once(
        secrets_dir / "CA_TRUST.txt",
        f"ColdRoute Development CA for project '{project}'\n"
        f"Certificate: {secrets_dir / 'ca.crt'}\n\n"
        "Windows PowerShell (current user trust store):\n"
        f"  Import-Certificate -FilePath \"{secrets_dir / 'ca.crt'}\" -CertStoreLocation Cert:\\CurrentUser\\Root\n\n"
        "Remove later:\n"
        "  Get-ChildItem Cert:\\CurrentUser\\Root | Where-Object Subject -like '*ColdRoute Dev Root CA*' | Remove-Item\n\n"
        "curl / httpx without system trust:\n"
        f"  curl --cacert \"{secrets_dir / 'ca.crt'}\" https://localhost:{gateway_port}/ready\n\n"
        f"Dashboard URL: https://localhost:{gateway_port}\n"
        f"Mailpit UI:    http://127.0.0.1:{mailpit_port}\n"
        f"Seeded user passwords file (local only): {seed_users_file}\n",
        mode=0o644,
    )

    # Also ensure world-readable cert/json files needed by non-root containers
    # (postgres/rabbitmq/caddy run with distinct UIDs in containers)
    for fname in ("ca.crt", "server.crt", "server.key", "rabbitmq_definitions.json", "postgres_init.sql", "seed_passwords.json", "device_secrets.json"):
        p = secrets_dir / fname
        if p.exists():
            try:
                os.chmod(p, 0o644)
            except OSError:
                pass

    print(
        f"Bootstrap ready for project='{project}' profile='{profile}' "
        f"(creds={'created' if created_creds else 'kept'}, "
        f"users={'created' if created_users else 'kept'}, "
        f"devices={'created' if created_devices else 'kept'}, "
        f"certs={cert_status})"
    )
    print(f"Secrets dir: {secrets_dir}")
    print(f"CA trust instructions: {secrets_dir / 'CA_TRUST.txt'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap local ColdRoute secrets and TLS certs.")
    parser.add_argument("--project", default="coldroute-dev", help="Compose project name.")
    parser.add_argument(
        "--profile",
        default="staging",
        choices=["staging", "verify", "test"],
        help="Environment profile guard label.",
    )
    parser.add_argument("--gateway-port", type=int, default=8447, help="Loopback HTTPS port.")
    parser.add_argument("--mailpit-port", type=int, default=8027, help="Loopback Mailpit UI port.")
    parser.add_argument("--db-name", default="coldroute_db", help="PostgreSQL database name.")
    args = parser.parse_args(argv)

    project = _validate_project_name(args.project)
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,40}", args.db_name):
        raise SystemExit(f"Invalid db name: {args.db_name}")

    bootstrap(
        project=project,
        profile=args.profile,
        gateway_port=args.gateway_port,
        mailpit_port=args.mailpit_port,
        db_name=args.db_name,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
