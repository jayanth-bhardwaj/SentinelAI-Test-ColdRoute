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

let csrfToken = "";

export function setCsrfToken(token: string) {
  csrfToken = token;
}

export function getCsrfToken(): string {
  return csrfToken;
}

export function newIdemKey(): string {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

export class ApiError extends Error {
  status: number;
  code: string;
  currentVersion?: number;

  constructor(status: number, code: string, message: string, currentVersion?: number) {
    super(message);
    this.status = status;
    this.code = code;
    this.currentVersion = currentVersion;
  }
}

async function request<T>(
  path: string,
  options: RequestInit & { ifMatch?: number; idempotencyKey?: string } = {},
): Promise<T> {
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string> | undefined),
  };
  const method = (options.method ?? "GET").toUpperCase();
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && method !== "HEAD" && csrfToken) {
    headers["X-CSRF-Token"] = csrfToken;
  }
  if (options.ifMatch !== undefined) {
    headers["If-Match"] = `"${options.ifMatch}"`;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }

  const resp = await fetch(path, {
    ...options,
    headers,
    credentials: "same-origin",
  });

  if (resp.status === 204) {
    return undefined as T;
  }

  let data: unknown = null;
  const ct = resp.headers.get("content-type") ?? "";
  if (ct.includes("application/json")) {
    data = await resp.json();
  }

  if (!resp.ok) {
    const obj = (data ?? {}) as { code?: string; message?: string; current_version?: number };
    throw new ApiError(
      resp.status,
      obj.code ?? `http_${resp.status}`,
      obj.message ?? `Request failed (${resp.status})`,
      obj.current_version,
    );
  }
  return data as T;
}

