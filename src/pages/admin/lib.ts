/**
 * Shared admin plumbing — API access, wire types, formatters, and the
 * hash <-> view-state codec used by the dashboard shell.
 *
 * Every admin page talks to the backend through api() below, which sends
 * the session cookie exactly like the old single-file dashboard did
 * (credentials: 'include', cache: 'no-store') and normalises errors:
 * a 401 throws AuthError so callers can bounce to /admin/login.
 */

import { apiErrorMessage } from '../../lib/apiError';

export const API_BASE = (import.meta.env.VITE_API_BASE as string | undefined)?.trim() ?? '';

/** For the few raw fetch() calls that bypass api() (chat widget, telemetry). */
export const fetchOpts: RequestInit = { credentials: 'include', cache: 'no-store' };

export class AuthError extends Error {
  constructor() {
    super('Not authenticated');
    this.name = 'AuthError';
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  if (!API_BASE) throw new Error('VITE_API_BASE is not configured for this build.');
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: 'include',
    cache: 'no-store',
    headers: init?.body ? { 'Content-Type': 'application/json' } : undefined,
    ...init,
  });
  if (res.status === 401) throw new AuthError();
  const text = await res.text();
  let data: unknown = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = {};
    }
  }
  if (!res.ok) {
    throw new Error(apiErrorMessage(data, `Request failed (${res.status})`));
  }
  return data as T;
}

/** Route an api() failure: AuthError -> login redirect, anything else -> setError. */
export function reportError(
  e: unknown,
  onAuthError: () => void,
  setError: (msg: string) => void,
): void {
  if (e instanceof AuthError) {
    onAuthError();
    return;
  }
  setError(e instanceof Error ? e.message : 'Request failed.');
}

// ----- Wire types ------------------------------------------------------------

export type Registration = {
  id: number;
  course_code: string;
  full_name: string;
  email: string;
  job_title: string;
  company: string;
  years_experience: string;
  location: string;
  /** Optional WhatsApp/phone from the registration form ('' when not given). */
  phone?: string;
  status: 'pending' | 'paid' | 'cancelled' | string;
  /** 'paypal' | 'stripe' | '' (empty = manual invoice / not paid online) */
  payment_provider: string;
  admin_notes?: string | null;
  created_at: string;
  paid_at?: string | null;
  /** Null until they reply to a "confirm your seat" broadcast. */
  attendance_confirmed_at?: string | null;
  /** Set when a moderator recorded they attended the full live course
   *  (and a Certificate of Attendance was issued). */
  attended_at?: string | null;
  /** Past-cohort rows only (scope=past|all): the cohort they sat, from their
   *  Certificate of Attendance, and its code. */
  attended_cohort_start?: string | null;
  attended_cohort_end?: string | null;
  attendance_certificate_code?: string;
};

export type Course = {
  code: string;
  title: string;
  start_date: string; // yyyy-mm-dd
  total_seats: number;
  status: 'open' | 'closed';
  /** Per-day schedule, Day 1 -> Day N. Length = cohort length. */
  day_dates: string[];
  /** Active seats (paid + pending) — the public counter. */
  seats_taken: number;
  seats_paid: number;
  seats_remaining: number;
  /** Online seat price in cents. 0 = invoice-only flow. */
  price_cents: number;
  currency: string;
  /** Academy product carrying this course's recorded counterpart, or null. */
  recorded_product_code: string | null;
  /** Session start "HH:MM" on Bassam's own clock ("" = not set) — the source of truth. */
  session_time_local: string;
  /** IANA zone of that clock, e.g. "America/New_York". */
  session_timezone: string;
  /** Day 1's start "HH:MM" UTC (later days can differ across a clock change) and length in minutes. */
  session_time_utc: string;
  session_duration_minutes: number;
};

export type CoursePatch = {
  title?: string;
  start_date?: string;
  total_seats?: number;
  status?: 'open' | 'closed';
  day_dates?: string[];
  price_cents?: number;
  currency?: string;
  recorded_product_code?: string | null;
  /** "HH:MM" on Bassam's own clock; "" clears. */
  session_time_local?: string;
  session_timezone?: string;
  session_time_utc?: string;
  session_duration_minutes?: number;
  /** Joining instructions, verbatim. "" turns the session reminders off. */
  meeting_info?: string;
};

