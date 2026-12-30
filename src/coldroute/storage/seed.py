"""Idempotent staging seed matching blueprint section 03."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from coldroute.config import Settings
from coldroute.security import (
    generate_opaque_token,
    generate_trace_id,
    hash_opaque_token,
    hash_password,
    reading_payload_digest,
)
from coldroute.storage.db import db_now
from coldroute.storage.models import (
    Depot,
    Device,
    Membership,
    Reading,
    RuleCursor,
    Trip,
    User,
    Vehicle,
)

DEPOT_SPECS = [
    ("NORTH", "North Dock"),
    ("RIVER", "River Depot"),
    ("HILL", "Hill Yard"),
]

USER_SPECS = [
    ("n1", "North Dispatcher 1", "n1@coldroute.test", "NORTH", "dispatcher", False),
    ("n2", "North Dispatcher 2", "n2@coldroute.test", "NORTH", "dispatcher", False),
    ("s1", "North Supervisor 1", "s1@coldroute.test", "NORTH", "supervisor", False),
    ("r1", "River Dispatcher 1", "r1@coldroute.test", "RIVER", "dispatcher", False),
    ("a1", "Fleet Admin 1", "a1@coldroute.test", None, None, True),
    ("q1", "North Auditor 1", "q1@coldroute.test", "NORTH", "auditor", False),
]

VEHICLE_ALLOCATION = [
    ("V01", "NORTH", "DEV-01"),
    ("V02", "NORTH", "DEV-02"),
    ("V03", "NORTH", "DEV-03"),
    ("V07", "NORTH", "DEV-07"),
    ("V04", "RIVER", "DEV-04"),
    ("V05", "RIVER", "DEV-05"),
    ("V06", "RIVER", "DEV-06"),
    ("V08", "RIVER", "DEV-08"),
    ("V09", "HILL", "DEV-09"),
    ("V10", "HILL", "DEV-10"),
    ("V11", "HILL", "DEV-11"),
    ("V12", "HILL", "DEV-12"),
]


def _load_json_map(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    return {}


def seed_database(session: Session, settings: Settings) -> dict[str, int]:
    """Seed staging fixture idempotently. Refuses unexpected environments or databases."""
    settings.assert_staging_seed_allowed()

    user_passwords = _load_json_map(settings.seed_passwords_file)
    device_secrets = _load_json_map(settings.device_secrets_file)
    now = db_now(session)

    depots: dict[str, Depot] = {}
    for code, name in DEPOT_SPECS:
        depot = session.execute(select(Depot).where(Depot.code == code)).scalar_one_or_none()
        if depot is None:
            depot = Depot(code=code, name=name, active=True)
            session.add(depot)
            session.flush()
        depots[code] = depot

    users: dict[str, User] = {}
    for login, display_name, email, depot_code, role, is_admin in USER_SPECS:
        user = session.execute(select(User).where(User.login == login)).scalar_one_or_none()
        if user is None:
            raw_pwd = user_passwords.get(login) or generate_opaque_token(18)
            user = User(
                login=login,
                display_name=display_name,
                email=email,
                password_hash=hash_password(raw_pwd),
                is_fleet_admin=is_admin,
                active=True,
            )
            session.add(user)
            session.flush()
        users[login] = user

        if depot_code is not None and role is not None:
            depot_id = depots[depot_code].id
            exists = session.execute(
                select(Membership).where(
                    Membership.user_id == user.id,
                    Membership.depot_id == depot_id,
                    Membership.role == role,
                )
            ).scalar_one_or_none()
            if exists is None:
                session.add(Membership(user_id=user.id, depot_id=depot_id, role=role))
                session.flush()

    vehicles: dict[str, Vehicle] = {}
    devices: dict[str, Device] = {}
    for fleet_tag, depot_code, device_ref in VEHICLE_ALLOCATION:
        vehicle = session.execute(
            select(Vehicle).where(Vehicle.fleet_tag == fleet_tag)
        ).scalar_one_or_none()
        if vehicle is None:
            vehicle = Vehicle(
                fleet_tag=fleet_tag,
                depot_id=depots[depot_code].id,
                active=True,
            )
            session.add(vehicle)
            session.flush()
        vehicles[fleet_tag] = vehicle

        device = session.execute(
            select(Device).where(Device.device_ref == device_ref)
        ).scalar_one_or_none()
        if device is None:
            raw_secret = device_secrets.get(device_ref) or generate_opaque_token(32)
            device = Device(
                device_ref=device_ref,
                vehicle_id=vehicle.id,
                credential_digest=hash_opaque_token(raw_secret),
                key_version=1,
            )
            session.add(device)
            session.flush()
        devices[device_ref] = device

    # Three planned runs (DEV-07, DEV-12 kept free for dispatch/conflict demos)
    planned_specs = [
        ("CR-SEED-P01", "NORTH", "RIVER", "V01", dt.timedelta(hours=1)),
        ("CR-SEED-P02", "NORTH", "HILL", "V02", dt.timedelta(hours=2)),
        ("CR-SEED-P03", "RIVER", "HILL", "V04", dt.timedelta(hours=3)),
    ]
    for ref, origin, dest, vtag, offset in planned_specs:
        trip = session.execute(select(Trip).where(Trip.reference == ref)).scalar_one_or_none()
        if trip is None:
            trip = Trip(
                reference=ref,
                origin_depot_id=depots[origin].id,
                destination_depot_id=depots[dest].id,
                vehicle_id=vehicles[vtag].id,
                device_id=None,
                state="planned",
                planned_departure_at=now + offset,
                low_mc=2000,
                high_mc=8000,
                interval_seconds=10,
                policy_version=1,
                created_by=users["n1"].id if origin == "NORTH" else users["r1"].id,
                version=1,
            )
            session.add(trip)
            session.flush()
            session.add(RuleCursor(trip_id=trip.id, through_seq=0))

    # One completed historical run with readings (fixed reference)
    hist_ref = "CR-HIST-001"
    hist_trip = session.execute(select(Trip).where(Trip.reference == hist_ref)).scalar_one_or_none()
    if hist_trip is None:
        base_time = dt.datetime(2026, 6, 1, 6, 0, 0, tzinfo=dt.UTC)
        hist_device = devices["DEV-03"]
        hist_trip = Trip(
            reference=hist_ref,
            origin_depot_id=depots["NORTH"].id,
            destination_depot_id=depots["RIVER"].id,
            vehicle_id=vehicles["V03"].id,
            device_id=hist_device.id,
            state="completed",
            planned_departure_at=base_time,
            started_at=base_time,
            finishing_at=base_time + dt.timedelta(seconds=60),
            completed_at=base_time + dt.timedelta(seconds=70),
            final_seq=6,
            incomplete=False,
            completion_reason="Historical completed staging fixture",
            last_observed_at=base_time + dt.timedelta(seconds=50),
            last_received_at=base_time + dt.timedelta(seconds=51),
            last_sample_temp_mc=4900,
            last_sample_seq=6,
            low_mc=2000,
            high_mc=8000,
            interval_seconds=10,
            policy_version=1,
            created_by=users["n1"].id,
            version=4,
        )
        session.add(hist_trip)
        session.flush()
        temps = [4500, 4700, 5000, 5100, 4800, 4900]
        for idx, temp_mc in enumerate(temps, start=1):
            obs = base_time + dt.timedelta(seconds=(idx - 1) * 10)
            recv = obs + dt.timedelta(seconds=1)
            session.add(
                Reading(
                    trip_id=hist_trip.id,
                    device_id=hist_device.id,
                    seq=idx,
                    temp_mc=temp_mc,
                    observed_at=obs,
                    received_at=recv,
                    payload_digest=reading_payload_digest(
                        schema=1,
                        trip_id=str(hist_trip.id),
                        device_id=str(hist_device.id),
                        seq=idx,
                        observed_at=obs,
                        temp_mc=temp_mc,
                    ),
                    trace_id=generate_trace_id(),
                    receipt_id=uuid.uuid4(),
                    ready_at=recv,
                    processed_at=recv,
                    disposition="evaluated",
                )
            )
        session.add(
            RuleCursor(
                trip_id=hist_trip.id,
                through_seq=6,
                high_streak=0,
                low_streak=0,
                recovery_streak=0,
                prev_observed_at=base_time + dt.timedelta(seconds=50),
                updated_at=now,
            )
        )

    session.flush()

    return {
        "depots": _count(session, Depot),
        "users": _count(session, User),
        "memberships": _count(session, Membership),
        "vehicles": _count(session, Vehicle),
        "devices": _count(session, Device),
        "trips": _count(session, Trip),
        "readings": _count(session, Reading),
    }


def _count(session: Session, model: type) -> int:
    return int(session.execute(select(func.count()).select_from(model)).scalar_one())
