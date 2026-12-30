import React, { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  api,
  formatAge,
  formatLocalTime,
  formatTempC,
} from "./api";
import { TempChart } from "./TempChart";
import type {
  AdminUserItem,
  AuditEventItem,
  DeviceItem,
  Incident,
  MeResponse,
  ReadingPoint,
  Trip,
  Vehicle,
} from "./types";

type View =
  | { kind: "board" }
  | { kind: "planner" }
  | { kind: "trip"; id: string }
  | { kind: "incidents" }
  | { kind: "incident"; id: string }
  | { kind: "admin" }
  | { kind: "audit" };

function ContactBadge({ status, age }: { status: Trip["contact_status"]; age: number | null }) {
  const cls =
    status === "online"
      ? "badge-ok"
      : status === "stale" || status === "waiting"
        ? "badge-warn"
        : status === "offline"
          ? "badge-err"
          : "badge-neutral";
  const label = status.charAt(0).toUpperCase() + status.slice(1);
  return (
    <span className={`badge ${cls}`}>
      {label}
      {age !== null ? ` (${formatAge(age)})` : ""}
    </span>
  );
}

function TempStatusText({ trip }: { trip: Trip }) {
  if (trip.last_sample_temp_mc === null) return <span>—</span>;
  const out = trip.last_sample_temp_mc > trip.high_mc || trip.last_sample_temp_mc < trip.low_mc;
  const old = trip.sample_age_seconds !== null && trip.sample_age_seconds > 30;
  return (
    <span>
      <strong>{formatTempC(trip.last_sample_temp_mc)}</strong>{" "}
      {out && <span className="badge badge-err">Out of range</span>}{" "}
      {old && <span className="badge badge-warn">Stale sample</span>}
    </span>
  );
}

