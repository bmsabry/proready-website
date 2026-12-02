/* Client for the academy API.
 *
 * Every call is credentialed — the learner session is an httpOnly cookie set
 * by the API on a different origin, so `credentials: 'include'` is required
 * on all of them, not just the authenticated ones (the catalog endpoint uses
 * it to report whether you already own the course).
 */

import { apiErrorMessage } from './apiError';

/* Build marker: gate-messaging release (sequential mastery gate). */
export const API_BASE =
  (import.meta.env.VITE_API_BASE as string | undefined)?.trim() ?? '';

/* A refusal the API explains in structured form — today, a sequential-gate
 * lock naming the module whose evaluation must be passed first. */
export type GateBlock = {
  code: 'gate_locked';
  message: string;
  blocking_module_id: number;
  blocking_module_code: string;
  blocking_module_title: string;
  needs: 'quiz' | 'lessons';
  threshold: number;
  best_score: number | null;
};

export class ApiError extends Error {
  status: number;
  /* Present when the API returned a structured detail rather than a string. */
  info?: GateBlock;
  constructor(status: number, message: string, info?: GateBlock) {
    super(message);
    this.status = status;
    this.info = info;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  if (!API_BASE) {
    throw new ApiError(0, 'The learning platform is not configured yet.');
  }
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      credentials: 'include',
      headers: init?.body ? { 'Content-Type': 'application/json' } : undefined,
      ...init,
    });
  } catch {
    throw new ApiError(0, 'Could not reach the server. Check your connection.');
  }
  const text = await res.text();
  const data = text ? JSON.parse(text) : {};
  if (!res.ok) {
    // `detail` is usually a string; a gate refusal sends an object carrying
    // the blocking module so the UI can link straight to its evaluation.
    // A gate refusal sends a readable `detail` sentence plus a structured
    // `gate` object; older shapes put the object in `detail` itself.
    const detail = data?.detail;
    const gate: GateBlock | undefined =
      data?.gate ??
      (detail && typeof detail === 'object' && !Array.isArray(detail) ? detail : undefined);
    const message =
      (typeof detail === 'string' ? detail : gate?.message) ||
      // A rejected field arrives as a list; say which field and why.
      apiErrorMessage(data, `Request failed (${res.status})`);
    throw new ApiError(res.status, message, gate);
  }
  return data as T;
}

/* ---------- types ---------- */

export type Me = {
  signed_in: boolean;
  email?: string;
  full_name?: string;
  /* Owner accounts see every module regardless of purchase or publish state. */
  is_owner?: boolean;
  /* False until they set the password the interactive modules sign in with. */
  has_password?: boolean;
  enrollments?: { product_code: string; title: string; granted_at: string }[];
  /* Courses where this learner holds day/element grants but no full enrollment. */
  module_grants?: { product_code: string; title: string; partial: true }[];
  /* Click-wrap: the current terms version and whether it has been accepted. */
  terms_version?: string;
  terms_accepted?: boolean;
};

export type LessonSummary = {
  id: number;
  code: string;
  title: string;
  kind: 'video' | 'slides' | 'reading' | 'lab' | 'calculator' | 'quiz';
  position: number;
  duration_s: number;
  is_preview: boolean;
  playable: boolean;
  accessible: boolean;
  position_s: number;
  watched_s: number;
  completed: boolean;
};

export type ModuleState = {
  id: number;
  code: string;
  title: string;
  summary: string;
  position: number;
  hours: number;
  objectives: string[];
  topics: string[];
  quiz_app_url: string;
  unlocked: boolean;
  /* True when this learner holds this module (full enrollment or a day grant).
     unlocked=false + entitled=false means "not included in your access". */
  entitled: boolean;
  /* Set when entitled but locked: the earlier module in the way. */
  blocked_by: GateBlock | null;
  /* Support modules (simulator, resources) sit outside the sequential chain. */
  gate_exempt: boolean;
  lesson_count: number;
  lessons_completed: number;
  duration_s: number;
  watched_s: number;
  percent: number;
  has_formative: boolean;
  has_summative: boolean;
  formative_score: number | null;
  formative_passed: boolean;
  summative_score: number | null;
  summative_passed: boolean;
  mastery_threshold: number;
  lessons: LessonSummary[];
};

/* The three self-service actions on the course dashboard and what each may
 * do for this learner right now (see backend app/learner_requests.py). */