/** GET /api/admin/courses/{code}/meeting — joining instructions + reminder state. */
export type MeetingOverview = {
  meeting_info: string;
  session_time_local: string;
  session_timezone: string;
  session_time_utc: string;
  session_duration_minutes: number;
  lead_minutes: number;
  armed: boolean;
  blocked_by: string[];
  recipients: {
    registration_id: number;
    full_name: string;
    email: string;
    status: string;
    location: string;
    /** IANA zone the reminder will use for their local time, "" = UTC only. */
    timezone: string;
  }[];
  sessions: {
    day: number;
    date: string;
    start_utc: string;
    remind_at_utc: string;
    state: 'sent' | 'partial' | 'due' | 'scheduled' | 'missed';
    sent: number;
    pending: number;
  }[];
  log: { ts: string; session_date: string; recipient: string; ok: boolean; subject: string }[];
};

export type RecordedStats = {
  orders_paid: number;
  revenue_cents_total: number;
  revenue_cents_30d: number;
  active_enrollments: number;
  learners_completed: number;
};

export type CourseStats = {
  code: string;
  title: string;
  start_date: string;
  status: 'open' | 'closed';
  live: {
    pending: number;
    paid: number;
    cancelled: number;
    seats_total: number;
    seats_taken: number;
    by_day: { date: string; count: number }[];
    by_company: { company: string; count: number }[];
  };
  /** The current cohort's dates (live = the current cohort's seats). */
  cohort: {
    start: string;
    end: string;
    days: number;
    price_cents: number;
    currency: string;
  };
  /** All time: cohorts delivered, people trained, paid seats, fees recorded. */
  history: {
    cohorts_run: number;
    cohorts: { start: string | null; end: string | null; trained: number }[];
    trained: number;
    paid_seats: number;
    fees_cents: number;
    paid_without_amount: number;
    registrations: number;
    cancelled: number;
  };
  recorded: RecordedStats | null;
};

export type SoftwareItem = {
  slug: string;
  name: string;
  blurb: string;
  asset_path: string;
  latest_version: string;
  status: 'live' | 'hidden';
  created_at: string;
  downloads: number;
  launches: number;
  usage_pings: number;
};

export type SoftwareStats = {
  slug: string;
  name: string;
  downloads: { total: number; last7: number; last30: number };
  launches: { total: number; last7: number; by_version: { version: string; count: number }[] };
  usage: { pings: number; total_minutes: number; top_features: { feature: string; count: number }[] };
};

export type AcademyProduct = {
  code: string;
  title: string;
  subtitle: string;
  status: 'draft' | 'live';
  price_cents: number;
  currency: string;
  stripe_price_id?: string;
  total_hours: number;
  module_count: number;
  lesson_count: number;
  videos_ready: number;
  videos_pending: number;
  active_enrollments: number;
};

export type Enrollment = {
  product_code: string;
  status: string;
  source: string;
  granted_at: string;
  // ACH delayed-notification tracking: 'settled' | 'pending' | 'failed'.
  settlement_status?: string;
  settlement_deadline?: string | null;
};

export type Learner = {
  id: number;
  email: string;
  full_name: string;
  status: string;
  created_at: string;
  last_login_at: string | null;
  is_owner: boolean;
  has_password: boolean;
  lessons_completed: number;
  quiz_attempts: number;
  enrollments: Enrollment[];
};

export type Owners = {
  owner_emails: string[];
  admin_email: string;
  env_var: string;
  note: string;
};

/** What became of an email after it left, in words (from Resend). */
export type EmailDelivery = {
  state: string;
  label: string;
  tone: 'good' | 'neutral' | 'warn' | 'bad';
  explanation: string;
  checked_at: string | null;
};

