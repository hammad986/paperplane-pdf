"""Hot-backup and retention daemon for Paperplane's SQLite WAL database."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import persistence  # noqa: E402
from config import BACKUP_DIR  # noqa: E402


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sqlite_backup(backup_file: Path, expected_sha256: str | None = None) -> dict:
    """Verify backup integrity via SHA-256 and a full test restore into an isolated temp SQLite file."""
    src_path = Path(backup_file)
    if not src_path.is_file() or src_path.stat().st_size == 0:
        raise RuntimeError(f"Backup file missing or empty: {src_path}")
    actual_sha = sha256_file(src_path)
    if expected_sha256 and not hmac.compare_digest(actual_sha, expected_sha256.lower().strip()):
        raise RuntimeError(f"Backup checksum mismatch for {src_path.name}")

    with tempfile.TemporaryDirectory(prefix="paperplane-restore-verify-") as tmpdir:
        restored_db = Path(tmpdir) / "restored.sqlite3"
        with closing(sqlite3.connect(src_path)) as src_conn:
            with closing(sqlite3.connect(restored_db)) as dst_conn:
                src_conn.backup(dst_conn)
                dst_conn.commit()
        with closing(sqlite3.connect(restored_db)) as check_conn:
            integrity = check_conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                raise RuntimeError(f"SQLite integrity check failed: {integrity}")
            tables = {
                row[0]
                for row in check_conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            required_tables = {"users", "jobs"}
            if not required_tables.issubset(tables):
                raise RuntimeError(f"Restored DB missing core tables: {sorted(required_tables - tables)}")
            user_count = int(check_conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    return {"status": "ok", "sha256": actual_sha, "size_bytes": src_path.stat().st_size, "users": user_count}


def _s3_signed_request(
    method: str,
    bucket: str,
    key: str,
    payload: bytes = b"",
    *,
    region: str,
    access_key: str,
    secret_key: str,
    endpoint_url: str = "",
) -> bytes:
    """Perform an AWS SigV4 signed S3 request (compatible with AWS S3, Cloudflare R2, Oracle Object Storage)."""
    amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    clean_key = key.lstrip("/")
    if endpoint_url:
        parsed_ep = urllib.parse.urlsplit(endpoint_url.rstrip("/"))
        host = parsed_ep.netloc
        base_path = parsed_ep.path.rstrip("/")
        canonical_uri = f"{base_path}/{urllib.parse.quote(bucket, safe='')}/{urllib.parse.quote(clean_key, safe='/')}"
        url = f"{parsed_ep.scheme}://{host}{canonical_uri}"
    else:
        host = f"{bucket}.s3.{region}.amazonaws.com"
        canonical_uri = f"/{urllib.parse.quote(clean_key, safe='/')}"
        url = f"https://{host}{canonical_uri}"

    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join([method, canonical_uri, "", canonical_headers, signed_headers, payload_hash])

    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    def _sign(k: bytes, msg: str) -> bytes:
        return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

    signing_key = _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode("utf-8"), date_stamp), region), "s3"), "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    req = urllib.request.Request(
        url,
        data=payload if method == "PUT" else None,
        method=method,
        headers={
            "Authorization": auth_header,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            **({"Content-Type": "application/x-sqlite3"} if method == "PUT" else {}),
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def upload_backup_offsite(backup_file: Path, expected_sha256: str) -> list[str]:
    """Copy verified SQLite backup to configured offsite mirror directory and/or S3-compatible bucket."""
    destinations: list[str] = []
    offsite_dir_raw = os.getenv("PAPERPLANE_BACKUP_OFFSITE_DIR", getattr(config, "BACKUP_OFFSITE_DIR", "")).strip()
    if offsite_dir_raw:
        offsite_dir = Path(offsite_dir_raw)
        offsite_dir.mkdir(parents=True, exist_ok=True)
        dest_file = offsite_dir / backup_file.name
        tmp_dest = offsite_dir / f".{backup_file.name}.{os.getpid()}.tmp"
        shutil.copy2(backup_file, tmp_dest)
        os.replace(tmp_dest, dest_file)
        (offsite_dir / f"{backup_file.name}.sha256").write_text(f"{expected_sha256}  {backup_file.name}\n", encoding="utf-8")
        verify_sqlite_backup(dest_file, expected_sha256=expected_sha256)
        destinations.append(f"dir:{dest_file}")

    bucket = (
        os.getenv("PAPERPLANE_BACKUP_S3_BUCKET")
        or os.getenv("PAPERPLANE_S3_BUCKET")
        or getattr(config, "BACKUP_S3_BUCKET", "")
    ).strip()
    if bucket:
        prefix = os.getenv("PAPERPLANE_BACKUP_S3_PREFIX", getattr(config, "BACKUP_S3_PREFIX", "paperplane-backups/")).strip("/")
        key = f"{prefix}/{backup_file.name}" if prefix else backup_file.name
        access_key = os.getenv("AWS_ACCESS_KEY_ID", "").strip()
        secret_key = os.getenv("AWS_SECRET_ACCESS_KEY", "").strip()
        region = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", getattr(config, "AWS_REGION", "us-east-1"))).strip() or "us-east-1"
        endpoint_url = os.getenv("S3_ENDPOINT_URL", getattr(config, "S3_ENDPOINT_URL", "")).strip()
        try:
            import boto3  # type: ignore
            client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=endpoint_url or None,
                aws_access_key_id=access_key or None,
                aws_secret_access_key=secret_key or None,
            )
            client.upload_file(str(backup_file), bucket, key)
            with tempfile.TemporaryDirectory(prefix="paperplane-s3-verify-") as tmpdir:
                verify_path = Path(tmpdir) / backup_file.name
                client.download_file(bucket, key, str(verify_path))
                verify_sqlite_backup(verify_path, expected_sha256=expected_sha256)
        except ImportError:
            if not access_key or not secret_key:
                raise RuntimeError("AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY are required for S3 offsite backup when boto3 is absent.")
            raw_bytes = backup_file.read_bytes()
            _s3_signed_request(
                "PUT", bucket, key, raw_bytes,
                region=region, access_key=access_key, secret_key=secret_key, endpoint_url=endpoint_url,
            )
            downloaded = _s3_signed_request(
                "GET", bucket, key, b"",
                region=region, access_key=access_key, secret_key=secret_key, endpoint_url=endpoint_url,
            )
            with tempfile.TemporaryDirectory(prefix="paperplane-s3-verify-") as tmpdir:
                verify_path = Path(tmpdir) / backup_file.name
                verify_path.write_bytes(downloaded)
                verify_sqlite_backup(verify_path, expected_sha256=expected_sha256)
        destinations.append(f"s3://{bucket}/{key}")

    require_offsite = os.getenv("PAPERPLANE_BACKUP_REQUIRE_OFFSITE", "false").lower() in ("true", "1", "yes")
    if require_offsite and not destinations:
        raise RuntimeError("PAPERPLANE_BACKUP_REQUIRE_OFFSITE is enabled, but no offsite backup target is configured.")
    return destinations


def prune_backups(backup_dir: Path, retention_days: int) -> int:
    cutoff = time.time() - (retention_days * 24 * 60 * 60)
    removed = 0
    for backup in backup_dir.glob("paperplane_backup_*.sqlite3"):
        try:
            if backup.stat().st_mtime < cutoff:
                backup.unlink()
                Path(f"{backup}.sha256").unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def backup_database(backup_dir: Path | None = None) -> Path:
    """Create an atomic, non-blocking SQLite native backup from the live WAL DB."""
    target_dir = backup_dir or BACKUP_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_file = target_dir / f"paperplane_backup_{timestamp}.sqlite3"
    temporary_file = target_dir / f".{backup_file.name}.{os.getpid()}.tmp"

    try:
        with closing(persistence.connect()) as src:
            with closing(sqlite3.connect(temporary_file)) as dst:
                src.backup(dst)
                dst.commit()
        os.replace(temporary_file, backup_file)
        try:
            backup_file.chmod(0o600)
        except OSError:
            pass
        return backup_file
    finally:
        if temporary_file.exists():
            temporary_file.unlink(missing_ok=True)


def run_once(retention_days: int, *, verify_restore: bool = True) -> Path:
    backup_file = backup_database(BACKUP_DIR)
    sha256 = sha256_file(backup_file)
    Path(f"{backup_file}.sha256").write_text(f"{sha256}  {backup_file.name}\n", encoding="utf-8")
    verified = verify_sqlite_backup(backup_file, expected_sha256=sha256) if verify_restore else {"status": "skipped", "sha256": sha256}
    offsite_targets = upload_backup_offsite(backup_file, sha256)
    removed = prune_backups(BACKUP_DIR, retention_days)
    print(
        f"backup_created={backup_file} sha256={sha256} verify={verified['status']} "
        f"offsite={','.join(offsite_targets) if offsite_targets else 'none'} "
        f"retained_days={retention_days} old_backups_removed={removed}",
        flush=True,
    )
    return backup_file


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon", action="store_true", help="Repeat on a fixed interval.")
    parser.add_argument("--interval", type=int, default=_env_int("PAPERPLANE_BACKUP_INTERVAL_SECONDS", 86400))
    parser.add_argument("--retention-days", type=int, default=_env_int("PAPERPLANE_BACKUP_RETENTION_DAYS", 14))
    parser.add_argument("--verify-restore", type=str, default="", help="Verify integrity and test-restore a specific backup file.")
    args = parser.parse_args()

    if args.verify_restore:
        res = verify_sqlite_backup(Path(args.verify_restore))
        print(f"restore_verified={res['status']} sha256={res['sha256']} users={res['users']}", flush=True)
        return 0

    while True:
        try:
            run_once(max(1, args.retention_days))
        except Exception as exc:  # pragma: no cover - daemon safety path
            print(f"backup_failed={exc}", file=sys.stderr, flush=True)
            if not args.daemon:
                return 1
        if not args.daemon:
            return 0
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