export type CourseSupport = {
  reset_available: boolean;
  completion_request_available: boolean;
  answers_request_available: boolean;
  answers_blocked_reason: string;
  pending: Partial<Record<'completion' | 'answers', { id: number; created_at: string }>>;
};

export type CourseState = {
  product: {
    code: string;
    title: string;
    subtitle: string;
    total_hours: number;
    sequential_gate: boolean;
  };
  modules: ModuleState[];
  percent: number;
  lessons_completed: number;
  lessons_total: number;
  complete: boolean;
  certificate_code: string | null;
  video_ready: boolean;
  support: CourseSupport;
};

export type SlideMeta = {
  number: number;
  title: string;
  section: string;
  appears_at_s: number;
  image_sm: string;
  image_lg: string;
  /* A movie is embedded on this slide — the viewer offers Play. */
  has_video: boolean;
};

export type LessonDetail = {
  id: number;
  code: string;
  title: string;
  kind: LessonSummary['kind'];
  duration_s: number;
  body: string;
  asset_path: string;
  is_preview: boolean;
  module: { id: number | null; code: string; title: string; product_code: string };
  playback: { hls: string; dash: string; thumbnail: string; iframe: string; expires_in: number } | null;
  video_pending: boolean;
  progress: {
    position_s: number;
    watched_s: number;
    completed: boolean;
    // Video lessons: seconds of the recording that must play before the
    // lesson counts as complete (0 when there is nothing to time).
    needed_s?: number;
  };
  chapters: { title: string; start_s: number; end_s: number; slides: number[] }[];
  slides: SlideMeta[];
  prev_lesson_id: number | null;
  next_lesson_id: number | null;
  watermark: string;
};

export type QuizItem = {
  code: string;
  kind: 'mcq' | 'numeric' | 'short' | 'match';
  stem: string;
  options: { key: string; text: string }[];
  cognitive_level: string;
  position: number;
  section: number;
  rubric: string;
};

export type QuizSet = {
  module: { id: number; code: string; title: string };
  item_set: 'formative' | 'summative';
  threshold: number;
  items: QuizItem[];
  best_score: number | null;
  passed: boolean;
};

export type QuizResult = {
  score_pct: number;
  passed: boolean;
  auto_correct: number;
  auto_total: number;
  threshold: number;
  feedback: {
    code: string;
    correct: boolean | null;
    response: unknown;
    explanation: string;
    rubric: string;
    needs_review: boolean;
  }[];
};

/* ---------- endpoints ---------- */