export type EmailLogRow = {
  id: number;
  ts: string;
  scope_kind: string;
  scope_code: string;
  audience: string;
  template: string;
  subject: string;
  recipient: string;
  ok: boolean;
  provider_id: string | null;
  /** "Session reminder", "Support reply"… */
  kind_label: string;
  /** An alert to the admin himself rather than an email to a customer. */
  to_me: boolean;
  /** What it was about, and where that lives in the admin (hash link). */
  about: { label: string; href: string };
  delivery: EmailDelivery;
  /** A copy of the email itself is available to open. */
  has_copy: boolean;
};

/** One email in full — GET /api/admin/comms/log/{id}. */
export type EmailDetail = EmailLogRow & {
  from_addr: string;
  reply_to: string;
  cc: string;
  bcc: string;
  attachments: string[];
  error: string;
  html: string;
  text: string;
  copy: { available: boolean; source: string; note: string };
  lookup_error: string;
  learner: { id: number; name: string } | null;
};

export type ContentLesson = {
  id: number;
  code: string;
  title: string;
  kind: string;
  body: string;
  position: number;
  duration_s: number;
  video_uid: string;
  source_file: string;
  asset_path: string;
  is_preview: boolean;
};

export type ContentModule = {
  id: number;
  code: string;
  title: string;
  position: number;
  hours: number;
  quiz_app_url: string;
  quiz_item_count: number;
  lessons: ContentLesson[];
};

export type ProductContent = {
  product: { code: string; title: string };
  modules: ContentModule[];
};

export type AuditRow = {
  id: number;
  created_at: string;
  kind: string;
  tool_name: string;
  summary: string;
  error?: string | null;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  model: string;
};


// ----- Support desk ----------------------------------------------------------

export type SupportCategory =
  | 'payment'
  | 'access'
  | 'bug'
  | 'business'
  | 'enrollment'
  | 'course_info'
  | 'software'
  | 'general';

export type SupportStatus =
  | 'new'
  | 'ai_handling'
  | 'awaiting_customer'
  | 'escalated'
  | 'auto_resolved'
  | 'resolved'
  | 'archived'
  | 'spam';

export type SupportTicket = {
  ref: string;
  subject: string;
  submitter_email: string;
  submitter_name: string;
  category: SupportCategory | string;
  category_label: string;
  priority: number;
  status: SupportStatus | string;
  source: string;
  is_spam: boolean;
  ai_attempt_count: number;
  summary: string;
  created_at: string | null;
  last_message_at: string | null;
  last_customer_message_at: string | null;
  first_responded_at: string | null;
  resolved_at: string | null;
  needs_reply: boolean;
  /** Whose move: needs_you (Bassam's), waiting (the customer's), ai_answered, closed… */
  tray: 'needs_you' | 'waiting' | 'ai_answered' | 'closed' | string;
  /** Still new / mid-triage long after it arrived — triage never finished. */
  stuck: boolean;
  /** Waiting on the customer for days — nudge them or close it. */
  follow_up: boolean;
};

export type SupportMessage = {
  id: number;
  sender_kind: 'customer' | 'ai' | 'admin' | 'note';
  sender_name: string;
  body_text: string;
  body_html: string;
  direction: string;
  email_delivered: boolean | null;
  created_at: string | null;
};

export type SupportEvent = {
  id: number;
  event_type: string;
  actor: string;
  payload: Record<string, unknown>;
  created_at: string | null;
};

/** What we know about the person who wrote in, assembled server-side. */
export type SupportCustomer = {
  email?: string;
  known?: boolean;
  learner?: { id: number; full_name: string; created_at: string | null };
  registrations?: {
    id: number;
    course_code: string;
    course_title: string;
    status: string;
    company: string;
    full_name: string;
    payment_provider: string;
    created_at: string | null;
    paid_at: string | null;
  }[];
  enrollments?: {
    product_code: string;
    product_title: string;
    status: string;
    settlement_status: string;
    granted_at: string | null;
  }[];
  orders?: {
    id: number;
    product_code: string;
    status: string;
    provider: string;
    amount_cents: number | null;
    created_at: string | null;
  }[];
  prior_tickets?: {
    ref: string;
    subject: string;
    status: string;
    category: string;
    created_at: string | null;
  }[];
};