export default function App() {
  const [me, setMe] = useState<MeResponse | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [view, setView] = useState<View>({ kind: "board" });

  // Login form state
  const [loginUser, setLoginUser] = useState("");
  const [loginPass, setLoginPass] = useState("");
  const [loginErr, setLoginErr] = useState<string | null>(null);

  // Fleet board state
  const [trips, setTrips] = useState<Trip[]>([]);
  const [tripsNextCursor, setTripsNextCursor] = useState<string | null>(null);
  const [tripsTotalCount, setTripsTotalCount] = useState<number | null>(null);
  const [vehicles, setVehicles] = useState<Vehicle[]>([]);
  const [boardLoading, setBoardLoading] = useState(false);
  const [boardError, setBoardError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const [originFilter, setOriginFilter] = useState("");
  const [contactFilter, setContactFilter] = useState("");
  const [incidentFilter, setIncidentFilter] = useState("");
  const [notifSummary, setNotifSummary] = useState<{
    counts: Record<string, number>;
    oldest_pending_age_seconds: number;
  } | null>(null);

  // Detail state
  const [selectedTrip, setSelectedTrip] = useState<Trip | null>(null);
  const [readings, setReadings] = useState<ReadingPoint[]>([]);
  const [readingsNextCursor, setReadingsNextCursor] = useState<string | null>(null);
  const [missingRanges, setMissingRanges] = useState<{ from_seq: number; to_seq: number }[]>([]);
  const [showTable, setShowTable] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailMsg, setDetailMsg] = useState<string | null>(null);
  const [finishSeqInput, setFinishSeqInput] = useState("");
  const [finishSeqTripId, setFinishSeqTripId] = useState<string | null>(null);
  const [completeReason, setCompleteReason] = useState("");
  const [skipReasonByGap, setSkipReasonByGap] = useState<Record<string, string>>({});

  // Incident state
  const [incidents, setIncidents] = useState<Incident[]>([]);
  const [selectedIncident, setSelectedIncident] = useState<Incident | null>(null);
  const [ackNote, setAckNote] = useState("");
  const [closeReason, setCloseReason] = useState("");
  const [incError, setIncError] = useState<string | null>(null);
  const [incMsg, setIncMsg] = useState<string | null>(null);

  // Planner state
  const [planRef, setPlanRef] = useState("");
  const [planOrigin, setPlanOrigin] = useState("");
  const [planDest, setPlanDest] = useState("");
  const [planVehicle, setPlanVehicle] = useState("");
  const [planLowC, setPlanLowC] = useState("2.0");
  const [planHighC, setPlanHighC] = useState("8.0");
  const [planMsg, setPlanMsg] = useState<string | null>(null);
  const [planErr, setPlanErr] = useState<string | null>(null);

  // Admin state
  const [devices, setDevices] = useState<DeviceItem[]>([]);
  const [adminUsers, setAdminUsers] = useState<AdminUserItem[]>([]);
  const [oneTimeSecret, setOneTimeSecret] = useState<{ label: string; value: string } | null>(null);
  const [newDevRef, setNewDevRef] = useState("");
  const [newUserLogin, setNewUserLogin] = useState("");
  const [newUserName, setNewUserName] = useState("");
  const [newUserEmail, setNewUserEmail] = useState("");
  const [newUserPass, setNewUserPass] = useState("");
  const [adminErr, setAdminErr] = useState<string | null>(null);

  // Audit state
  const [auditEvents, setAuditEvents] = useState<AuditEventItem[]>([]);
  const [auditFilter, setAuditFilter] = useState("");

  const hasOpsRole = (me?.memberships.length ?? 0) > 0;
  const isAdmin = Boolean(me?.user.is_fleet_admin);

  const canWriteDepot = useCallback(
    (depotId: string) =>
      Boolean(
        me?.memberships.some(
          (m) => m.depot_id === depotId && (m.role === "dispatcher" || m.role === "supervisor"),
        ),
      ),
    [me],
  );
  const isSupervisorDepot = useCallback(
    (depotId: string) =>
      Boolean(me?.memberships.some((m) => m.depot_id === depotId && m.role === "supervisor")),
    [me],
  );
  const canExportDepot = useCallback(
    (depotId: string) =>
      Boolean(
        me?.memberships.some(
          (m) => m.depot_id === depotId && (m.role === "supervisor" || m.role === "auditor"),
        ),
      ),
    [me],
  );

  useEffect(() => {
    api
      .me()
      .then((res) => {
        setMe(res);
        if (res.memberships.length === 0 && res.user.is_fleet_admin) {
          setView({ kind: "admin" });
        }
      })
      .catch(() => setMe(null))
      .finally(() => setAuthLoading(false));
  }, []);

  const loadBoard = useCallback(async (cursor?: string) => {
    if (!me || !hasOpsRole) return;
    setBoardLoading(true);
    try {
      const params: Record<string, string> = {};
      if (originFilter) params.origin = originFilter;
      if (contactFilter) params.contact = contactFilter;
      if (incidentFilter === "open") params.has_incident = "true";
      if (incidentFilter === "none") params.has_incident = "false";
      if (cursor) params.cursor = cursor;
      const [tripsRes, vehRes, notifRes] = await Promise.all([
        api.listTrips(params),
        api.listVehicles(),
        api.opsNotifications(),
      ]);
      if (cursor) {
        setTrips((prev) => {
          const seen = new Set(prev.map((t) => t.id));
          return [...prev, ...tripsRes.items.filter((t) => !seen.has(t.id))];
        });
      } else {
        setTrips(tripsRes.items);
      }
      setTripsNextCursor(tripsRes.next_cursor);
      setTripsTotalCount(tripsRes.total_count ?? null);
      setVehicles(vehRes.items);
      setNotifSummary(notifRes);
      setLastUpdated(tripsRes.server_time);
      setBoardError(null);
    } catch (err) {
      // Preserve last loaded rows and display stale banner on network loss
      setBoardError(err instanceof Error ? err.message : "Unable to refresh fleet board");
    } finally {
      setBoardLoading(false);
    }
  }, [me, hasOpsRole, originFilter, contactFilter, incidentFilter]);

  const loadTripDetail = useCallback(async (id: string, olderCursor?: string) => {
    setDetailError(null);
    try {
      const [t, r] = await Promise.all([
        api.getTrip(id),
        api.getTripReadings(id, { limit: 500, order: "desc", cursor: olderCursor }),
      ]);
      setSelectedTrip(t);
      if (olderCursor) {
        setReadings((prev) => {
          const byId = new Map<string, ReadingPoint>();
          for (const item of [...r.items, ...prev]) byId.set(item.id, item);
          return Array.from(byId.values()).sort((a, b) =>
            a.observed_at === b.observed_at
              ? a.id.localeCompare(b.id)
              : a.observed_at.localeCompare(b.observed_at),
          );
        });
      } else {
        setReadings(r.items);
      }
      setReadingsNextCursor(r.next_cursor);
      setMissingRanges(r.missing_ranges);
      // Issue 06: reset finishSeqInput on trip change; preserve edits only for the same trip.
      setFinishSeqTripId((prevId) => {
        if (prevId !== t.id) {
          setFinishSeqInput(t.final_seq !== null ? String(t.final_seq) : "");
        } else if (t.final_seq !== null) {
          setFinishSeqInput(String(t.final_seq));
        }
        return t.id;
      });
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to load trip");
    }
  }, []);

  const loadIncidents = useCallback(async () => {
    if (!me || !hasOpsRole) return;
    try {
      const res = await api.listIncidents({});
      setIncidents(res.items);
      setIncError(null);
    } catch (err) {
      setIncError(err instanceof Error ? err.message : "Failed to load incidents");
    }
  }, [me, hasOpsRole]);

  const loadIncidentDetail = useCallback(async (id: string) => {
    try {
      const res = await api.getIncident(id);
      setSelectedIncident(res);
      setIncError(null);
    } catch (err) {
      setIncError(err instanceof Error ? err.message : "Failed to load incident");
    }
  }, []);

  const loadAdmin = useCallback(async () => {
    if (!me || !isAdmin) return;
    try {
      const [d, u] = await Promise.all([api.listDevices(), api.listUsers()]);
      setDevices(d.items);
      setAdminUsers(u.items);
      setAdminErr(null);
    } catch (err) {
      setAdminErr(err instanceof Error ? err.message : "Failed to load administration data");
    }
  }, [me, isAdmin]);

  const loadAudit = useCallback(async () => {
    try {
      const res = await api.listAudit(auditFilter.trim() || undefined);
      setAuditEvents(res.items);
    } catch {
      setAuditEvents([]);
    }
  }, [auditFilter]);

  // Poll every 10 seconds while tab is visible
  useEffect(() => {
    if (!me) return;
    const refresh = () => {
      if (document.visibilityState !== "visible") return;
      if (view.kind === "board") void loadBoard();
      else if (view.kind === "trip") void loadTripDetail(view.id);
      else if (view.kind === "incidents") void loadIncidents();
      else if (view.kind === "incident") void loadIncidentDetail(view.id);
    };
    refresh();
    if (view.kind === "admin") void loadAdmin();
    if (view.kind === "audit") void loadAudit();
    if (view.kind === "planner" && hasOpsRole) void loadBoard();
    const timer = window.setInterval(refresh, 10_000);
    return () => window.clearInterval(timer);
  }, [
    me,
    view,
    hasOpsRole,
    loadBoard,
    loadTripDetail,
    loadIncidents,
    loadIncidentDetail,
    loadAdmin,
    loadAudit,
  ]);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setLoginErr(null);
    try {
      const res = await api.login(loginUser.trim(), loginPass);
      setMe(res);
      setLoginPass("");
      if (res.memberships.length === 0 && res.user.is_fleet_admin) {
        setView({ kind: "admin" });
      } else {
        setView({ kind: "board" });
      }
    } catch (err) {
      setLoginErr(err instanceof Error ? err.message : "Sign-in failed");
    }
  }

  async function handleLogout() {
    try {
      await api.logout();
    } catch {
      // clear local state regardless
    }
    setMe(null);
    setTrips([]);
    setSelectedTrip(null);
    setView({ kind: "board" });
  }

  async function handleCreateTrip(e: React.FormEvent) {
    e.preventDefault();
    setPlanErr(null);
    setPlanMsg(null);
    try {
      const lowMc = Math.round(parseFloat(planLowC) * 1000);
      const highMc = Math.round(parseFloat(planHighC) * 1000);
      const originId = planOrigin || me?.memberships[0]?.depot_id || "";
      const destId = planDest || me?.depots.find((d) => d.id !== originId)?.id || "";
      const vehId = planVehicle || vehicles[0]?.id || "";
      const created = await api.createTrip({
        reference: planRef.trim(),
        origin_depot_id: originId,
        destination_depot_id: destId,
        vehicle_id: vehId,
        planned_departure_at: new Date().toISOString(),
        low_mc: lowMc,
        high_mc: highMc,
        interval_seconds: 10,
      });
      setPlanMsg(`Created planned trip ${created.reference}`);
      setPlanRef("");
      setView({ kind: "trip", id: created.id });
    } catch (err) {
      setPlanErr(err instanceof Error ? err.message : "Failed to create trip");
    }
  }

  async function runTripAction(
    action: "dispatch" | "cancel" | "finish" | "complete",
    payload: Record<string, unknown>,
  ) {
    if (!selectedTrip) return;
    setDetailError(null);
    setDetailMsg(null);
    try {
      const updated = await api.tripAction(selectedTrip.id, action, selectedTrip.version, payload);
      setSelectedTrip(updated);
      setDetailMsg(`Trip ${updated.reference} updated to ${updated.state} (v${updated.version}).`);
      void loadTripDetail(updated.id);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 412 || err.status === 409)) {
        setDetailError(`${err.message} (Reloaded latest state.)`);
        void loadTripDetail(selectedTrip.id);
      } else {
        setDetailError(err instanceof Error ? err.message : "Action failed");
      }
    }
  }

  if (authLoading) {
    return (
      <div className="container">
        <p role="status">Loading ColdRoute console...</p>
      </div>
    );
  }

  if (!me) {
    return (
      <main className="login-shell">
        <div className="card">
          <h1 style={{ marginTop: 0 }}>ColdRoute</h1>
          <p style={{ color: "var(--muted)", marginTop: 0 }}>
            Private staging cold-chain dispatch console
          </p>
          {loginErr && (
            <div className="banner banner-error" role="alert">
              {loginErr}
            </div>
          )}
          <form onSubmit={handleLogin} style={{ display: "grid", gap: "0.75rem" }}>
            <label className="field">
              Login
              <input
                type="text"
                name="login"
                autoComplete="username"
                value={loginUser}
                onChange={(e) => setLoginUser(e.target.value)}
                required
              />
            </label>
            <label className="field">
              Password
              <input
                type="password"
                name="password"
                autoComplete="current-password"
                value={loginPass}
                onChange={(e) => setLoginPass(e.target.value)}
                required
              />
            </label>
            <button type="submit" className="btn">
              Sign in
            </button>
          </form>
        </div>
      </main>
    );
  }

  return (
    <div>
      <header className="topbar">
        <div className="topbar-brand">
          <span>ColdRoute</span>
          <span style={{ fontWeight: 400, opacity: 0.8, fontSize: "0.85rem" }}>
            {me.user.display_name} ({me.memberships.map((m) => `${m.depot_code}:${m.role}`).join(", ") || (isAdmin ? "fleet_admin" : "no-role")})
          </span>
        </div>
        <nav className="topbar-nav" aria-label="Primary">
          {hasOpsRole && (
            <>
              <button
                type="button"
                className={`nav-btn ${view.kind === "board" ? "active" : ""}`}
                onClick={() => setView({ kind: "board" })}
              >
                Fleet Board
              </button>
              <button
                type="button"
                className={`nav-btn ${view.kind === "planner" ? "active" : ""}`}
                onClick={() => setView({ kind: "planner" })}
              >
                Trip Planner
              </button>
              <button
                type="button"
                className={`nav-btn ${view.kind === "incidents" || view.kind === "incident" ? "active" : ""}`}
                onClick={() => setView({ kind: "incidents" })}
              >
                Incidents
              </button>
            </>
          )}
          {isAdmin && (
            <button
              type="button"
              className={`nav-btn ${view.kind === "admin" ? "active" : ""}`}
              onClick={() => setView({ kind: "admin" })}
            >
              Administration
            </button>
          )}
          <button
            type="button"
            className={`nav-btn ${view.kind === "audit" ? "active" : ""}`}
            onClick={() => setView({ kind: "audit" })}
          >
            Audit
          </button>
          <button type="button" className="nav-btn" onClick={handleLogout}>
            Sign out
          </button>
        </nav>
      </header>

      <main className="container">
        {view.kind === "board" && hasOpsRole && (
          <section aria-labelledby="board-heading">
            <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", marginBottom: "0.75rem" }}>
              <h1 id="board-heading" style={{ margin: 0, fontSize: "1.35rem" }}>
                Fleet Operations Board
              </h1>
              <div style={{ fontSize: "0.85rem", color: "var(--muted)" }} aria-live="polite">
                {lastUpdated ? `Updated ${formatLocalTime(lastUpdated)}` : "Not yet synced"}
                {boardLoading ? " · refreshing…" : ""}
              </div>
            </div>

            {boardError && (
              <div className="banner banner-warn" role="alert">
                Stale data — connection interrupted ({boardError}). Preserving last loaded values.
              </div>
            )}

            {notifSummary && (notifSummary.counts.failed > 0 || notifSummary.counts.uncertain > 0) && (
              <div className="banner banner-error" role="alert">
                Notification attention: {notifSummary.counts.failed} failed,{" "}
                {notifSummary.counts.uncertain} uncertain, {notifSummary.counts.pending} pending
                (oldest {notifSummary.oldest_pending_age_seconds}s).
              </div>
            )}

            <div className="card">
              <div className="controls-row">
                <label className="field">
                  Origin
                  <select value={originFilter} onChange={(e) => setOriginFilter(e.target.value)}>
                    <option value="">All authorized</option>
                    {Array.from(new Set(me.memberships.map((m) => m.depot_code))).map((code) => (
                      <option key={code} value={code}>
                        {code}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field">
                  Contact
                  <select value={contactFilter} onChange={(e) => setContactFilter(e.target.value)}>
                    <option value="">All</option>
                    <option value="online">Online</option>
                    <option value="stale">Stale</option>
                    <option value="offline">Offline</option>
                    <option value="waiting">Waiting</option>
                  </select>
                </label>
                <label className="field">
                  Incidents
                  <select value={incidentFilter} onChange={(e) => setIncidentFilter(e.target.value)}>
                    <option value="">All</option>
                    <option value="open">Open incident</option>
                    <option value="none">No open incident</option>
                  </select>
                </label>
                <button type="button" className="btn btn-secondary" onClick={() => void loadBoard()}>
                  Refresh
                </button>
              </div>

              {trips.length === 0 ? (
                <p role="status" style={{ color: "var(--muted)" }}>
                  No trips match the current filters.
                </p>
              ) : (
                <>
                  <div className="desktop-table">
                    <table>
                      <thead>
                        <tr>
                          <th>Run</th>
                          <th>Route</th>
                          <th>Vehicle</th>
                          <th>State</th>
                          <th>Contact</th>
                          <th>Temperature</th>
                          <th>Progress</th>
                          <th>Incidents</th>
                          <th>Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {trips.map((t) => (
                          <tr key={t.id}>
                            <td className="mono">{t.reference}</td>
                            <td>
                              {t.origin_code} → {t.destination_code}
                            </td>
                            <td className="mono">{t.vehicle_tag}</td>
                            <td>
                              <span className="badge badge-neutral">{t.state}</span>
                              {t.incomplete && (
                                <>
                                  {" "}
                                  <span className="badge badge-warn">Incomplete</span>
                                </>
                              )}
                            </td>
                            <td>
                              <ContactBadge status={t.contact_status} age={t.contact_age_seconds} />
                            </td>
                            <td>
                              <TempStatusText trip={t} />
                            </td>
                            <td className="mono">
                              eval {t.through_seq}
                              {t.evaluation_pending && (
                                <>
                                  {" "}
                                  <span className="badge badge-warn">
                                    Pending (recv {t.last_sample_seq})
                                  </span>
                                </>
                              )}
                            </td>
                            <td>
                              {t.open_incident_count > 0 ? (
                                <span className="badge badge-err">
                                  {t.open_incident_count} open
                                </span>
                              ) : (
                                <span className="badge badge-ok">None</span>
                              )}
                              {t.open_gap_count > 0 && (
                                <>
                                  {" "}
                                  <span className="badge badge-warn">{t.open_gap_count} gap</span>
                                </>
                              )}
                            </td>
                            <td>
                              <button
                                type="button"
                                className="btn btn-secondary"
                                onClick={() => setView({ kind: "trip", id: t.id })}
                              >
                                {t.open_incident_count > 0 ? "Review" : "Details"}
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  {/* Mobile stacked cards at <= 720px (e.g. 390px) */}
                  <div className="trip-cards">
                    {trips.map((t) => (
                      <article key={t.id} className="trip-card">
                        <div className="trip-card-row">
                          <strong className="mono">{t.reference}</strong>
                          <span className="badge badge-neutral">{t.state}</span>
                        </div>
                        <div className="trip-card-row">
                          <span>
                            {t.origin_code} → {t.destination_code} ·{" "}
                            <span className="mono">{t.vehicle_tag}</span>
                          </span>
                          <ContactBadge status={t.contact_status} age={t.contact_age_seconds} />
                        </div>
                        <div className="trip-card-row">
                          <TempStatusText trip={t} />
                          {t.open_incident_count > 0 && (
                            <span className="badge badge-err">{t.open_incident_count} incident</span>
                          )}
                        </div>
                        <div style={{ marginTop: "0.5rem" }}>
                          <button
                            type="button"
                            className="btn"
                            style={{ width: "100%" }}
                            onClick={() => setView({ kind: "trip", id: t.id })}
                          >
                            {t.open_incident_count > 0 ? "Review trip" : "View details"}
                          </button>
                        </div>
                      </article>
                    ))}
                  </div>
                  {(tripsNextCursor || tripsTotalCount !== null) && (
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "0.75rem", gap: "0.5rem" }}>
                      <span style={{ fontSize: "0.85rem", color: "var(--muted)" }}>
                        Showing {trips.length}
                        {tripsTotalCount !== null ? ` of ${tripsTotalCount}` : ""} trips
                      </span>
                      {tripsNextCursor && (
                        <button
                          type="button"
                          className="btn btn-secondary"
                          disabled={boardLoading}
                          onClick={() => void loadBoard(tripsNextCursor)}
                        >
                          Load more trips
                        </button>
                      )}
                    </div>
                  )}
                </>
              )}
            </div>
          </section>
        )}

        {view.kind === "planner" && hasOpsRole && (
          <section className="card" aria-labelledby="planner-heading">
            <h1 id="planner-heading" style={{ marginTop: 0 }}>
              Plan New Trip
            </h1>
            {planErr && (
              <div className="banner banner-error" role="alert">
                {planErr}
              </div>
            )}
            {planMsg && (
              <div className="banner banner-ok" role="status">
                {planMsg}
              </div>
            )}
            <form onSubmit={handleCreateTrip} className="grid-2">
              <label className="field">
                Trip reference
                <input
                  value={planRef}
                  onChange={(e) => setPlanRef(e.target.value)}
                  placeholder="e.g. CR-104"
                  required
                />
              </label>
              <label className="field">
                Origin depot
                <select value={planOrigin} onChange={(e) => setPlanOrigin(e.target.value)}>
                  {me.memberships
                    .filter((m) => m.role === "dispatcher" || m.role === "supervisor")
                    .map((m) => (
                      <option key={`${m.depot_id}-${m.role}`} value={m.depot_id}>
                        {m.depot_name} ({m.depot_code})
                      </option>
                    ))}
                </select>
              </label>
              <label className="field">
                Destination depot
                <select value={planDest} onChange={(e) => setPlanDest(e.target.value)}>
                  {me.depots.map((d) => (
                    <option key={d.id} value={d.id}>
                      {d.name} ({d.code})
                    </option>
                  ))}
                </select>
              </label>
              <label className="field">
                Vehicle
                <select value={planVehicle} onChange={(e) => setPlanVehicle(e.target.value)}>
                  {vehicles.map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.fleet_tag} {v.device_ref ? `(${v.device_ref})` : "(no device)"}{" "}
                      {v.busy ? "[BUSY]" : ""}
                    </option>
                  ))}
                </select>
              </label>
              <label className="field">
                Lower limit (°C)
                <input
                  type="number"
                  step="0.1"
                  value={planLowC}
                  onChange={(e) => setPlanLowC(e.target.value)}
                  required
                />
              </label>
              <label className="field">
                Upper limit (°C)
                <input
                  type="number"
                  step="0.1"
                  value={planHighC}
                  onChange={(e) => setPlanHighC(e.target.value)}
                  required
                />
              </label>
              <div style={{ gridColumn: "1 / -1" }}>
                <button type="submit" className="btn">
                  Create planned trip
                </button>
              </div>
            </form>
          </section>
        )}

        {view.kind === "trip" && (
          <section>
            <button
              type="button"
              className="btn btn-secondary"
              style={{ marginBottom: "0.75rem" }}
              onClick={() => setView({ kind: "board" })}
            >
              ← Back to fleet board
            </button>
            {detailError && (
              <div className="banner banner-error" role="alert">
                {detailError}
              </div>
            )}
            {detailMsg && (
              <div className="banner banner-ok" role="status">
                {detailMsg}
              </div>
            )}
            {selectedTrip && (
              <>
                <div className="card">
                  <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "center", gap: "0.5rem" }}>
                    <h1 style={{ margin: 0 }} className="mono">
                      {selectedTrip.reference} — {selectedTrip.origin_code} → {selectedTrip.destination_code}
                    </h1>
                    <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                      <ContactBadge status={selectedTrip.contact_status} age={selectedTrip.contact_age_seconds} />
                      <span className="badge badge-neutral">
                        {selectedTrip.state} (v{selectedTrip.version})
                      </span>
                      {selectedTrip.incomplete && (
                        <span className="badge badge-warn">Incomplete</span>
                      )}
                      {canExportDepot(selectedTrip.origin_depot_id) && (
                        <a
                          className="btn btn-secondary"
                          href={`/v1/trips/${selectedTrip.id}/report.csv`}
                          download
                        >
                          Export CSV (UTC)
                        </a>
                      )}
                    </div>
                  </div>

                  <div className="kv-grid" style={{ marginTop: "0.85rem" }}>
                    <div className="kv-item">
                      <div className="kv-label">Vehicle / Device</div>
                      <div className="kv-value mono">
                        {selectedTrip.vehicle_tag} / {selectedTrip.device_ref ?? "unassigned"}
                      </div>
                    </div>
                    <div className="kv-item">
                      <div className="kv-label">Safe Range</div>
                      <div className="kv-value">
                        {formatTempC(selectedTrip.low_mc)} to {formatTempC(selectedTrip.high_mc)}
                      </div>
                    </div>
                    <div className="kv-item">
                      <div className="kv-label">Latest Reading</div>
                      <div className="kv-value">{formatTempC(selectedTrip.last_sample_temp_mc)}</div>
                    </div>
                    <div className="kv-item">
                      <div className="kv-label">Cursor / Accepted</div>
                      <div className="kv-value mono">
                        {selectedTrip.through_seq} / {selectedTrip.last_sample_seq ?? 0}
                      </div>
                    </div>
                    <div className="kv-item">
                      <div className="kv-label">Last Observed</div>
                      <div className="kv-value">{formatLocalTime(selectedTrip.last_observed_at)}</div>
                    </div>
                    <div className="kv-item">
                      <div className="kv-label">Last Received</div>
                      <div className="kv-value">{formatLocalTime(selectedTrip.last_received_at)}</div>
                    </div>
                  </div>

                  {canWriteDepot(selectedTrip.origin_depot_id) && (
                    <div className="controls-row">
                      {selectedTrip.state === "planned" && (
                        <>
                          <button
                            type="button"
                            className="btn"
                            onClick={() => void runTripAction("dispatch", {})}
                          >
                            Dispatch trip
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger"
                            onClick={() => void runTripAction("cancel", { reason: "Cancelled by operator" })}
                          >
                            Cancel trip
                          </button>
                        </>
                      )}
                      {selectedTrip.state === "active" && (
                        <>
                          <label className="field">
                            Recorder sealed final seq
                            <input
                              type="number"
                              min={0}
                              step={1}
                              value={finishSeqTripId === selectedTrip.id ? finishSeqInput : ""}
                              onChange={(e) => {
                                setFinishSeqTripId(selectedTrip.id);
                                setFinishSeqInput(e.target.value);
                              }}
                              placeholder="Enter sealed seq"
                              style={{ width: 140 }}
                            />
                          </label>
                          <button
                            type="button"
                            className="btn"
                            disabled={
                              finishSeqTripId !== selectedTrip.id ||
                              finishSeqInput.trim() === "" ||
                              Number.isNaN(Number(finishSeqInput)) ||
                              Number(finishSeqInput) < 0
                            }
                            onClick={() =>
                              void runTripAction("finish", {
                                final_seq: parseInt(finishSeqInput, 10),
                              })
                            }
                          >
                            Seal final sequence
                          </button>
                        </>
                      )}
                      {selectedTrip.state === "finishing" && (
                        <>
                          <button
                            type="button"
                            className="btn"
                            onClick={() => void runTripAction("complete", { as_exception: false })}
                          >
                            Complete trip
                          </button>
                          {isSupervisorDepot(selectedTrip.origin_depot_id) && (
                            <>
                              <label className="field">
                                Exception reason (10–500 chars)
                                <input
                                  value={completeReason}
                                  onChange={(e) => setCompleteReason(e.target.value)}
                                  placeholder="Supervisor exception reason"
                                />
                              </label>
                              <button
                                type="button"
                                className="btn btn-danger"
                                onClick={() =>
                                  void runTripAction("complete", {
                                    as_exception: true,
                                    reason: completeReason,
                                  })
                                }
                              >
                                Complete as exception
                              </button>
                            </>
                          )}
                        </>
                      )}
                    </div>
                  )}
                </div>

                <div className="card">
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.5rem", flexWrap: "wrap", gap: "0.5rem" }}>
                    <h2 style={{ margin: 0, fontSize: "1.1rem" }}>
                      Temperature History ({readings.length} loaded)
                    </h2>
                    <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                      {readingsNextCursor && (
                        <button
                          type="button"
                          className="btn btn-secondary"
                          onClick={() => void loadTripDetail(selectedTrip.id, readingsNextCursor)}
                        >
                          Load older readings
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => setShowTable((s) => !s)}
                      >
                        {showTable ? "Show chart" : "Show table alternative"}
                      </button>
                    </div>
                  </div>
                  {showTable ? (
                    <table>
                      <thead>
                        <tr>
                          <th>Seq</th>
                          <th>Temperature</th>
                          <th>Observed (local)</th>
                          <th>Received (local)</th>
                          <th>Delay</th>
                          <th>Disposition</th>
                        </tr>
                      </thead>
                      <tbody>
                        {readings.map((pt) => (
                          <tr key={pt.id}>
                            <td className="mono">{pt.seq}</td>
                            <td>{formatTempC(pt.temp_mc)}</td>
                            <td>{formatLocalTime(pt.observed_at)}</td>
                            <td>{formatLocalTime(pt.received_at)}</td>
                            <td>
                              {pt.delay_seconds}s{" "}
                              {pt.delayed && <span className="badge badge-warn">Delayed</span>}
                            </td>
                            <td>{pt.disposition}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <TempChart
                      readings={readings}
                      lowMc={selectedTrip.low_mc}
                      highMc={selectedTrip.high_mc}
                      missingRanges={missingRanges}
                    />
                  )}
                </div>

                {selectedTrip.gaps && selectedTrip.gaps.length > 0 && (
                  <div className="card">
                    <h2 style={{ marginTop: 0, fontSize: "1.1rem" }}>Sequence Gaps</h2>
                    <table>
                      <thead>
                        <tr>
                          <th>Interval</th>
                          <th>Status</th>
                          <th>Late evidence</th>
                          <th>Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {selectedTrip.gaps.map((g) => (
                          <tr key={g.id}>
                            <td className="mono">
                              {g.from_seq}–{g.to_seq}
                            </td>
                            <td>{g.resolution ?? "open"}</td>
                            <td>{g.late_evidence_after_skip ? "Yes — review" : "No"}</td>
                            <td>
                              {!g.resolved_at && isSupervisorDepot(selectedTrip.origin_depot_id) && (
                                <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                                  <input
                                    placeholder="Skip reason (10+ chars)"
                                    value={skipReasonByGap[g.id] ?? ""}
                                    onChange={(e) =>
                                      setSkipReasonByGap((prev) => ({
                                        ...prev,
                                        [g.id]: e.target.value,
                                      }))
                                    }
                                  />
                                  <button
                                    type="button"
                                    className="btn btn-danger"
                                    onClick={() => {
                                      void api
                                        .skipGap(g.id, skipReasonByGap[g.id] ?? "")
                                        .then(() => loadTripDetail(selectedTrip.id))
                                        .catch((err) =>
                                          setDetailError(
                                            err instanceof Error ? err.message : "Skip failed",
                                          ),
                                        );
                                    }}
                                  >
                                    Skip interval
                                  </button>
                                </div>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </>
            )}
          </section>
        )}

        {view.kind === "incidents" && (
          <section className="card">
            <h1 style={{ marginTop: 0 }}>Incidents</h1>
            {incError && (
              <div className="banner banner-error" role="alert">
                {incError}
              </div>
            )}
            {incidents.length === 0 ? (
              <p role="status" style={{ color: "var(--muted)" }}>
                No incidents recorded for your authorized depots.
              </p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th>Trip</th>
                    <th>Kind</th>
                    <th>Status</th>
                    <th>Owner</th>
                    <th>Detected</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {incidents.map((inc) => (
                    <tr key={inc.id}>
                      <td className="mono">{inc.trip_reference}</td>
                      <td>
                        {inc.kind}
                        {inc.direction ? ` (${inc.direction})` : ""}
                      </td>
                      <td>
                        <span
                          className={`badge ${
                            inc.status === "closed"
                              ? "badge-ok"
                              : inc.status === "ready_to_close"
                                ? "badge-warn"
                                : "badge-err"
                          }`}
                        >
                          {inc.status.replaceAll("_", " ")}
                        </span>
                      </td>
                      <td>{inc.owner_login ?? "Unassigned"}</td>
                      <td>{formatLocalTime(inc.detected_at)}</td>
                      <td>
                        <button
                          type="button"
                          className="btn btn-secondary"
                          onClick={() => setView({ kind: "incident", id: inc.id })}
                        >
                          Review
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        )}

        {view.kind === "incident" && selectedIncident && (
          <section>
            <button
              type="button"
              className="btn btn-secondary"
              style={{ marginBottom: "0.75rem" }}
              onClick={() => setView({ kind: "incidents" })}
            >
              ← Back to incidents
            </button>
            {incError && (
              <div className="banner banner-error" role="alert">
                {incError}
              </div>
            )}
            {incMsg && (
              <div className="banner banner-ok" role="status">
                {incMsg}
              </div>
            )}
            <div className="card">
              <h1 style={{ marginTop: 0 }}>
                {selectedIncident.trip_reference} · {selectedIncident.kind} incident (v
                {selectedIncident.version})
              </h1>
              <div className="kv-grid">
                <div className="kv-item">
                  <div className="kv-label">Status</div>
                  <div className="kv-value">{selectedIncident.status.replaceAll("_", " ")}</div>
                </div>
                <div className="kv-item">
                  <div className="kv-label">Owner</div>
                  <div className="kv-value">{selectedIncident.owner_login ?? "Unassigned"}</div>
                </div>
                <div className="kv-item">
                  <div className="kv-label">Peak / Min</div>
                  <div className="kv-value">
                    {formatTempC(selectedIncident.peak_mc)} / {formatTempC(selectedIncident.min_mc)}
                  </div>
                </div>
                <div className="kv-item">
                  <div className="kv-label">Started / Detected</div>
                  <div className="kv-value" style={{ fontSize: "0.82rem" }}>
                    {formatLocalTime(selectedIncident.started_at)} /{" "}
                    {formatLocalTime(selectedIncident.detected_at)}
                  </div>
                </div>
                <div className="kv-item">
                  <div className="kv-label">Recovered</div>
                  <div className="kv-value" style={{ fontSize: "0.82rem" }}>
                    {formatLocalTime(selectedIncident.recovered_at)}
                  </div>
                </div>
                <div className="kv-item">
                  <div className="kv-label">Escalated</div>
                  <div className="kv-value" style={{ fontSize: "0.82rem" }}>
                    {formatLocalTime(selectedIncident.escalated_at)}
                  </div>
                </div>
              </div>

              {!selectedIncident.closed_at &&
                canWriteDepot(selectedIncident.origin_depot_id) &&
                !selectedIncident.acknowledged_at && (
                  <div className="controls-row">
                    <label className="field">
                      Acknowledgement note (optional)
                      <input value={ackNote} onChange={(e) => setAckNote(e.target.value)} />
                    </label>
                    <button
                      type="button"
                      className="btn"
                      onClick={() => {
                        setIncError(null);
                        setIncMsg(null);
                        void api
                          .ackIncident(selectedIncident.id, selectedIncident.version, ackNote)
                          .then((u) => {
                            setIncMsg(`Acknowledged (v${u.version}).`);
                            void loadIncidentDetail(u.id);
                          })
                          .catch((err) => {
                            setIncError(
                              err instanceof Error ? err.message : "Acknowledgement failed",
                            );
                            if (err instanceof ApiError && err.status === 412) {
                              void loadIncidentDetail(selectedIncident.id);
                            }
                          });
                      }}
                    >
                      Acknowledge
                    </button>
                  </div>
                )}

              {!selectedIncident.closed_at &&
                isSupervisorDepot(selectedIncident.origin_depot_id) &&
                selectedIncident.acknowledged_at &&
                selectedIncident.recovered_at && (
                  <div className="controls-row">
                    <label className="field" style={{ flex: 1 }}>
                      Closure reason (10–500 characters)
                      <input
                        value={closeReason}
                        onChange={(e) => setCloseReason(e.target.value)}
                        placeholder="Describe verification and disposition"
                      />
                    </label>
                    <button
                      type="button"
                      className="btn"
                      onClick={() => {
                        setIncError(null);
                        setIncMsg(null);
                        void api
                          .closeIncident(
                            selectedIncident.id,
                            selectedIncident.version,
                            closeReason,
                          )
                          .then((u) => {
                            setIncMsg(`Incident closed (v${u.version}).`);
                            void loadIncidentDetail(u.id);
                          })
                          .catch((err) => {
                            setIncError(err instanceof Error ? err.message : "Closure failed");
                            if (err instanceof ApiError && err.status === 412) {
                              void loadIncidentDetail(selectedIncident.id);
                            }
                          });
                      }}
                    >
                      Close incident
                    </button>
                  </div>
                )}
            </div>

            {selectedIncident.events && (
              <div className="card">
                <h2 style={{ marginTop: 0, fontSize: "1.1rem" }}>Timeline</h2>
                <table>
                  <thead>
                    <tr>
                      <th>Ver</th>
                      <th>Transition</th>
                      <th>Seq</th>
                      <th>Temp</th>
                      <th>Actor</th>
                      <th>Occurred</th>
                      <th>Reason</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedIncident.events.map((ev) => (
                      <tr key={ev.id}>
                        <td className="mono">v{ev.version}</td>
                        <td>{ev.transition}</td>
                        <td className="mono">
                          {ev.seq_from ?? "—"}
                          {ev.seq_to && ev.seq_to !== ev.seq_from ? `–${ev.seq_to}` : ""}
                        </td>
                        <td>{formatTempC(ev.temp_mc)}</td>
                        <td className="mono">{ev.actor_ref ?? ev.actor_class}</td>
                        <td>{formatLocalTime(ev.occurred_at)}</td>
                        <td>{ev.reason ?? "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {selectedIncident.notifications && (
              <div className="card">
                <h2 style={{ marginTop: 0, fontSize: "1.1rem" }}>Notification Jobs</h2>
                <table>
                  <thead>
                    <tr>
                      <th>Action</th>
                      <th>Recipient</th>
                      <th>Status</th>
                      <th>Attempts</th>
                      <th>Message-ID</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selectedIncident.notifications.map((n) => (
                      <tr key={n.id}>
                        <td>
                          {n.action}
                          {n.delayed_history ? " (delayed history)" : ""}
                        </td>
                        <td>{n.recipient_email}</td>
                        <td>{n.status}</td>
                        <td>{n.attempts}</td>
                        <td className="mono">{n.message_id_header}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        )}

        {view.kind === "admin" && isAdmin && (
          <section>
            <h1 style={{ marginTop: 0 }}>Fleet Administration</h1>
            {adminErr && (
              <div className="banner banner-error" role="alert">
                {adminErr}
              </div>
            )}
            {oneTimeSecret && (
              <div className="banner banner-warn" role="alert">
                <strong>One-time credential ({oneTimeSecret.label}):</strong>{" "}
                <code className="mono">{oneTimeSecret.value}</code> — store securely; it will not be
                shown again.
              </div>
            )}

            <div className="card">
              <h2 style={{ marginTop: 0 }}>Devices</h2>
              <div className="controls-row">
                <label className="field">
                  New device reference
                  <input
                    value={newDevRef}
                    onChange={(e) => setNewDevRef(e.target.value)}
                    placeholder="DEV-13"
                  />
                </label>
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    if (!newDevRef.trim()) return;
                    void api
                      .createDevice(newDevRef.trim(), null)
                      .then((res) => {
                        setOneTimeSecret({ label: res.device_ref, value: res.credential });
                        setNewDevRef("");
                        void loadAdmin();
                      })
                      .catch((err) =>
                        setAdminErr(err instanceof Error ? err.message : "Enroll failed"),
                      );
                  }}
                >
                  Enroll device
                </button>
              </div>
              <table>
                <thead>
                  <tr>
                    <th>Ref</th>
                    <th>Vehicle</th>
                    <th>Key ver</th>
                    <th>Status</th>
                    <th>Last contact</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {devices.map((d) => (
                    <tr key={d.id}>
                      <td className="mono">{d.device_ref}</td>
                      <td className="mono">{d.vehicle_tag ?? "unpaired"}</td>
                      <td>v{d.key_version}</td>
                      <td>
                        {d.disabled_at ? (
                          <span className="badge badge-err">Disabled</span>
                        ) : (
                          <span className="badge badge-ok">Active</span>
                        )}
                      </td>
                      <td>{formatLocalTime(d.last_contact_at)}</td>
                      <td style={{ display: "flex", gap: "0.4rem" }}>
                        <button
                          type="button"
                          className="btn btn-secondary"
                          onClick={() => {
                            void api
                              .rotateDevice(d.id)
                              .then((res) => {
                                setOneTimeSecret({
                                  label: `${res.device_ref} v${res.key_version}`,
                                  value: res.credential,
                                });
                                void loadAdmin();
                              })
                              .catch((err) =>
                                setAdminErr(err instanceof Error ? err.message : "Rotate failed"),
                              );
                          }}
                        >
                          Rotate key
                        </button>
                        {!d.disabled_at && (
                          <button
                            type="button"
                            className="btn btn-danger"
                            onClick={() => {
                              void api
                                .disableDevice(d.id, "Disabled by fleet admin")
                                .then(() => loadAdmin())
                                .catch((err) =>
                                  setAdminErr(
                                    err instanceof Error ? err.message : "Disable failed",
                                  ),
                                );
                            }}
                          >
                            Disable
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="card">
              <h2 style={{ marginTop: 0 }}>Accounts</h2>
              <div className="controls-row">
                <label className="field">
                  Login
                  <input value={newUserLogin} onChange={(e) => setNewUserLogin(e.target.value)} />
                </label>
                <label className="field">
                  Display name
                  <input value={newUserName} onChange={(e) => setNewUserName(e.target.value)} />
                </label>
                <label className="field">
                  Email
                  <input value={newUserEmail} onChange={(e) => setNewUserEmail(e.target.value)} />
                </label>
                <label className="field">
                  Initial password
                  <input
                    type="password"
                    value={newUserPass}
                    onChange={(e) => setNewUserPass(e.target.value)}
                  />
                </label>
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    void api
                      .createUser({
                        login: newUserLogin,
                        display_name: newUserName,
                        email: newUserEmail,
                        password: newUserPass,
                        is_fleet_admin: false,
                      })
                      .then(() => {
                        setNewUserLogin("");
                        setNewUserName("");
                        setNewUserEmail("");
                        setNewUserPass("");
                        void loadAdmin();
                      })
                      .catch((err) =>
                        setAdminErr(err instanceof Error ? err.message : "Create user failed"),
                      );
                  }}
                >
                  Create user
                </button>
              </div>
              <table>
                <thead>
                  <tr>
                    <th>Login</th>
                    <th>Name</th>
                    <th>Roles</th>
                    <th>Admin</th>
                  </tr>
                </thead>
                <tbody>
                  {adminUsers.map((u) => (
                    <tr key={u.id}>
                      <td className="mono">{u.login}</td>
                      <td>{u.display_name}</td>
                      <td>
                        {u.memberships.map((m) => `${m.depot_code}:${m.role}`).join(", ") || "—"}
                      </td>
                      <td>{u.is_fleet_admin ? "Yes" : "No"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}

        {view.kind === "audit" && (
          <section className="card">
            <h1 style={{ marginTop: 0 }}>Audit Log</h1>
            <div className="controls-row">
              <label className="field">
                Filter by entity ID
                <input
                  value={auditFilter}
                  onChange={(e) => setAuditFilter(e.target.value)}
                  placeholder="Optional trip/incident ID"
                />
              </label>
              <button type="button" className="btn btn-secondary" onClick={() => void loadAudit()}>
                Refresh
              </button>
            </div>
            <table>
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Actor</th>
                  <th>Action</th>
                  <th>Entity</th>
                  <th>Version</th>
                  <th>Reason</th>
                </tr>
              </thead>
              <tbody>
                {auditEvents.map((ev) => (
                  <tr key={ev.id}>
                    <td>{formatLocalTime(ev.occurred_at)}</td>
                    <td className="mono">{ev.actor_ref}</td>
                    <td>{ev.action}</td>
                    <td className="mono">
                      {ev.entity_type}:{ev.entity_id.slice(0, 12)}
                    </td>
                    <td className="mono">
                      {ev.before_version ?? "—"} → {ev.after_version ?? "—"}
                    </td>
                    <td>{ev.reason_code ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        )}
      </main>
    </div>
  );
}