export const academy = {
  me: () => request<Me>('/api/academy/me'),

  requestLink: (email: string, nextPath = '/learn') =>
    request<{ ok: boolean }>('/api/academy/auth/request-link', {
      method: 'POST',
      body: JSON.stringify({ email, next_path: nextPath, website: '' }),
    }),

  verify: (token: string) =>
    request<{ ok: boolean; email: string; next_path: string }>(
      '/api/academy/auth/verify',
      { method: 'POST', body: JSON.stringify({ token }) }
    ),

  logout: () =>
    request<{ ok: boolean }>('/api/academy/auth/logout', { method: 'POST' }),

  setPassword: (password: string) =>
    request<{ ok: boolean }>('/api/academy/auth/set-password', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),

  course: (code: string) => request<CourseState>(`/api/academy/course/${code}`),

  lesson: (id: number) => request<LessonDetail>(`/api/academy/lesson/${id}`),

  heartbeat: (id: number, positionS: number, watchedDeltaS: number) =>
    request<{ ok: boolean; watched_s: number; completed: boolean }>(
      `/api/academy/lesson/${id}/progress`,
      {
        method: 'POST',
        body: JSON.stringify({
          position_s: Math.max(0, Math.round(positionS)),
          // The API clamps this to 60s per beat; clamp here too so an
          // idle tab that wakes up late doesn't send a rejected value.
          watched_delta_s: Math.max(0, Math.min(60, Math.round(watchedDeltaS))),
        }),
      }
    ),

  quiz: (moduleId: number, set: 'formative' | 'summative') =>
    request<QuizSet>(`/api/academy/quiz/${moduleId}/${set}`),

  submitQuiz: (
    moduleId: number,
    set: 'formative' | 'summative',
    responses: Record<string, unknown>
  ) =>
    request<QuizResult>(`/api/academy/quiz/${moduleId}/${set}`, {
      method: 'POST',
      body: JSON.stringify({ responses }),
    }),

  certificate: (code: string) =>
    request<{ code: string; learner_name: string; issued_at: string }>(
      `/api/academy/certificate/${code}`,
      { method: 'POST' }
    ),

  /* ---- private offers: one buyer, one course, one price ---- */
  offer: (token: string) => request<CourseOfferView>(`/api/academy/offer/${encodeURIComponent(token)}`),

  offerCheckout: (token: string) =>
    request<{ url: string; session_id: string }>(
      `/api/academy/offer/${encodeURIComponent(token)}/checkout`,
      { method: 'POST' }
    ),

  checkoutStatus: (sessionId: string) =>
    request<{ status: string; product_code: string; email: string }>(
      `/api/academy/checkout/${sessionId}`
    ),

  acceptTerms: (version: string) =>
    request<{ ok: boolean }>('/api/academy/accept-terms', {
      method: 'POST',
      body: JSON.stringify({ version }),
    }),

  myCourses: () => request<{ courses: MyCourse[] }>('/api/academy/my-courses'),

  /* ---- course support: start over / ask the instructor ---- */
  resetCourse: (code: string, confirm: string) =>
    request<{ ok: boolean; lessons_cleared: number; attempts_cleared: number }>(
      `/api/academy/course/${code}/reset`,
      { method: 'POST', body: JSON.stringify({ confirm }) }
    ),

  requestSupport: (code: string, kind: 'completion' | 'answers', note: string) =>
    request<{ ok: boolean; id: number; kind: string; status: string; support: CourseSupport }>(
      `/api/academy/course/${code}/requests`,
      { method: 'POST', body: JSON.stringify({ kind, note }) }
    ),

  /* ---- certification (both tiers) ---- */
  certification: (code: string) =>
    request<CertificationStatus>(`/api/academy/certification/${code}`),

  claimCertificate: (code: string) =>
    request<IssuedCertificate>(`/api/academy/certificate/${code}`, { method: 'POST' }),

  setName: (fullName: string) =>
    request<{ ok: boolean; full_name: string; issued: string[] }>(
      '/api/academy/profile/name',
      { method: 'POST', body: JSON.stringify({ full_name: fullName }) }
    ),

  advancedCheckout: (code: string) =>
    request<{ url: string; session_id: string }>(`/api/academy/advanced/${code}/checkout`, {
      method: 'POST',
    }),

  advancedExam: (code: string) => request<AdvancedExamSet>(`/api/academy/advanced/${code}/exam`),

  /** Autosave of the open paper. `keepalive` lets the last save finish
   *  while the page is being closed. */
  saveAdvancedExamDraft: (code: string, responses: Record<string, unknown>, keepalive = false) =>
    request<{ saved_at: string; answered: number }>(`/api/academy/advanced/${code}/exam/draft`, {
      method: 'POST',
      body: JSON.stringify({ responses }),
      keepalive,
    }),

  submitAdvancedExam: (code: string, responses: Record<string, unknown>) =>
    request<AdvancedExamResult>(`/api/academy/advanced/${code}/exam`, {
      method: 'POST',
      body: JSON.stringify({ responses }),
    }),

  proposeSlots: (code: string, slots: string[], timezone: string, note: string) =>
    request<CertificationStatus['advanced']>(`/api/academy/advanced/${code}/slots`, {
      method: 'POST',
      body: JSON.stringify({ slots, timezone, note }),
    }),

  /* Ask the instructor to waive the examination fee. Opens nothing by
   * itself: he decides, and the candidate can still pay meanwhile. */
  requestFeeWaiver: (code: string, reason: string, note: string) =>
    request<CertificationStatus['advanced']>(`/api/academy/advanced/${code}/waiver`, {
      method: 'POST',
      body: JSON.stringify({ reason, note }),
    }),

  /* Open interview slots, straight from the instructor's calendar. mode
   * 'propose' means the calendar is not in use right now: propose windows. */
  bookingSlots: (code: string) =>
    request<BookingSlots>(`/api/academy/advanced/${code}/booking`),

  /* Book one of those slots. 409: it has just gone, pick another. 503: the
   * calendar cannot be reached, propose windows instead. */
  /* Ask the instructor for a different interview time. The booking stands
   * until he moves it or releases it; either way the candidate is emailed. */
  requestPostponement: (code: string, reason: string) =>
    request<CertificationStatus['advanced']>(`/api/academy/advanced/${code}/postpone`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),

  bookSlot: (code: string, start: string, timezone: string) =>
    request<CertificationStatus['advanced']>(`/api/academy/advanced/${code}/book`, {
      method: 'POST',
      body: JSON.stringify({ start, timezone }),
    }),

  /* Pay a fee the instructor deferred ("pay before the interview"). */
  payExamFee: (code: string) =>
    request<{ url: string; session_id: string }>(`/api/academy/advanced/${code}/pay`, {
      method: 'POST',
    }),

  /* Public — no session needed. */
  verifyCertificate: (certCode: string) =>
    request<VerifyResult>(`/api/academy/verify/${encodeURIComponent(certCode)}`),
};