export type SupportTicketDetail = {
  ticket: SupportTicket;
  ai_result: {
    summary?: string;
    confidence?: number;
    can_auto_resolve?: boolean;
    escalation_reason?: string;
    source?: string;
  };
  meta: Record<string, unknown>;
  messages: SupportMessage[];
  events: SupportEvent[];
  customer: SupportCustomer;
  /** Personal free-call links made on this conversation, newest first. */
  free_calls?: FreeCallLink[];
  /** The call lengths (minutes) a new free-call link may have. */
  free_call_minutes?: number[];
};

/** A personal link that books one free consulting call (made on a ticket).
 *  draft: made, not emailed yet (inactive) · open: works until expires_at ·
 *  booked: its call stands · used: the call has taken place. */
export type FreeCallLink = {
  code: string;
  url: string;
  minutes: number;
  state: 'draft' | 'open' | 'booked' | 'used' | 'expired' | 'withdrawn' | string;
  created_at: string | null;
  sent_at: string | null;
  expires_at: string | null;
  booking: { id: number; ref: string; status: string; start: string | null } | null;
};

/** A new free-call link, ready to put in a reply. */
export type FreeCallMade = {
  code: string;
  url: string;
  minutes: number;
  text?: string;
  /** The footnote the email will carry, in plain words. */
  footnote_preview: string;
};

/** Are automatic replies working? Read from recent triage outcomes. */
export type SupportAiHealth = {
  state: 'ok' | 'down' | 'off' | 'unknown';
  configured: boolean;
  error: string;
  since: string | null;
  missed: number;
  last_ok_at: string | null;
};

export type SupportStats = {
  by_status: Record<string, number>;
  by_category: Record<string, number>;
  open: number;
  needs_human: number;
  needs_you: number;
  waiting: number;
  follow_up: number;
  ai_answered_recent: number;
  total: number;
  ai: SupportAiHealth;
};

export type SupportDraft = {
  ok: boolean;
  reply_html: string;
  needs_from_admin: string[];
  suggested_status: string;
  /** The free-call link the assistant put in, when it was asked to. */
  free_call?: FreeCallMade | null;
};

/** Support's own settings: the knowledge text. The model shown here is the
 *  website's one AI connection (Admin → AI Settings), read-only. */
export type SupportSettings = {
  kb_text: string;
  llm_available: boolean;
  model_name: string;
  provider: string;
  categories: {
    key: string;
    label: string;
    priority: number;
    auto: boolean;
    description: string;
  }[];
};

/** Human labels for the ticket lifecycle, used by the inbox and the thread. */
export const SUPPORT_STATUS_LABEL: Record<string, string> = {
  new: 'New',
  ai_handling: 'AI reading',
  awaiting_customer: 'Waiting on customer',
  escalated: 'Needs your reply',
  auto_resolved: 'Answered by AI',
  resolved: 'Closed',
  archived: 'Archived',
  spam: 'Spam',
};

export type NotifyAudience = 'all' | 'paid' | 'pending' | 'recorded' | 'everyone' | 'alumni';

export type NotifyResult = {
  ok: boolean;
  recipients: number;
  failures: number;
  failed_addresses?: string[];
};

/** What to tell the owner when a broadcast did not reach everyone. */
export function broadcastFailureText(result: NotifyResult, noun: string): string {
  const reached = `${result.recipients} ${noun}${result.recipients === 1 ? '' : 's'}`;
  const failed = result.failed_addresses ?? [];
  return (
    `Sent to ${reached}, but ${result.failures} could not be delivered` +
    (failed.length ? `: ${failed.join(', ')}.` : '.') +
    ' Those people did not receive this message.'
  );
}

/** One upcoming-course waitlist, from GET /api/admin/interest/summary. */
export type InterestSummary = {
  course_slug: string;
  count: number;
  latest_at: string | null;
};

/** One waitlist signup, from GET /api/admin/interest. */
export type InterestRow = {
  id: number;
  course_slug: string;
  email: string;
  full_name: string;
  created_at: string;
};

