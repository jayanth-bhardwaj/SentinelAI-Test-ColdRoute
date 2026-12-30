"""Edge recorder & HTTPS uploader with fixture mode and documented sensor adapter protocol."""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import signal
import time
from typing import Protocol

import httpx

from coldroute.logging_utils import configure_logging, log_safe
from edge.store import EdgeStore, PendingSample

logger = logging.getLogger("coldroute.edge")


class TemperatureSensorAdapter(Protocol):
    """Adapter interface for future real compartment temperature sensors.

    Implement `read_temp_mc()` returning integer thousandths of a degree Celsius
    within [-50000, 80000]. Raise RuntimeError if the probe is temporarily unavailable.
    """

    def read_temp_mc(self) -> int: ...


class DeterministicFixtureSensor:
    """Repeatable staging sensor fixture (normal range with periodic excursion pattern)."""

    def __init__(self, pattern: list[int] | None = None) -> None:
        self._pattern = pattern or [
            4800,
            5000,
            5100,
            5200,
            4900,
            5300,
            5000,
            4800,
            5100,
            5400,
        ]
        self._idx = 0

    def read_temp_mc(self) -> int:
        value = self._pattern[self._idx % len(self._pattern)]
        self._idx += 1
        return value


def _retry_delay(attempts: int, retry_after_header: str | None = None) -> float:
    if retry_after_header:
        try:
            return min(60.0, max(1.0, float(retry_after_header)))
        except ValueError:
            pass
    base = min(60.0, float(2 ** min(attempts, 6)))
    return min(60.0, max(1.0, base + random.uniform(0.0, 2.0)))


def upload_one_sample(
    *,
    client: httpx.Client,
    store: EdgeStore,
    sample: PendingSample,
    api_url: str,
    device_token: str,
) -> str:
    """Upload the oldest pending sample keeping its original body and Idempotency-Key."""
    url = f"{api_url.rstrip('/')}/v1/device/readings"
    payload = {
        "schema": 1,
        "trip_id": sample.trip_id,
        "seq": sample.seq,
        "observed_at": sample.observed_at,
        "temp_mc": sample.temp_mc,
    }
    headers = {
        "Authorization": f"Bearer {device_token}",
        "Content-Type": "application/json",
        "Idempotency-Key": sample.idempotency_key,
    }
    try:
        resp = client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        delay = _retry_delay(sample.attempts)
        store.mark_retry(
            trip_id=sample.trip_id,
            seq=sample.seq,
            retry_delay_seconds=delay,
            error_code=type(exc).__name__,
        )
        return "retry_network"

    if resp.status_code in (200, 201):
        try:
            data = resp.json()
            if int(data.get("seq", -1)) == sample.seq and data.get("receipt_id"):
                store.mark_uploaded(
                    trip_id=sample.trip_id,
                    seq=sample.seq,
                    receipt_id=str(data["receipt_id"]),
                    trace_id=str(data.get("trace_id", "")),
                    status=str(data.get("status", "accepted")),
                )
                return str(data.get("status", "accepted"))
        except Exception:
            pass
        delay = _retry_delay(sample.attempts)
        store.mark_retry(
            trip_id=sample.trip_id,
            seq=sample.seq,
            retry_delay_seconds=delay,
            error_code="invalid_receipt",
        )
        return "retry_invalid_receipt"

    if resp.status_code in (401, 403):
        store.set_paused_auth(sample.trip_id, True)
        store.mark_retry(
            trip_id=sample.trip_id,
            seq=sample.seq,
            retry_delay_seconds=60.0,
            error_code=f"http_{resp.status_code}",
        )
        return "paused_auth"

    if resp.status_code == 409:
        store.mark_quarantined(
            trip_id=sample.trip_id,
            seq=sample.seq,
            status="conflict",
            error_code="http_409",
        )
        return "conflict"

    if resp.status_code in (400, 413, 422):
        store.mark_quarantined(
            trip_id=sample.trip_id,
            seq=sample.seq,
            status="quarantined",
            error_code=f"http_{resp.status_code}",
        )
        return "quarantined"

    if resp.status_code == 429 or resp.status_code >= 500:
        delay = _retry_delay(sample.attempts, resp.headers.get("Retry-After"))
        store.mark_retry(
            trip_id=sample.trip_id,
            seq=sample.seq,
            retry_delay_seconds=delay,
            error_code=f"http_{resp.status_code}",
        )
        return "retry_backoff"

    delay = _retry_delay(sample.attempts)
    store.mark_retry(
        trip_id=sample.trip_id,
        seq=sample.seq,
        retry_delay_seconds=delay,
        error_code=f"http_{resp.status_code}",
    )
    return "retry_other"