/* ---------- certification types ---------- */

export type IssuedCertificate = {
  code: string;
  tier: 'completion' | 'verified' | 'attendance';
  title: string;
  status: 'issued' | 'revoked';
  learner_name: string;
  course_title: string;
  issued_at: string;
  exam_date: string | null;
  signature_fingerprint: string;
  pdf_sha256: string;
  verify_url: string;
  /* API-relative; prefix with API_BASE. */
  pdf_url: string;
  preview_url: string;
  linkedin: { add_to_profile: string; share: string };
  site_url: string;
};

export type CompletionModuleStatus = {
  id: number;
  code: string;
  title: string;
  lessons_total: number;
  lessons_done: number;
  formative: { passed: boolean; best_score: number | null } | null;
  summative: { passed: boolean; best_score: number | null } | null;
};

/* One certificate competency's score on the written examination. The paper is
 * drawn so that every attempt carries the same number of questions from each
 * competency, which is what makes these percentages comparable. */
export type CompetencyScore = {
  id: string;
  label: string;
  correct: number;
  total: number;
  pct: number;
};

export type AdvancedState = {
  id: number;
  status:
    | 'waiver_requested'
    | 'purchased'
    | 'exam_passed'
    | 'slots_proposed'
    | 'scheduled'
    | 'retake_pending'
    | 'passed'
    | 'failed'
    | 'exam_failed'
    | 'cancelled';
  /* '' (settled at registration) | 'paid' | 'waived' | 'due' — 'due' means
   * the instructor let them start unpaid: the interview waits for the fee. */
  fee_status: '' | 'paid' | 'waived' | 'due';
  fee_due_cents: number;
  /* How the scheduling step books: 'calendar' (pick an open slot on the
   * instructor's calendar) or 'propose' (propose windows for him to confirm);
   * '' when not at that step. */
  booking: '' | 'calendar' | 'propose';
  /* The booking is on his Google Calendar and Google sent the invitation. */
  calendar_invite: boolean;
  waiver_reason: string;
  waiver_requested_at: string | null;
  exam_attempts: number;
  exam_best_pct: number;
  exam_open: boolean;
  /** A paper opened and not handed in yet; null when none is open. */
  paper?: OpenPaper | null;
  can_propose: boolean;
  propose_blocked_reason: string;
  proposed_slots: string[];
  learner_timezone: string;
  scheduled_at: string | null;
  scheduled_lines: string[];
  meeting_url: string;
  /* Their request for a different time while the booking stands (2026-12). */
  postpone_requested_at?: string | null;
  postpone_reason?: string;
  interview_no: number;
  retake_after: string | null;
  created_at: string;
  // Weakest competency first; empty until the journey reaches an outcome.
  exam_breakdown: CompetencyScore[];
};

export type CertificationStatus = {
  full_name: string;
  name_locked: boolean;
  completion: {
    complete: boolean;
    lessons_total: number;
    lessons_done: number;
    sets_total: number;
    sets_passed: number;
    modules: CompletionModuleStatus[];
    certificate: IssuedCertificate | null;
    awaiting_name: boolean;
  };
  advanced: {
    offered: boolean;
    price_cents: number;
    currency: string;
    interview_minutes: number;
    exam_threshold: number;
    exam_max_attempts: number;
    exam_item_count: number;
    exam_bank_size: number;
    can_purchase: boolean;
    purchase_blocked_reason: string;
    competencies: string[];
    /* How the interview is booked: 'calendar' (open slots on the instructor's
     * calendar) or 'propose' (windows he confirms). */
    booking_mode: 'calendar' | 'propose';
    /* The "Request a fee waiver" link under the register button. */
    waiver: {
      can_request: boolean;
      reasons: { key: string; label: string }[];
      /* The last request was answered "please register and pay". */
      declined: boolean;
      message: string;
    };
    state: AdvancedState | null;
    certificate: IssuedCertificate | null;
  };
  // Issued by a moderator for live-cohort attendees; no learner-facing action.
  attendance?: {
    certificate: IssuedCertificate | null;
  };
};