export const api = {
  login: async (login: string, password: string): Promise<MeResponse> => {
    const data = await request<MeResponse>("/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ login, password }),
    });
    if (data.csrf_token) setCsrfToken(data.csrf_token);
    return data;
  },
  logout: async (): Promise<void> => {
    await request<void>("/v1/auth/logout", { method: "POST" });
    setCsrfToken("");
  },
  me: () => request<MeResponse>("/v1/me"),
  ready: () =>
    request<{
      status: string;
      degraded: string[];
      oldest_work_age_seconds: number;
      missing_contact_count: number;
      notification_issues: number;
      telemetry_enabled: boolean;
    }>("/ready"),
  listVehicles: () => request<{ items: Vehicle[] }>("/v1/vehicles"),
  listTrips: (params: Record<string, string>) => {
    const qs = new URLSearchParams(params).toString();
    return request<{
      items: Trip[];
      next_cursor: string | null;
      total_count?: number;
      server_time: string;
    }>(`/v1/trips${qs ? `?${qs}` : ""}`);
  },
  getTrip: (id: string) => request<Trip>(`/v1/trips/${id}`),
  createTrip: (payload: {
    reference: string;
    origin_depot_id: string;
    destination_depot_id: string;
    vehicle_id: string;
    planned_departure_at: string;
    low_mc: number;
    high_mc: number;
    interval_seconds: number;
  }) =>
    request<Trip>("/v1/trips", {
      method: "POST",
      body: JSON.stringify(payload),
      idempotencyKey: newIdemKey(),
    }),
  tripAction: (
    id: string,
    action: "dispatch" | "cancel" | "finish" | "complete",
    version: number,
    payload: Record<string, unknown>,
  ) =>
    request<Trip>(`/v1/trips/${id}/${action}`, {
      method: "POST",
      body: JSON.stringify(payload),
      ifMatch: version,
      idempotencyKey: newIdemKey(),
    }),
  getTripReadings: (
    id: string,
    opts: { limit?: number; order?: "asc" | "desc"; cursor?: string } = {},
  ) => {
    const q = new URLSearchParams();
    q.set("limit", String(opts.limit ?? 500));
    q.set("order", opts.order ?? "desc");
    if (opts.cursor) q.set("cursor", opts.cursor);
    return request<{
      trip_id: string;
      items: ReadingPoint[];
      missing_ranges: { from_seq: number; to_seq: number }[];
      next_cursor: string | null;
      order?: string;
    }>(`/v1/trips/${id}/readings?${q.toString()}`);
  },
  listIncidents: (params: Record<string, string>) => {
    const qs = new URLSearchParams(params).toString();
    return request<{ items: Incident[] }>(`/v1/incidents${qs ? `?${qs}` : ""}`);
  },
  getIncident: (id: string) => request<Incident>(`/v1/incidents/${id}`),
  ackIncident: (id: string, version: number, note?: string) =>
    request<Incident>(`/v1/incidents/${id}/ack`, {
      method: "POST",
      body: JSON.stringify({ note: note || null }),
      ifMatch: version,
      idempotencyKey: newIdemKey(),
    }),
  closeIncident: (id: string, version: number, reason: string) =>
    request<Incident>(`/v1/incidents/${id}/close`, {
      method: "POST",
      body: JSON.stringify({ reason }),
      ifMatch: version,
      idempotencyKey: newIdemKey(),
    }),
  skipGap: (gapId: string, reason: string) =>
    request<{ id: string; resolution: string }>(`/v1/gaps/${gapId}/skip`, {
      method: "POST",
      body: JSON.stringify({ reason }),
      idempotencyKey: newIdemKey(),
    }),
  listDevices: () => request<{ items: DeviceItem[] }>("/v1/devices"),
  createDevice: (device_ref: string, vehicle_id: string | null) =>
    request<{ id: string; device_ref: string; key_version: number; credential: string }>(
      "/v1/devices",
      {
        method: "POST",
        body: JSON.stringify({ device_ref, vehicle_id }),
        idempotencyKey: newIdemKey(),
      },
    ),
  rotateDevice: (id: string) =>
    request<{ id: string; device_ref: string; key_version: number; credential: string }>(
      `/v1/devices/${id}/rotate`,
      {
        method: "POST",
        body: JSON.stringify({}),
        idempotencyKey: newIdemKey(),
      },
    ),
  disableDevice: (id: string, reason: string) =>
    request<{ id: string; disabled_at: string }>(`/v1/devices/${id}/disable`, {
      method: "POST",
      body: JSON.stringify({ reason, confirm: true }),
      idempotencyKey: newIdemKey(),
    }),
  listUsers: () => request<{ items: AdminUserItem[] }>("/v1/users"),
  createUser: (payload: {
    login: string;
    display_name: string;
    email: string;
    password: string;
    is_fleet_admin: boolean;
  }) =>
    request<{ id: string; login: string }>("/v1/users", {
      method: "POST",
      body: JSON.stringify(payload),
      idempotencyKey: newIdemKey(),
    }),
  addMembership: (user_id: string, depot_id: string, role: string) =>
    request<unknown>("/v1/memberships", {
      method: "POST",
      body: JSON.stringify({ user_id, depot_id, role }),
      idempotencyKey: newIdemKey(),
    }),
  listAudit: (entityId?: string) =>
    request<{ items: AuditEventItem[] }>(
      `/v1/audit${entityId ? `?entity_id=${encodeURIComponent(entityId)}` : ""}`,
    ),
  opsNotifications: () =>
    request<{ counts: Record<string, number>; oldest_pending_age_seconds: number }>(
      "/v1/ops/notifications",
    ),
};

export function formatTempC(tempMc: number | null | undefined): string {
  if (tempMc === null || tempMc === undefined) return "—";
  return `${(tempMc / 1000).toFixed(1)} °C`;
}

export function formatAge(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${seconds}s ago`;
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}m ${s}s ago`;
}

export function formatLocalTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    return new Intl.DateTimeFormat(undefined, {
      dateStyle: "short",
      timeStyle: "medium",
      timeZoneName: "short",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}
