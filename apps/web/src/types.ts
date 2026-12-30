export interface Depot {
  id: string;
  code: string;
  name: string;
}

export interface Membership {
  depot_id: string;
  depot_code: string;
  depot_name: string;
  role: "dispatcher" | "supervisor" | "auditor";
}

export interface UserInfo {
  id: string;
  login: string;
  display_name: string;
  email: string;
  is_fleet_admin: boolean;
}

export interface MeResponse {
  user: UserInfo;
  memberships: Membership[];
  depots: Depot[];
  csrf_token?: string;
}

export interface Vehicle {
  id: string;
  fleet_tag: string;
  depot_id: string;
  active: boolean;
  busy: boolean;
  device_id: string | null;
  device_ref: string | null;
}

export interface GapInfo {
  id: string;
  from_seq: number;
  to_seq: number;
  detected_at: string;
  resolved_at: string | null;
  resolution: string | null;
  reason: string | null;
  late_evidence_after_skip: boolean;
}

export interface Trip {
  id: string;
  reference: string;
  origin_depot_id: string;
  origin_code: string;
  origin_name: string;
  destination_depot_id: string;
  destination_code: string;
  destination_name: string;
  vehicle_id: string;
  vehicle_tag: string;
  device_id: string | null;
  device_ref: string | null;
  state: "planned" | "active" | "finishing" | "completed" | "cancelled";
  planned_departure_at: string;
  started_at: string | null;
  finishing_at: string | null;
  completed_at: string | null;
  final_seq: number | null;
  incomplete: boolean;
  low_mc: number;
  high_mc: number;
  interval_seconds: number;
  policy_version: number;
  contact_status: "online" | "stale" | "offline" | "waiting" | "inactive";
  contact_age_seconds: number | null;
  sample_age_seconds: number | null;
  last_observed_at: string | null;
  last_received_at: string | null;
  last_sample_temp_mc: number | null;
  last_sample_seq: number | null;
  through_seq: number;
  evaluation_pending: boolean;
  open_incident_count: number;
  oldest_open_incident_at: string | null;
  open_gap_count: number;
  version: number;
  completion_reason?: string | null;
  cancel_reason?: string | null;
  gaps?: GapInfo[];
  missing_ranges?: { from_seq: number; to_seq: number }[];
}

export interface ReadingPoint {
  id: string;
  seq: number;
  temp_mc: number;
  observed_at: string;
  received_at: string;
  processed_at: string | null;
  delay_seconds: number;
  delayed: boolean;
  disposition: string;
  trace_id: string;
}

export interface IncidentEventItem {
  id: string;
  version: number;
  transition: string;
  seq_from: number | null;
  seq_to: number | null;
  temp_mc: number | null;
  actor_class: string;
  actor_ref: string | null;
  reason: string | null;
  trace_id: string;
  occurred_at: string;
  recorded_at: string;
}

export interface NotificationItem {
  id: string;
  action: string;
  recipient_email: string;
  status: string;
  attempts: number;
  delayed_history: boolean;
  message_id_header: string;
  sent_at: string | null;
  last_error_code: string | null;
  cancel_reason: string | null;
}

export interface Incident {
  id: string;
  trip_id: string;
  trip_reference: string;
  origin_depot_id: string;
  origin_code: string;
  kind: "temperature" | "contact";
  direction: string | null;
  status: string;
  first_bad_seq: number | null;
  detected_seq: number | null;
  peak_mc: number | null;
  min_mc: number | null;
  latest_seq: number | null;
  latest_temp_mc: number | null;
  started_at: string;
  detected_at: string;
  acknowledged_at: string | null;
  owner_id: string | null;
  owner_login: string | null;
  recovered_at: string | null;
  recovered_seq: number | null;
  escalated_at: string | null;
  closed_at: string | null;
  close_reason: string | null;
  trace_id: string;
  version: number;
  events?: IncidentEventItem[];
  notifications?: NotificationItem[];
}

export interface DeviceItem {
  id: string;
  device_ref: string;
  vehicle_id: string | null;
  vehicle_tag: string | null;
  key_version: number;
  disabled_at: string | null;
  last_contact_at: string | null;
  enrolled_at: string;
}

export interface AdminUserItem {
  id: string;
  login: string;
  display_name: string;
  email: string;
  is_fleet_admin: boolean;
  active: boolean;
  memberships: { depot_id: string; depot_code: string; role: string }[];
}

export interface AuditEventItem {
  id: string;
  occurred_at: string;
  actor_class: string;
  actor_ref: string;
  action: string;
  entity_type: string;
  entity_id: string;
  before_version: number | null;
  after_version: number | null;
  reason_code: string | null;
  detail_note: string | null;
  trace_id: string;
}