export type BookingSlots = {
  mode: 'calendar' | 'propose';
  minutes: number;
  examiner_timezone?: string;
  /* UTC start times, ISO 8601. */
  slots: string[];
  notice?: string;
};

export type CourseOfferView = {
  state: 'open' | 'expired' | 'paid' | 'revoked';
  message?: string;
  product: { code: string; title: string; subtitle: string };
  email: string;
  full_name: string;
  price_cents: number;
  list_price_cents: number;
  currency: string;
  percent_off: number;
  note: string;
  expires_at: string;
};

export type AdvancedExamSet = {
  product: { code: string; title: string };
  item_set: 'advanced';
  threshold: number;
  attempts_used: number;
  attempts_max: number;
  items: QuizItem[];
  /** Answers saved on the server for this paper (autosave), by item code. */
  draft?: Record<string, unknown>;
  draft_saved_at?: string | null;
  opened_at?: string | null;
};

/** The written examination the candidate has open and not handed in. */
export type OpenPaper = {
  opened_at: string | null;
  questions: number;
  answered: number;
  saved_at: string | null;
};

export type AdvancedExamResult = {
  score_pct: number;
  passed: boolean;
  auto_correct: number;
  auto_total: number;
  threshold: number;
  attempts_used: number;
  attempts_max: number;
  status: AdvancedState['status'];
  feedback: { code: string; correct: boolean | null; needs_review: boolean }[];
};

export type VerifyResult = {
  valid: boolean;
  code: string;
  status?: 'issued' | 'revoked';
  revoke_reason?: string;
  tier?: 'completion' | 'verified' | 'attendance';
  title?: string;
  learner_name?: string;
  course?: string;
  product_code?: string;
  issued_at?: string;
  exam_date?: string | null;
  exam_minutes?: number;
  competencies?: string[];
  signature_valid?: boolean;
  signature_fingerprint?: string;
  signing_key_id?: string;
  public_key_b64?: string;
  pdf_sha256?: string;
  has_pdf?: boolean;
  has_preview?: boolean;
  instructor?: string;
  issuer?: string;
};

export function certificateFileUrl(certCode: string, kind: 'pdf' | 'png'): string {
  return `${API_BASE}/api/academy/verify/${encodeURIComponent(certCode)}/certificate.${kind}`;
}

export type MyCourse = {
  code: string;
  title: string;
  subtitle: string;
  total_hours: number;
  status: 'draft' | 'live';
  module_count: number;
  /* 'owner' — sees everything; 'full' — enrolled in the whole course;
     'partial' — holds one or more per-day/element grants. */
  access: 'owner' | 'full' | 'partial';
  /* How far along, and what has been earned, so the hub can say so per course. */
  progress: {
    lessons_done: number;
    lessons_total: number;
    sets_passed: number;
    sets_total: number;
    complete: boolean;
  };
  certificates: { tier: 'completion' | 'verified' | 'attendance'; code: string; issued_at: string | null }[];
};

/* Absolute URL for a protected slide image. The <img> must be rendered with
 * crossOrigin="use-credentials" so the session cookie rides along. */
export function slideImageUrl(moduleId: number, number: number, size: 'lg' | 'sm') {
  return `${API_BASE}/api/academy/slide-image/${moduleId}/${number}/${size}`;
}

/* Absolute URL for a protected lesson asset (simulator, lab). Opened as a
 * top-level navigation, so the SameSite=None cookie is sent automatically. */
export function lessonAssetUrl(lessonId: number) {
  return `${API_BASE}/api/academy/asset/${lessonId}`;
}

/* Absolute URL for a movie embedded on a slide. The <video> element must be
 * rendered with crossOrigin="use-credentials" so the session cookie rides
 * along with its (range) requests. */
export function slideVideoUrl(moduleId: number, number: number) {
  return `${API_BASE}/api/academy/slide-video/${moduleId}/${number}`;
}

export function formatDuration(seconds: number): string {
  if (!seconds) return '';
  const h = Math.floor(seconds / 3600);
  const m = Math.round((seconds % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m} min`;
}
