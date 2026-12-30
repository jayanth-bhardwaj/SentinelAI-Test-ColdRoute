"""Edge recorder & HTTPS uploader with fixture mode and documented sensor adapter protocol.

Issues 01, 02, 03, 07, 08:
- Distinguishes confirmed empty assignment from temporary network/server errors.
- Persists the last confirmed assignment in SQLite so offline recording survives restarts.
- Reacts to trip ID switches (A -> B) without writing new samples to A.
- Seals trips on `finishing` and keeps draining pending samples through the seal.
- Separates monotonic-deadline sampling from synchronous upload/polling work.
- Enforces strict `accepted`/`duplicate` receipt validation and respects `Retry-After` > 60s.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import random
import signal
import threading
import time
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx

from coldroute.logging_utils import configure_logging, log_safe
from edge.store import EdgeStore, PendingSample

logger = logging.getLogger("coldroute.edge")

MAX_RETRY_AFTER_SECONDS = 3600.0
VALID_RECEIPT_STATUSES = {"accepted", "duplicate"}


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


@dataclass(frozen=True)
class AssignmentPollResult:
    status: Literal["assigned", "empty", "unavailable"]
    assignment: dict | None = None
    error_code: str | None = None


def _retry_delay(attempts: int, retry_after_header: str | None = None) -> float:
    if retry_after_header:
        try:
            # Honor explicit server Retry-After delays (including >60s, e.g. 120s).
            return min(MAX_RETRY_AFTER_SECONDS, max(1.0, float(retry_after_header)))
        except ValueError:
            pass
    base = min(60.0, float(2 ** min(attempts, 6)))
    return min(60.0, max(1.0, base + random.uniform(0.0, 2.0)))


def _is_valid_receipt(data: object, expected_seq: int) -> tuple[bool, str]:
    if not isinstance(data, dict):
        return False, ""
    status = data.get("status")
    receipt_id = data.get("receipt_id")
    trace_id = data.get("trace_id")
    seq_val = data.get("seq")
    if status not in VALID_RECEIPT_STATUSES:
        return False, ""
    if not isinstance(receipt_id, str) or not receipt_id.strip():
        return False, ""
    if not isinstance(trace_id, str):
        return False, ""
    if type(seq_val) is not int or seq_val != expected_seq:
        return False, ""
    return True, status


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
        except ValueError:
            data = None
        valid, status = _is_valid_receipt(data, sample.seq)
        if valid:
            assert isinstance(data, dict)
            store.mark_uploaded(
                trip_id=sample.trip_id,
                seq=sample.seq,
                receipt_id=str(data["receipt_id"]),
                trace_id=str(data["trace_id"]),
                status=status,
            )
            return status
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
) -> AssignmentPollResult:
    """Poll assignment distinguishing confirmed empty from temporary failure."""
    try:
        resp = client.get(
            f"{api_url.rstrip('/')}/v1/device/assignment",
            headers={"Authorization": f"Bearer {device_token}"},
        )
    except httpx.HTTPError as exc:
        return AssignmentPollResult(status="unavailable", error_code=type(exc).__name__)

    if resp.status_code != 200:
        return AssignmentPollResult(status="unavailable", error_code=f"http_{resp.status_code}")

    try:
        body = resp.json()
    except ValueError:
        return AssignmentPollResult(status="unavailable", error_code="invalid_json")

    if not isinstance(body, dict) or "assignment" not in body:
        return AssignmentPollResult(status="unavailable", error_code="invalid_body")

    assignment = body.get("assignment")
    if assignment is None:
        return AssignmentPollResult(status="empty", assignment=None)
    if isinstance(assignment, dict) and assignment.get("trip_id"):
        return AssignmentPollResult(status="assigned", assignment=assignment)
    return AssignmentPollResult(status="unavailable", error_code="invalid_assignment")


def apply_assignment_poll(store: EdgeStore, result: AssignmentPollResult, default_interval: int) -> None:
    """Apply a confirmed assignment poll without dropping state on temporary failures."""
    if result.status == "unavailable":
        return

    current = store.load_active_assignment()

    if result.status == "empty":
        if current is not None:
            # Seal locally if we had an active run that disappeared server-side
            if store.get_trip_final_seq(current.trip_id) is None:
                store.seal_final_seq(current.trip_id)
            store.clear_active_assignment(current.trip_id)
        return

    assert result.assignment is not None
    trip_id = str(result.assignment["trip_id"])
    state = str(result.assignment.get("state", "active"))
    interval = int(result.assignment.get("interval_seconds") or default_interval)
    raw_final = result.assignment.get("final_seq")
    final_seq = int(raw_final) if raw_final is not None else None

    # Issue 02: if assignment switched from A to B, stop writing new samples to A
    # (keep A's pending samples intact in SQLite so the uploader drains them to A).
    if current is not None and current.trip_id != trip_id:
        if store.get_trip_final_seq(current.trip_id) is None:
            store.seal_final_seq(current.trip_id)
        log_safe(
            logger,
            logging.INFO,
            "edge_assignment_switched",
            service="edge",
            trip_id=trip_id,
        )

    store.ensure_trip(trip_id)
    store.set_paused_auth(trip_id, False)

    if state == "finishing":
        try:
            sealed_val = store.seal_final_seq(trip_id, final_seq)
        except ValueError:
            sealed_val = store.seal_final_seq(trip_id)
        store.save_active_assignment(
            trip_id=trip_id,
            state="finishing",
            interval_seconds=interval,
            final_seq=sealed_val,
        )
    elif state == "active":
        store.save_active_assignment(
            trip_id=trip_id,
            state="active",
            interval_seconds=interval,
            final_seq=None,
        )
    else:
        # completed / cancelled
        if store.get_trip_final_seq(trip_id) is None:
            store.seal_final_seq(trip_id)
        store.clear_active_assignment(trip_id)


def _sampler_thread_main(
    *,
    db_path: str,
    device_ref: str,
    sensor: TemperatureSensorAdapter,
    default_interval: int,
    stop_event: threading.Event,
) -> None:
    """Dedicated sampling loop scheduled against monotonic deadlines (Issue 07)."""
    store = EdgeStore(db_path)
    next_due: float | None = None
    last_trip_id: str | None = None
    try:
        while not stop_event.is_set():
            saved = store.load_active_assignment()
            if saved is None or saved.state != "active":
                next_due = None
                last_trip_id = None
                stop_event.wait(0.5)
                continue

            if saved.trip_id != last_trip_id:
                last_trip_id = saved.trip_id
                next_due = time.monotonic()

            interval = max(1.0, float(saved.interval_seconds or default_interval))
            assert next_due is not None
            now_mono = time.monotonic()
            wait_s = next_due - now_mono
            if wait_s > 0:
                stop_event.wait(min(wait_s, 0.5))
                continue

            # Count any completely missed ticks explicitly if we fell behind.
            behind = now_mono - next_due
            missed = int(behind // interval)
            if missed > 0:
                store.increment_missed_intervals(saved.trip_id, missed)
                next_due += missed * interval

            try:
                temp_mc = sensor.read_temp_mc()
                seq, status = store.record_sample(
                    trip_id=saved.trip_id,
                    device_ref=device_ref,
                    observed_at=dt.datetime.now(dt.UTC),
                    temp_mc=temp_mc,
                )
                log_safe(
                    logger,
                    logging.INFO,
                    "edge_sample_recorded",
                    service="edge",
                    trip_id=saved.trip_id,
                    seq=seq,
                    code=status,
                )
            except RuntimeError as exc:
                store.increment_missed_intervals(saved.trip_id, 1)
                log_safe(
                    logger,
                    logging.WARNING,
                    "edge_sensor_unavailable",
                    service="edge",
                    trip_id=saved.trip_id,
                    reason=type(exc).__name__,
                )
            next_due += interval
    finally:
        store.close()


def run_edge_loop() -> int:
    configure_logging()
    api_url = os.environ.get("COLDROUTE_EDGE_API_URL", "https://gateway:8447")
    ca_file = os.environ.get("COLDROUTE_EDGE_CA_FILE", "/run/coldroute/ca.crt")
    device_ref = os.environ.get("COLDROUTE_EDGE_DEVICE_REF", "DEV-07")
    device_token = os.environ.get("COLDROUTE_EDGE_DEVICE_TOKEN", "")
    db_path = os.environ.get("COLDROUTE_EDGE_DB_PATH", "/data/edge/edge.sqlite3")
    interval = int(os.environ.get("COLDROUTE_EDGE_INTERVAL_SECONDS", "10"))
    upload_paused = os.environ.get("COLDROUTE_EDGE_UPLOAD_PAUSED", "false").lower() == "true"
    poll_interval = float(os.environ.get("COLDROUTE_EDGE_POLL_SECONDS", "5.0"))

    if not device_token:
        log_safe(logger, logging.ERROR, "edge_missing_token", service="edge")
        return 2

    store = EdgeStore(db_path)
    sensor: TemperatureSensorAdapter = DeterministicFixtureSensor()
    verify_tls: str | bool = ca_file if os.path.exists(ca_file) else True

    stop_event = threading.Event()

    def _stop(_sig: int, _frame: object) -> None:
        stop_event.set()
        log_safe(logger, logging.INFO, "edge_stopping", service="edge")

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    sampler = threading.Thread(
        target=_sampler_thread_main,
        kwargs={
            "db_path": db_path,
            "device_ref": device_ref,
            "sensor": sensor,
            "default_interval": interval,
            "stop_event": stop_event,
        },
        name="coldroute-edge-sampler",
        daemon=True,
    )
    sampler.start()

    last_poll_mono = 0.0
    last_prune_mono = time.monotonic()

    log_safe(logger, logging.INFO, "edge_started", service="edge")
    with httpx.Client(verify=verify_tls, timeout=10.0) as client:
        while not stop_event.is_set():
            now_mono = time.monotonic()
            if not upload_paused and (now_mono - last_poll_mono >= poll_interval):
                poll_res = fetch_assignment(client, api_url, device_token)
                apply_assignment_poll(store, poll_res, interval)
                last_poll_mono = time.monotonic()

            drained_any = False
            if not upload_paused:
                for trip_id in store.pending_trips():
                    if store.is_paused_auth(trip_id):
                        continue
                    pending = store.oldest_pending(trip_id)
                    if pending is None:
                        continue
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
                        trip_id=trip_id,
                        seq=pending.seq,
                        code=outcome,
                    )
                    if outcome in ("accepted", "duplicate"):
                        drained_any = True
                    if outcome == "paused_auth":
                        log_safe(logger, logging.WARNING, "edge_auth_paused", service="edge")

            if time.monotonic() - last_prune_mono >= 3600:
                store.prune_old_receipts()
                store.prune_uploaded_samples()
                last_prune_mono = time.monotonic()

            if not drained_any:
                stop_event.wait(0.5)

    sampler.join(timeout=5.0)
    store.close()
    return 0