def fetch_assignment(
    client: httpx.Client, api_url: str, device_token: str
) -> dict | None:
    try:
        resp = client.get(
            f"{api_url.rstrip('/')}/v1/device/assignment",
            headers={"Authorization": f"Bearer {device_token}"},
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                assignment = data.get("assignment")
                return assignment if isinstance(assignment, dict) else None
        return None
    except httpx.HTTPError:
        return None


def run_edge_loop() -> int:
    configure_logging()
    api_url = os.environ.get("COLDROUTE_EDGE_API_URL", "https://gateway:8447")
    ca_file = os.environ.get("COLDROUTE_EDGE_CA_FILE", "/run/coldroute/ca.crt")
    device_ref = os.environ.get("COLDROUTE_EDGE_DEVICE_REF", "DEV-07")
    device_token = os.environ.get("COLDROUTE_EDGE_DEVICE_TOKEN", "")
    db_path = os.environ.get("COLDROUTE_EDGE_DB_PATH", "/data/edge/edge.sqlite3")
    interval = int(os.environ.get("COLDROUTE_EDGE_INTERVAL_SECONDS", "10"))
    upload_paused = os.environ.get("COLDROUTE_EDGE_UPLOAD_PAUSED", "false").lower() == "true"

    if not device_token:
        log_safe(logger, logging.ERROR, "edge_missing_token", service="edge")
        return 2

    store = EdgeStore(db_path)
    sensor: TemperatureSensorAdapter = DeterministicFixtureSensor()
    verify_tls: str | bool = ca_file if os.path.exists(ca_file) else True

    stop_flag = {"stop": False}

    def _stop(_sig: int, _frame: object) -> None:
        stop_flag["stop"] = True
        log_safe(logger, logging.INFO, "edge_stopping", service="edge")

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    active_trip_id: str | None = None
    last_record_mono = 0.0
    last_prune_mono = time.monotonic()

    log_safe(logger, logging.INFO, "edge_started", service="edge")
    with httpx.Client(verify=verify_tls, timeout=10.0) as client:
        while not stop_flag["stop"]:
            # Poll active assignment if we don't know one
            if active_trip_id is None:
                assignment = fetch_assignment(client, api_url, device_token)
                if assignment and assignment.get("state") == "active":
                    active_trip_id = str(assignment["trip_id"])
                    interval = int(assignment.get("interval_seconds", interval))
                    store.ensure_trip(active_trip_id)
                    store.set_paused_auth(active_trip_id, False)
                    log_safe(
                        logger,
                        logging.INFO,
                        "edge_assignment_found",
                        service="edge",
                        trip_id=active_trip_id,
                    )
                else:
                    time.sleep(3.0)
                    continue

            now_mono = time.monotonic()
            if now_mono - last_record_mono >= interval:
                temp_mc = sensor.read_temp_mc()
                seq, status = store.record_sample(
                    trip_id=active_trip_id,
                    device_ref=device_ref,
                    observed_at=dt.datetime.now(dt.UTC),
                    temp_mc=temp_mc,
                )
                last_record_mono = now_mono
                log_safe(
                    logger,
                    logging.INFO,
                    "edge_sample_recorded",
                    service="edge",
                    trip_id=active_trip_id,
                    seq=seq,
                    code=status,
                )

            if not upload_paused and not store.is_paused_auth(active_trip_id):
                pending = store.oldest_pending(active_trip_id)
                if pending is not None:
                    outcome = upload_one_sample(
                        client=client,
                        store=store,
                        sample=pending,
                        api_url=api_url,
                        device_token=device_token,
                    )
                    log_safe(
                        logger,
                        logging.INFO,
                        "edge_upload_result",
                        service="edge",
                        trip_id=active_trip_id,
                        seq=pending.seq,
                        code=outcome,
                    )
                    if outcome in ("accepted", "duplicate"):
                        continue  # drain backlog promptly
                    if outcome == "paused_auth":
                        log_safe(logger, logging.WARNING, "edge_auth_paused", service="edge")
                else:
                    # Periodically confirm trip is still active
                    assignment = fetch_assignment(client, api_url, device_token)
                    if assignment is None:
                        active_trip_id = None
                        continue

            if now_mono - last_prune_mono >= 3600:
                store.prune_old_receipts()
                last_prune_mono = now_mono

            time.sleep(1.0)

    store.close()
    return 0