// ----- View state <-> URL hash ----------------------------------------------

export type CourseTab =
  | 'registrations'
  | 'buyers'
  | 'access'
  | 'integrity'
  | 'comms'
  | 'stats'
  | 'materials'
  | 'certification'
  | 'past'
  | 'settings';

export const COURSE_TABS: CourseTab[] = [
  'registrations',
  'buyers',
  'access',
  'integrity',
  'comms',
  'stats',
  'materials',
  'certification',
  'past',
  'settings',
];

export type ViewState =
  | { page: 'overview' }
  | { page: 'courses'; course?: string; tab?: CourseTab }
  | { page: 'academy' }
  | { page: 'certification' }
  | { page: 'students'; learner?: number }
  | { page: 'traffic' }
  | { page: 'software'; slug?: string }
  | { page: 'comms' }
  | { page: 'support'; ref?: string }
  | { page: 'consult'; booking?: number; tab?: 'bookings' | 'settings' }
  | { page: 'chat'; conversation?: number; tab?: 'conversations' | 'try' | 'bans' | 'settings' }
  | { page: 'ai' };

export function hashFor(v: ViewState): string {
  switch (v.page) {
    case 'courses':
      return v.course
        ? `#courses/${encodeURIComponent(v.course)}/${v.tab ?? 'registrations'}`
        : '#courses';
    case 'software':
      return v.slug ? `#software/${encodeURIComponent(v.slug)}` : '#software';
    case 'academy':
      return '#academy';
    case 'certification':
      return '#certification';
    case 'students':
      return v.learner ? `#students/${v.learner}` : '#students';
    case 'traffic':
      return '#traffic';
    case 'comms':
      return '#comms';
    case 'support':
      return v.ref ? `#support/${encodeURIComponent(v.ref)}` : '#support';
    case 'consult':
      if (v.booking) return `#consult/booking/${v.booking}`;
      return v.tab === 'settings' ? '#consult/settings' : '#consult';
    case 'chat':
      if (v.conversation) return `#chat/conversation/${v.conversation}`;
      return v.tab === 'try' || v.tab === 'bans' || v.tab === 'settings' ? `#chat/${v.tab}` : '#chat';
    case 'ai':
      return '#ai';
    default:
      return '#overview';
  }
}

export function parseHash(raw: string): ViewState {
  const parts = raw
    .replace(/^#\/?/, '')
    .split('/')
    .filter(Boolean)
    .map((p) => {
      try {
        return decodeURIComponent(p);
      } catch {
        return p;
      }
    });
  const [page, a, b] = parts;
  switch (page) {
    case 'courses':
      if (!a) return { page: 'courses' };
      return {
        page: 'courses',
        course: a,
        tab: COURSE_TABS.includes(b as CourseTab) ? (b as CourseTab) : 'registrations',
      };
    case 'software':
      return a ? { page: 'software', slug: a } : { page: 'software' };
    case 'academy':
      return { page: 'academy' };
    case 'certification':
      return { page: 'certification' };
    case 'students': {
      const id = Number(a);
      return Number.isInteger(id) && id > 0 ? { page: 'students', learner: id } : { page: 'students' };
    }
    case 'traffic':
      return { page: 'traffic' };
    case 'comms':
      return { page: 'comms' };
    case 'support':
      return a ? { page: 'support', ref: a } : { page: 'support' };
    case 'consult': {
      if (a === 'settings') return { page: 'consult', tab: 'settings' };
      const id = Number(b);
      if (a === 'booking' && Number.isInteger(id) && id > 0) return { page: 'consult', booking: id };
      return { page: 'consult' };
    }
    case 'chat': {
      if (a === 'try' || a === 'bans' || a === 'settings') return { page: 'chat', tab: a };
      const id = Number(b);
      if (a === 'conversation' && Number.isInteger(id) && id > 0) return { page: 'chat', conversation: id };
      return { page: 'chat' };
    }
    case 'ai':
      return { page: 'ai' };
    default:
      return { page: 'overview' };
  }
}

// ----- Formatters ------------------------------------------------------------

/** "Jun 3, 2026, 2:14 PM" — timestamps (registrations, email log, telemetry). */
export function formatDate(iso: string): string {
  try {
    return new Date(iso).toLocaleString(undefined, {
      dateStyle: 'medium',
      timeStyle: 'short',
    });
  } catch {
    return iso;
  }
}

/** "08/18/26" — compact mm/dd/yy for dense tables.
 *
 * Locale is pinned to en-US on purpose: the point is a fixed mm/dd/yy, and
 * `undefined` would render dd/mm/yy for a browser set to most of the world.
 * Callers should keep the full timestamp on the element's `title`, so the
 * time of day is a hover away rather than lost.
 */
export function formatShortDate(iso: string): string {
  try {
    return new Date(iso).toLocaleDateString('en-US', {
      month: '2-digit',
      day: '2-digit',
      year: '2-digit',
    });
  } catch {
    return iso;
  }
}

/** "Jun 3, 2026" — date-only fields (start_date, day_dates). */
export function formatDay(iso: string): string {
  try {
    return new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { dateStyle: 'medium' });
  } catch {
    return iso;
  }
}

/** Money from cents. Whole amounts drop the decimals ("$450"), odd cents keep them. */
export function money(cents: number, ccy = 'usd'): string {
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: ccy.toUpperCase(),
    maximumFractionDigits: cents % 100 === 0 ? 0 : 2,
  }).format(cents / 100);
}

export function fmtInt(n: number): string {
  return n.toLocaleString();
}

/** Seconds -> "1h 04m" / "12m 05s" / "45s". */
export function fmtDuration(totalSeconds: number): string {
  const s = Math.max(0, Math.round(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
  if (m > 0) return `${m}m ${String(sec).padStart(2, '0')}s`;
  return `${sec}s`;
}

/**
 * Convert plain-text email body into safe HTML for email rendering.
 *
 * - Escapes HTML entities so user-typed '<' and '&' don't break the markup.
 * - Splits on blank lines into <p> paragraphs.
 * - Single newlines within a paragraph become <br>.
 * - Bare http(s)/mailto links auto-link so the recipient can click.
 */
export function plainTextToEmailHtml(text: string): string {
  const escape = (s: string) =>
    s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

  // Colours are stated on every element, never inherited. Mail clients rewrite
  // or drop <body>, so a paragraph with no colour of its own renders in the
  // client's default — which is how a broadcast arrives unreadable. Keep these
  // values in step with INK / LINK in backend/app/emailer.py.
  const INK = '#334155';
  const LINK = '#0369a1';

  const linkify = (s: string) =>
    s.replace(
      /(https?:\/\/[^\s<]+|mailto:[^\s<]+)/g,
      (url) =>
        `<a href="${url}" style="color:${LINK};text-decoration:underline;word-break:break-word;">${url}</a>`,
    );

  const paragraphs = text.replace(/\r\n/g, '\n').split(/\n{2,}/);
  return paragraphs
    .map((p) => p.trim())
    .filter((p) => p.length > 0)
    .map((p) => {
      const escaped = escape(p).replace(/\n/g, '<br>');
      return `<p style="margin:0 0 16px;font-size:15px;line-height:1.6;color:${INK};">${linkify(escaped)}</p>`;
    })
    .join('\n');
}

/** Build a CSV in the browser and trigger a download (BOM so Excel opens it clean). */
export function downloadCsv(
  filename: string,
  header: string[],
  rows: (string | number | null | undefined)[][],
): void {
  const esc = (v: string | number | null | undefined) => {
    const s = v === null || v === undefined ? '' : String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const csv = [header, ...rows].map((r) => r.map(esc).join(',')).join('\r\n');
  const blob = new Blob([`\ufeff${csv}`], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

/** "US" -> "United States" via the browser's own region names; falls back to the code. */
const regionNames = typeof Intl !== 'undefined' ? new Intl.DisplayNames(['en'], { type: 'region' }) : null;
export function countryName(code: string): string {
  if (!code) return code;
  try {
    return regionNames?.of(code.toUpperCase()) ?? code;
  } catch {
    return code;
  }
}
