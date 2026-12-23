import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Award,
  BadgeCheck,
  CalendarClock,
  ExternalLink,
  FileSignature,
  MailQuestion,
  RefreshCw,
  Settings2,
  Users,
} from 'lucide-react';
import { api, API_BASE, reportError, type Course } from './lib';
import { ConfirmButton, EmptyState, Kpi, Notice } from './ui';
import { OralBankCard, OralExamScreen, OralRecordLine, type OralSummary } from './OralExam';

/* Certification tab — the one place the instructor-examined tier is decided.
 *
 * Everything here is an explicit admin action: confirming an interview
 * time, recording the outcome (the ONLY path to a verified certificate),
 * giving a written exam back, comping a candidate, revoking or re-issuing a
 * certificate. Nothing on this tab happens automatically. */

export type FeeEvent = {
  at: string;
  event: string;
  by: string;
  note: string;
  amount_cents?: number;
};

export type Candidate = {
  id: number;
  email: string;
  full_name: string;
  product_code: string;
  status: string;
  source: string;
  amount_cents: number;
  currency: string;
  exam_attempts: number;
  exam_best_pct: number;
  exam_breakdown: { id: string; label: string; correct: number; total: number; pct: number }[];
  proposed_slots: { iso: string; lines: string[] }[];
  learner_timezone: string;
  learner_note: string;
  scheduled_at: string | null;
  scheduled_lines: string[];
  meeting_url: string;
  // The candidate asked for a different time (2026-12); cleared when you
  // move the booking or release it.
  postpone_requested_at?: string | null;
  postpone_reason?: string;
  interview_no: number;
  retake_after: string | null;
  outcome_note: string;
  certificate_code: string;
  // Fee waivers (2026-10). fee_status: '' (settled at registration) |
  // 'paid' | 'waived' | 'due'; amount_cents is the amount owed while due.
  fee_status: '' | 'paid' | 'waived' | 'due';
  fee_due: boolean;
  waiver_reason: string;
  waiver_reason_label: string;
  waiver_note: string;
  waiver_requested_at: string | null;
  waiver_decision: string;
  waiver_decided_at: string | null;
  waiver_decided_by: string;
  waiver_admin_note: string;
  fee_log: FeeEvent[];
  // On his Google Calendar (2026-10): the event, and who booked it —
  // 'candidate' (picked an open time) or 'admin' (confirmed here).
  calendar_event_id: string;
  booked_via: string;
  // The paper open right now (answers autosaved, not handed in) and the
  // record of every paper drawn, hand-in and refused hand-in, newest first.
  exam_paper?: {
    opened_at: string | null;
    opened_estimated?: boolean;
    questions: number;
    answered: number;
    saved_at: string | null;
    stale_alerted_at: string | null;
  } | null;
  exam_log?: ExamLogEntry[];
  // Set when you awarded the written examination (no graded paper).
  exam_pass_awarded?: { at: string; by: string; reason: string } | null;
  // The interview records kept on the examiner's screen, oldest first.
  oral?: OralSummary[];
  created_at: string;
};

export type ExamLogEntry = {
  at: string;
  event: string;
  by?: string;
  reason?: string;
  score_pct?: number;
  passed?: boolean;
  answered?: number;
  answers_sent?: number;
  questions?: number;
  attempt_no?: number;
  minutes_open?: number;
  error?: string;
  paper_closed?: boolean;
  answers_set_aside?: number;
};

const EXAM_EVENT: Record<string, string> = {
  paper_drawn: 'Paper opened',
  paper_redrawn: 'Paper re-drawn (question bank changed)',
  handed_in: 'Handed in and graded',
  hand_in_refused: 'Hand-in refused',
  hand_in_failed: 'Hand-in failed on the server',
  stale_alert: 'Open a day without a hand-in: you were alerted',
  pass_awarded: 'Pass awarded by you (no graded paper)',
};

function examLogLine(e: ExamLogEntry): string {
  const bits: string[] = [];
  if (e.event === 'handed_in') {
    bits.push(`${e.score_pct}%${e.passed ? ' (passed)' : ''}`);
    if (e.answered !== undefined && e.questions) bits.push(`${e.answered}/${e.questions} answered`);
    if (e.by && e.by !== 'candidate') bits.push('handed in by you from saved answers');
    if (e.minutes_open !== undefined) bits.push(`open ${e.minutes_open} min`);
  }
  if (e.event === 'paper_drawn' && e.questions) bits.push(`${e.questions} questions, attempt ${e.attempt_no}`);
  if (e.reason) bits.push(e.reason);
  if (e.paper_closed) bits.push('open paper closed');
  if (e.answers_set_aside) bits.push(`${e.answers_set_aside} saved answers set aside`);
  if (e.answers_sent !== undefined) bits.push(`${e.answers_sent} answers sent`);
  if (e.error) bits.push(e.error);
  return bits.join(' · ');
}

type CertRow = {
  code: string;
  tier: 'completion' | 'verified' | 'attendance';
  status: 'issued' | 'revoked';
  revoke_reason: string;
  email: string;
  learner_name: string;
  issued_at: string;
  exam_date: string | null;
  signature_valid: boolean;
  email_sent_at: string | null;
  verify_url: string;
  pdf_url: string;
};

type Overview = {
  product: {
    code: string;
    title: string;
    advanced_cert_enabled: boolean;
    advanced_cert_price_cents: number;
    currency: string;
    certificate_descriptor: string;
    certificate_descriptor_effective: string;
    certificate_competencies: string[];
    certificate_competencies_effective: string[];
  };
  exam_item_count: number;
  signature_uploaded: boolean;
  signing_key_id: string;
  signing_key_from_env: boolean;
  interview_minutes: number;
  candidates: Candidate[];
  certificates: CertRow[];
  counts: {
    completion: number;
    verified: number;
    awaiting_action: number;
    waiver_requests: number;
    fees_due: number;
  };
};

const STATUS_LABEL: Record<string, string> = {
  waiver_requested: 'Fee-waiver request — decide',
  waiver_declined: 'Waiver declined — asked to pay',
  waiver_withdrawn: 'Waiver request closed',
  purchased: 'Written exam open',
  exam_passed: 'Awaiting learner windows',
  slots_proposed: 'Windows proposed — confirm one',
  scheduled: 'Interview booked',
  retake_pending: 'Re-examination pending',
  passed: 'Passed — certificate issued',
  failed: 'Did not pass',
  exam_failed: 'Written exam attempts used',
  cancelled: 'Cancelled',
};

const badgeCls = (status: string) =>
  status === 'passed'
    ? 'border-emerald-700 text-emerald-200 bg-emerald-950/40'
    : status === 'slots_proposed' || status === 'scheduled' || status === 'waiver_requested'
      ? 'border-amber-700 text-amber-200 bg-amber-950/40'
      : status === 'failed' || status === 'cancelled' || status === 'exam_failed'
        ? 'border-red-900 text-red-300 bg-red-950/30'
        : 'border-slate-600 text-slate-200 bg-slate-800/60';

const fmt = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : '—';

export const money = (cents: number, currency = 'usd') =>
  new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency: (currency || 'usd').toUpperCase(),
    maximumFractionDigits: cents % 100 === 0 ? 0 : 2,
  }).format(cents / 100);

const FEE_EVENT_LABEL: Record<string, string> = {
  requested: 'Fee waiver requested',
  waived: 'Fee waived',
  deferred: 'Pay before the interview',
  declined: 'Asked to pay now',
  paid: 'Paid',
  comped: 'Comped (no charge)',
  fee_waived: 'Due fee waived',
  withdrawn: 'Request closed',
  extra_payment: 'Payment not owed (refund it in Stripe)',
};

/** One line on the card for where the money stands. */
function feeSummary(c: Candidate): string {
  if (c.status === 'waiver_requested') return 'asks for a fee waiver';
  if (c.status === 'waiver_declined') return 'waiver declined, asked to pay';
  if (c.status === 'waiver_withdrawn')
    return c.waiver_decision === 'comped' ? 'waiver request closed (comped)' : 'waiver request closed (paid)';
  if (c.fee_status === 'due') return `fee due ${money(c.amount_cents, c.currency)}`;
  if (c.fee_status === 'waived') return c.source === 'manual' ? 'comped' : 'fee waived';
  if (c.source === 'manual') return 'comped';
  return `${c.source} · ${money(c.amount_cents, c.currency)}`;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(',')[1] || '');
    r.onerror = () => reject(new Error('Could not read the file.'));
    r.readAsDataURL(file);
  });
}

export default function CertificationTab({
  course,
  onAuthError,
  gotoSettings,
}: {
  course: Course;
  onAuthError: () => void;
  gotoSettings: () => void;
}) {
  const productCode = course.recorded_product_code;
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const note = (m: string) => {
    setFlash(m);
    window.setTimeout(() => setFlash(null), 5000);
  };

  const load = useCallback(async () => {
    if (!productCode) return;
    try {
      setData(await api<Overview>(`/api/admin/academy/certification/${encodeURIComponent(productCode)}`));
    } catch (e) {
      reportError(e, onAuthError, setError);
    }
  }, [productCode, onAuthError]);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(key: string, fn: () => Promise<unknown>, done: string) {
    setBusy(key);
    setError(null);
    try {
      await fn();
      note(done);
      await load();
    } catch (e) {
      reportError(e, onAuthError, setError);
    } finally {
      setBusy(null);
    }
  }

  if (!productCode) {
    return (
      <EmptyState
        icon={<Award className="w-5 h-5" />}
        title="No course product linked"
        hint="Link this cohort to its course product in Settings and this tab becomes the certification desk: examined-tier candidates, interview scheduling, outcomes and issued certificates."
        action={
          <button onClick={gotoSettings} className="btn-secondary text-sm py-2 px-4">
            Open Settings to link one
          </button>
        }
      />
    );
  }
  if (!data) {
    return error ? (
      <Notice kind="error">{error}</Notice>
    ) : (
      <p className="text-sm text-slate-400">Loading…</p>
    );
  }

  return (
    <div className="space-y-8">
      {error && <Notice kind="error">{error}</Notice>}
      {flash && <Notice kind="success">{flash}</Notice>}

      <div className="grid sm:grid-cols-3 gap-4">
        <Kpi label="Completion certificates" value={String(data.counts.completion)} accent="cyan" />
        <Kpi label="Verified competency certificates" value={String(data.counts.verified)} accent="emerald" />
        <Kpi
          label="Waiting on you"
          value={String(data.counts.awaiting_action)}
          accent={data.counts.awaiting_action ? 'amber' : 'slate'}
        />
      </div>

      <SettingsCard data={data} busy={busy} run={run} />

      <OralBankCard productCode={productCode} onAuthError={onAuthError} />

      <section>
        <h3 className="text-base font-semibold text-white flex items-center gap-2 mb-3">
          <Users className="w-4 h-4 text-cyan-400" /> Examined-tier candidates
          <button type="button" onClick={() => void load()} className="ml-auto btn-ghost text-xs" title="Refresh">
            <RefreshCw className="w-3.5 h-3.5" /> Refresh
          </button>
        </h3>
        <CompForm productCode={productCode} busy={busy} run={run} />
        {data.candidates.length === 0 ? (
          <p className="text-sm text-slate-400 mt-3">No candidates yet.</p>
        ) : (
          <div className="space-y-4 mt-4">
            {data.candidates.map((c) => (
              <CandidateCard
                key={c.id}
                c={c}
                minutes={data.interview_minutes}
                priceCents={data.product.advanced_cert_price_cents}
                currency={data.product.currency}
                busy={busy}
                run={run}
              />
            ))}
          </div>
        )}
      </section>

      <section>
        <h3 className="text-base font-semibold text-white flex items-center gap-2 mb-3">
          <BadgeCheck className="w-4 h-4 text-cyan-400" /> Issued certificates
        </h3>
        {data.certificates.length === 0 ? (
          <p className="text-sm text-slate-400">Nothing issued yet.</p>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-slate-800">
            <table className="min-w-full text-sm">
              <thead className="bg-slate-900/70 text-xs uppercase tracking-wider text-slate-400">
                <tr>
                  <th className="text-left px-3 py-2">Credential</th>
                  <th className="text-left px-3 py-2">Holder</th>
                  <th className="text-left px-3 py-2">Issued</th>
                  <th className="text-left px-3 py-2">Status</th>
                  <th className="text-left px-3 py-2">Actions</th>
                </tr>
              </thead>
              <tbody>
                {data.certificates.map((r) => (
                  <CertificateRow key={r.code} r={r} busy={busy} run={run} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

// ----- Settings ---------------------------------------------------------------

function SettingsCard({
  data,
  busy,
  run,
}: {
  data: Overview;
  busy: string | null;
  run: (key: string, fn: () => Promise<unknown>, done: string) => Promise<void>;
}) {
  const p = data.product;
  const [enabled, setEnabled] = useState(p.advanced_cert_enabled);
  const [price, setPrice] = useState(String(p.advanced_cert_price_cents / 100));
  const [descriptor, setDescriptor] = useState(p.certificate_descriptor);
  const [competencies, setCompetencies] = useState(p.certificate_competencies.join('\n'));
  const [sigFile, setSigFile] = useState<File | null>(null);

  useEffect(() => {
    setEnabled(p.advanced_cert_enabled);
    setPrice(String(p.advanced_cert_price_cents / 100));
    setDescriptor(p.certificate_descriptor);
    setCompetencies(p.certificate_competencies.join('\n'));
  }, [p]);

  return (
    <section className="card p-5">
      <h3 className="text-base font-semibold text-white flex items-center gap-2 mb-4">
        <Settings2 className="w-4 h-4 text-cyan-400" /> Certification settings
      </h3>
      <div className="grid md:grid-cols-2 gap-6">
        <div className="space-y-4">
          <label className="flex items-center gap-3 text-sm text-slate-200">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} className="accent-cyan-400" />
            Offer the instructor-examined certificate on this course
          </label>
          <label className="block">
            <span className="text-[11px] uppercase tracking-wider text-slate-300">Examined-tier price (USD)</span>
            <input
              type="number"
              min={0}
              step={1}
              value={price}
              onChange={(e) => setPrice(e.target.value)}
              className="mt-1 w-40 rounded-lg bg-slate-950/70 border border-slate-700 px-3 py-2 text-white"
            />
          </label>
          <div className="text-xs text-slate-400 space-y-1">
            <div>
              Written exam bank: <span className="text-slate-200">{data.exam_item_count} items</span>
              {data.exam_item_count === 0 && <span className="text-amber-300"> — the tier cannot be offered without one</span>}
            </div>
            <div>
              Instructor signature:{' '}
              {data.signature_uploaded ? (
                <span className="text-emerald-300">uploaded</span>
              ) : (
                <span className="text-amber-300">missing — verified certificates will refuse to issue</span>
              )}
            </div>
            <div>
              Signing key: <span className="font-mono text-slate-200">{data.signing_key_id}</span>{' '}
              {data.signing_key_from_env ? (
                <span className="text-emerald-300">(CERT_SIGNING_KEY set)</span>
              ) : (
                <span className="text-amber-300">(derived — set CERT_SIGNING_KEY on Render)</span>
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="file"
              accept="image/png"
              onChange={(e) => setSigFile(e.target.files?.[0] ?? null)}
              className="text-xs text-slate-300"
            />
            <button
              type="button"
              disabled={!sigFile || busy === 'sig'}
              className="btn-secondary text-xs py-1.5 px-3"
              onClick={() =>
                sigFile &&
                run(
                  'sig',
                  async () =>
                    api('/api/admin/academy/certification/signature', {
                      method: 'POST',
                      body: JSON.stringify({ png_b64: await fileToBase64(sigFile) }),
                    }),
                  'Signature uploaded.'
                )
              }
            >
              <FileSignature className="w-3.5 h-3.5" /> Upload signature PNG
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {(['completion', 'verified'] as const).map((tier) => (
              <a
                key={tier}
                href={`${API_BASE}/api/admin/academy/certification/${encodeURIComponent(p.code)}/sample.pdf?tier=${tier}`}
                target="_blank"
                rel="noopener"
                className="btn-ghost text-xs"
              >
                <ExternalLink className="w-3.5 h-3.5" /> Preview {tier === 'completion' ? 'Completion' : 'Verified Competency'} specimen
              </a>
            ))}
          </div>
        </div>
        <div className="space-y-4">
          <label className="block">
            <span className="text-[11px] uppercase tracking-wider text-slate-300">Programme descriptor (printed on both certificates)</span>
            <textarea
              rows={4}
              value={descriptor}
              onChange={(e) => setDescriptor(e.target.value)}
              placeholder={p.certificate_descriptor_effective}
              className="mt-1 w-full rounded-lg bg-slate-950/70 border border-slate-700 px-3 py-2 text-white text-sm"
            />
          </label>
          <label className="block">
            <span className="text-[11px] uppercase tracking-wider text-slate-300">Principles examined — one per line, up to 10, 150 characters each (verified certificate)</span>
            <textarea
              rows={7}
              value={competencies}
              onChange={(e) => setCompetencies(e.target.value)}
              placeholder={p.certificate_competencies_effective.join('\n')}
              className="mt-1 w-full rounded-lg bg-slate-950/70 border border-slate-700 px-3 py-2 text-white text-sm"
            />
          </label>
        </div>
      </div>
      <div className="mt-4">
        <button
          type="button"
          disabled={busy === 'settings'}
          className="btn-primary text-sm py-2 px-4"
          onClick={() =>
            run(
              'settings',
              () =>
                api(`/api/admin/academy/products/${encodeURIComponent(p.code)}`, {
                  method: 'PATCH',
                  body: JSON.stringify({
                    advanced_cert_enabled: enabled,
                    advanced_cert_price_cents: Math.round(Number(price || 0) * 100),
                    certificate_descriptor: descriptor,
                    certificate_competencies: competencies.split('\n').map((s) => s.trim()).filter(Boolean),
                  }),
                }),
              'Certification settings saved.'
            )
          }
        >
          Save settings
        </button>
      </div>
    </section>
  );
}

// ----- Comp form ----------------------------------------------------------------

function CompForm({
  productCode,
  busy,
  run,
}: {
  productCode: string;
  busy: string | null;
  run: (key: string, fn: () => Promise<unknown>, done: string) => Promise<void>;
}) {
  const [email, setEmail] = useState('');
  return (
    <form
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        if (!email) return;
        void run(
          'comp',
          () =>
            api('/api/admin/academy/certification/comp', {
              method: 'POST',
              body: JSON.stringify({ email, product_code: productCode, send_email: true }),
            }),
          `Examination opened for ${email} (no charge).`
        ).then(() => setEmail(''));
      }}
    >
      <label className="block">
        <span className="text-[11px] uppercase tracking-wider text-slate-300">Open the examined tier without payment</span>
        <input
          type="email"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          placeholder="learner@example.com"
          className="mt-1 w-72 rounded-lg bg-slate-950/70 border border-slate-700 px-3 py-2 text-white text-sm"
        />
      </label>
      <button type="submit" disabled={busy === 'comp' || !email} className="btn-secondary text-sm py-2 px-4">
        Comp candidate
      </button>
    </form>
  );
}

// ----- Candidate card ------------------------------------------------------------

/** What is wrong with a date-and-time box, or '' when it holds a usable time.
 *  The browser reports a half-filled box (AM/PM left blank, say) as empty, so
 *  a button that simply waits for a value looks broken: say what is missing. */
function timeProblem(box: HTMLInputElement | null, value: string): string {
  if (box?.validity.badInput)
    return 'The time is not complete. Fill in every part of the box: month, day, year, hour, minutes and AM or PM.';
  if (!value) return 'Choose the new date and time first, including AM or PM.';
  if (new Date(value).getTime() <= Date.now()) return 'That time has already passed. Choose a later one.';
  return '';
}

export function CandidateCard({
  c,
  minutes,
  priceCents,
  currency,
  busy,
  run,
  context,
}: {
  c: Candidate;
  minutes: number;
  /** The course's current examined-tier price, for the waiver choices. */
  priceCents: number;
  currency: string;
  busy: string | null;
  run: (key: string, fn: () => Promise<unknown>, done: string) => Promise<void>;
  /** Shown above the name — the Certification page says which course. */
  context?: React.ReactNode;
}) {
  const [pick, setPick] = useState<string>(c.proposed_slots[0]?.iso ?? '');
  const [custom, setCustom] = useState('');
  const [meeting, setMeeting] = useState(c.meeting_url);
  const [outcomeNote, setOutcomeNote] = useState('');
  const [retakeAfter, setRetakeAfter] = useState('');
  const [cancelNote, setCancelNote] = useState('');
  const [message, setMessage] = useState('');
  const [moveTo, setMoveTo] = useState('');
  const [moveProblem, setMoveProblem] = useState('');
  const moveBox = useRef<HTMLInputElement>(null);
  const [customProblem, setCustomProblem] = useState('');
  const customBox = useRef<HTMLInputElement>(null);
  const [releaseNote, setReleaseNote] = useState('');
  const [awardReason, setAwardReason] = useState('');
  const [interview, setInterview] = useState(false);
  const key = `cand-${c.id}`;
  // A deferred fee keeps the interview locked until it is paid or waived.
  const canSchedule =
    ['slots_proposed', 'exam_passed', 'retake_pending', 'scheduled'].includes(c.status) && !c.fee_due;
  const who = c.full_name || c.email;
  const price = money(priceCents, currency);
  const isRequest = c.status === 'waiver_requested';
  const closed = ['passed', 'failed', 'cancelled', 'waiver_declined', 'waiver_withdrawn'].includes(c.status);

  return (
    <div className="card p-5">
      {context}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="text-white font-semibold">{who}</div>
          <div className="text-xs text-slate-400">
            {c.email} · {feeSummary(c)} · {isRequest ? 'asked' : 'opened'} {fmt(c.created_at)}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {c.fee_due && (
            <span className="text-xs px-2 py-1 rounded-full border border-amber-700 text-amber-200 bg-amber-950/40">
              Fee due {money(c.amount_cents, c.currency)}
            </span>
          )}
          <span className={`text-xs px-2 py-1 rounded-full border ${badgeCls(c.status)}`}>
            {STATUS_LABEL[c.status] ?? c.status}
            {c.interview_no > 1 && c.status !== 'passed' ? ' · re-exam' : ''}
          </span>
        </div>
      </div>

      <div className="grid md:grid-cols-2 gap-4 mt-4 text-sm">
        <div className="space-y-1 text-slate-300">
          {(isRequest || c.waiver_requested_at) && (
            <div className="rounded-lg border border-slate-800 bg-slate-950/40 p-3 mb-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">Fee-waiver request</div>
              <div className="mt-1">{c.waiver_reason_label || 'No reason given'}</div>
              {c.waiver_note && <div className="text-xs text-slate-300 mt-1">“{c.waiver_note}”</div>}
              <div className="text-xs text-slate-500 mt-1">Asked {fmt(c.waiver_requested_at)}</div>
              {c.waiver_admin_note && (
                <div className="text-xs text-slate-400 mt-1">Your message: {c.waiver_admin_note}</div>
              )}
            </div>
          )}
          {!isRequest && c.status !== 'waiver_declined' && c.status !== 'waiver_withdrawn' && (
            <div>
              Written exam: {c.exam_attempts} attempt{c.exam_attempts === 1 ? '' : 's'}
              {c.exam_attempts > 0 && <> · best {c.exam_best_pct}%</>}
              {c.exam_paper && (
                <div className="mt-1 text-xs text-amber-200">
                  Paper open, not handed in · opened {fmt(c.exam_paper.opened_at)}
                  {c.exam_paper.opened_estimated ? ' (or earlier)' : ''} ·{' '}
                  {c.exam_paper.answered} of {c.exam_paper.questions} answers saved
                  {c.exam_paper.saved_at ? ` · last saved ${fmt(c.exam_paper.saved_at)}` : ' · nothing saved yet'}
                </div>
              )}
              {c.exam_pass_awarded && (
                <div className="mt-1 text-xs text-emerald-200">
                  Pass awarded by you on {fmt(c.exam_pass_awarded.at)} · {c.exam_pass_awarded.reason}
                </div>
              )}
            </div>
          )}
          {(c.exam_log?.length ?? 0) > 0 && (
            <details className="mt-2">
              <summary className="text-xs uppercase tracking-wider text-slate-400 cursor-pointer">
                Written-exam record ({c.exam_log!.length})
              </summary>
              <ul className="mt-1 space-y-0.5">
                {c.exam_log!.map((e, i) => (
                  <li key={i} className="text-xs text-slate-300">
                    <span className="text-slate-500">{fmt(e.at)}</span> ·{' '}
                    <span className={e.event.startsWith('hand_in_') ? 'text-red-300' : ''}>
                      {EXAM_EVENT[e.event] ?? e.event}
                    </span>
                    {examLogLine(e) ? ` · ${examLogLine(e)}` : ''}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {/* Read before the oral examination: weakest competency first, so the
              interview can be aimed at what the paper says is thin. */}
          {c.exam_breakdown?.length > 0 && (
            <div className="mt-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">
                Where this candidate is weak
              </div>
              <ul className="mt-1 space-y-1">
                {c.exam_breakdown.map((b) => (
                  <li key={b.id} className="flex items-baseline justify-between gap-3">
                    <span className="text-xs text-slate-300">{b.label}</span>
                    <span
                      className={`text-xs font-mono shrink-0 ${
                        b.pct >= 80 ? 'text-emerald-300' : b.pct >= 60 ? 'text-amber-300' : 'text-rose-300'
                      }`}
                    >
                      {b.correct}/{b.total} · {b.pct}%
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {c.proposed_slots.length > 0 && (
            <div>
              <div className="text-xs uppercase tracking-wider text-slate-400 mt-2">Proposed windows{c.learner_timezone ? ` (${c.learner_timezone})` : ''}</div>
              <ul className="mt-1 space-y-1">
                {c.proposed_slots.map((s) => (
                  <li key={s.iso} className="flex items-start gap-2">
                    {canSchedule && c.status !== 'scheduled' && (
                      <input
                        type="radio"
                        name={`pick-${c.id}`}
                        checked={pick === s.iso}
                        onChange={() => setPick(s.iso)}
                        className="mt-1 accent-cyan-400"
                      />
                    )}
                    <span className="text-xs">{s.lines.join(' · ')}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {c.learner_note && <div className="text-xs text-slate-400 mt-2">Note: {c.learner_note}</div>}
          {c.scheduled_lines.length > 0 && (
            <div className="mt-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">Booked</div>
              {c.scheduled_lines.map((l) => (
                <div key={l} className="text-xs">{l}</div>
              ))}
              {c.meeting_url && (
                <a href={c.meeting_url} target="_blank" rel="noopener" className="text-xs text-cyan-400 break-all">
                  {c.meeting_url}
                </a>
              )}
            </div>
          )}
          {c.retake_after && c.status === 'retake_pending' && (
            <div className="text-xs text-slate-400">Re-examination can be proposed from {c.retake_after}</div>
          )}
          {c.outcome_note && <div className="text-xs text-slate-400 mt-2">Your note: {c.outcome_note}</div>}
          {c.certificate_code && (
            <div className="text-xs mt-2">
              Certificate <span className="font-mono text-slate-200">{c.certificate_code}</span>
            </div>
          )}
          {/* The record of every money decision on this candidate: who, when, why. */}
          {c.fee_log?.length > 0 && (
            <div className="mt-3">
              <div className="text-xs uppercase tracking-wider text-slate-400">Fee record</div>
              <ul className="mt-1 space-y-0.5">
                {c.fee_log.map((e, i) => (
                  <li key={i} className="text-xs text-slate-400">
                    {fmt(e.at)} · <span className="text-slate-200">{FEE_EVENT_LABEL[e.event] ?? e.event}</span>
                    {e.amount_cents ? <> {money(e.amount_cents, c.currency)}</> : null}
                    {e.by ? <> · {e.by}</> : null}
                    {/* The request's own note is shown in the box above. */}
                    {e.note && e.event !== 'requested' ? <> — “{e.note}”</> : null}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>

        <div className="space-y-3">
          {isRequest && (
            <div className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 space-y-2">
              <div className="text-xs uppercase tracking-wider text-amber-200 flex items-center gap-1">
                <MailQuestion className="w-3.5 h-3.5" /> Decide the {price} fee
              </div>
              <textarea
                rows={2}
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                maxLength={2000}
                placeholder="Message to the candidate (optional, goes into their email)"
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
              />
              <div className="flex flex-wrap gap-2">
                <ConfirmButton
                  disabled={busy === key}
                  className="btn-primary text-xs py-1.5 px-3"
                  title="The written examination opens at no charge"
                  message={`Waive the ${price} fee for ${who}? Their written examination opens now and they are emailed.`}
                  onConfirm={() =>
                    void run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/waiver`, {
                          method: 'POST',
                          body: JSON.stringify({ decision: 'waive', note: message }),
                        }),
                      `Fee waived. ${who} has been emailed and the written examination is open.`
                    )
                  }
                >
                  Waive
                </ConfirmButton>
                <ConfirmButton
                  disabled={busy === key}
                  className="btn-secondary text-xs py-1.5 px-3"
                  title="The written examination opens now; the interview waits for the fee"
                  message={`Open ${who}'s written examination now, with the ${price} fee due before the interview? They are emailed.`}
                  onConfirm={() =>
                    void run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/waiver`, {
                          method: 'POST',
                          body: JSON.stringify({ decision: 'defer', note: message }),
                        }),
                      `Written examination opened for ${who}; the ${price} fee is due before the interview. They have been emailed.`
                    )
                  }
                >
                  Pay before the interview
                </ConfirmButton>
                <ConfirmButton
                  disabled={busy === key}
                  className="btn-ghost text-xs text-amber-200"
                  title="Nothing opens until they register and pay"
                  message={`Ask ${who} to register and pay ${price}? Nothing opens until they do; they are emailed.`}
                  onConfirm={() =>
                    void run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/waiver`, {
                          method: 'POST',
                          body: JSON.stringify({ decision: 'decline', note: message }),
                        }),
                      `${who} has been asked to register and pay.`
                    )
                  }
                >
                  Ask them to pay now
                </ConfirmButton>
              </div>
              <p className="text-[11px] text-slate-400">
                Until you decide, they can still pay by card themselves, which closes the request.
              </p>
            </div>
          )}

          {c.fee_due && (
            <div className="rounded-lg border border-amber-500/30 p-3 space-y-2">
              <div className="text-xs text-amber-200">
                The {money(c.amount_cents, c.currency)} fee is due before the interview. The
                candidate is asked to pay before booking; until then interview times cannot be
                confirmed.
              </div>
              <input
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                maxLength={2000}
                placeholder="Message to the candidate (optional)"
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
              />
              <ConfirmButton
                disabled={busy === key}
                className="btn-secondary text-xs py-1.5 px-3"
                message={`Waive the ${money(c.amount_cents, c.currency)} fee ${who} still owes? They are emailed.`}
                onConfirm={() =>
                  void run(
                    key,
                    () =>
                      api(`/api/admin/academy/certification/advanced/${c.id}/waive-fee`, {
                        method: 'POST',
                        body: JSON.stringify({ note: message }),
                      }),
                    `Fee waived. ${who} has been emailed.`
                  )
                }
              >
                Waive the fee
              </ConfirmButton>
            </div>
          )}

          {canSchedule && c.status !== 'scheduled' && (
            <div className="rounded-lg border border-slate-800 p-3 space-y-2">
              <div className="text-xs uppercase tracking-wider text-slate-400 flex items-center gap-1">
                <CalendarClock className="w-3.5 h-3.5" /> Confirm a time ({minutes} min)
              </div>
              <input
                ref={customBox}
                type="datetime-local"
                value={custom}
                onChange={(e) => {
                  setCustom(e.target.value);
                  setCustomProblem('');
                }}
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
                title="Or pick a different time (your local clock)"
              />
              <input
                type="url"
                value={meeting}
                onChange={(e) => setMeeting(e.target.value)}
                placeholder="Meeting link (Zoom / Meet / Teams)"
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
              />
              <button
                type="button"
                disabled={busy === key}
                className="btn-primary text-xs py-1.5 px-3"
                onClick={() => {
                  // A half-filled box must never book the window picked above
                  // it: that is not the time on the screen.
                  const problem =
                    custom || customBox.current?.validity.badInput || !pick
                      ? timeProblem(customBox.current, custom)
                      : '';
                  setCustomProblem(problem);
                  if (problem) {
                    customBox.current?.focus();
                    return;
                  }
                  void run(
                    key,
                    () =>
                      api(`/api/admin/academy/certification/advanced/${c.id}/schedule`, {
                        method: 'POST',
                        body: JSON.stringify({
                          at: custom ? new Date(custom).toISOString() : pick,
                          meeting_url: meeting,
                        }),
                      }),
                    'Interview booked. The candidate has been emailed the details.'
                  );
                }}
              >
                Confirm {custom ? 'custom time' : pick ? 'selected window' : 'this time'} &amp; email candidate
              </button>
              {customProblem && (
                <div className="text-xs text-amber-300" role="alert">{customProblem}</div>
              )}
            </div>
          )}

          {c.status === 'scheduled' && c.postpone_requested_at && (
            <div className="rounded-lg border border-amber-600/60 bg-amber-950/30 p-3 text-sm text-amber-100">
              <div className="text-xs uppercase tracking-wider text-amber-300">
                New time requested · {fmt(c.postpone_requested_at)}
              </div>
              <div className="mt-1">“{c.postpone_reason}”</div>
              <div className="mt-1 text-xs text-amber-200/80">
                The booked time stands until you move it or release it below.
              </div>
            </div>
          )}

          {c.status === 'scheduled' && (
            <div className="rounded-lg border border-slate-800 p-3 space-y-2">
              <div className="text-xs text-slate-300 flex items-center gap-1">
                <CalendarClock className="w-3.5 h-3.5 text-cyan-400" />
                {c.calendar_event_id ? 'On your calendar' : 'Not on your calendar'}
                {c.booked_via === 'candidate' ? ' · booked by the candidate' : c.booked_via === 'admin' ? ' · booked by you' : ''}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  ref={moveBox}
                  type="datetime-local"
                  value={moveTo}
                  onChange={(e) => {
                    setMoveTo(e.target.value);
                    setMoveProblem('');
                  }}
                  className="rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
                  title="New time on your local clock"
                  aria-label="New interview time, on your local clock"
                  aria-invalid={!!moveProblem}
                />
                <button
                  type="button"
                  disabled={busy === key}
                  className="btn-secondary text-xs py-1.5 px-3"
                  onClick={() => {
                    const problem = timeProblem(moveBox.current, moveTo);
                    setMoveProblem(problem);
                    if (problem) {
                      moveBox.current?.focus();
                      return;
                    }
                    void run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/schedule`, {
                          method: 'POST',
                          body: JSON.stringify({ at: new Date(moveTo).toISOString(), meeting_url: c.meeting_url }),
                        }),
                      'Moved. The candidate has been emailed the new time.'
                    ).then(() => setMoveTo(''));
                  }}
                >
                  Move to this time
                </button>
              </div>
              {moveProblem ? (
                <div className="text-xs text-amber-300" role="alert">{moveProblem}</div>
              ) : (
                moveTo && (
                  <div className="text-xs text-cyan-300">
                    New time: {fmt(new Date(moveTo).toISOString())}, your clock.
                  </div>
                )
              )}
              <div className="text-xs text-slate-400">
                Agreed a new time with them? Move it here and they are emailed the new time. Otherwise
                release it and they are emailed to choose a new one{c.calendar_event_id ? ' (the calendar event is removed and Google tells them)' : ''}.
                Either way it does not use their re-examination.
              </div>
              <textarea
                rows={2}
                value={releaseNote}
                onChange={(e) => setReleaseNote(e.target.value)}
                placeholder="Message to the candidate with the release (optional), e.g. Any time next week suits me."
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
              />
              <button
                type="button"
                disabled={busy === key}
                className="btn-secondary text-xs py-1.5 px-3"
                onClick={() =>
                  window.confirm(
                    `Release ${who}'s booked time? It no longer stands, and they are emailed to choose a new one.`,
                  ) &&
                  run(
                    key,
                    () =>
                      api(`/api/admin/academy/certification/advanced/${c.id}/reopen`, {
                        method: 'POST',
                        body: JSON.stringify({ note: releaseNote }),
                      }),
                    `Booking released${c.calendar_event_id ? ' and removed from your calendar' : ''}. ${who} has been emailed to choose a new time.`,
                  ).then(() => setReleaseNote(''))
                }
              >
                Release this time: they choose a new one
              </button>
            </div>
          )}

          {(c.status === 'scheduled' || (c.oral?.length ?? 0) > 0) && (
            <div className="rounded-lg border border-emerald-500/30 p-3 space-y-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">Oral examination</div>
              {(c.oral ?? []).map((s) => (
                <div key={s.id} className="text-xs text-slate-300">
                  <OralRecordLine s={s} />
                </div>
              ))}
              <button type="button" className="btn-primary text-xs py-1.5 px-3" onClick={() => setInterview(true)}>
                {c.status === 'scheduled' ? 'Open the interviewer screen' : 'View the interview record'}
              </button>
              {c.status === 'scheduled' && (
                <div className="text-xs text-slate-400">
                  Large-type questions to read on the call, scoring and notes saved on this candidate; its last step
                  records the outcome and, on a pass, issues the signed certificate.
                </div>
              )}
            </div>
          )}
          {interview && (
            <OralExamScreen
              rowId={c.id}
              onClose={() => {
                setInterview(false);
                void run(key, async () => undefined, 'Interview record saved.');
              }}
            />
          )}

          {c.status === 'scheduled' && (
            <div className="rounded-lg border border-cyan-500/30 p-3 space-y-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">Record the outcome</div>
              <textarea
                rows={3}
                value={outcomeNote}
                onChange={(e) => setOutcomeNote(e.target.value)}
                placeholder="Private examiner notes (never shown to the learner)"
                className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
              />
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={busy === key}
                  className="btn-primary text-xs py-1.5 px-3"
                  onClick={() =>
                    window.confirm(
                      'Record a PASS for this candidate? The signed Certificate of Verified Competency is issued and emailed to them now.',
                    ) &&
                    run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/outcome`, {
                          method: 'POST',
                          body: JSON.stringify({ result: 'pass', note: outcomeNote }),
                        }),
                      'Pass recorded — the signed Certificate of Verified Competency has been issued and emailed.'
                    )
                  }
                >
                  Pass — issue signed certificate
                </button>
                {c.interview_no < 2 && (
                  <>
                    <input
                      type="date"
                      value={retakeAfter}
                      onChange={(e) => setRetakeAfter(e.target.value)}
                      className="rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs"
                      title="Earliest date for the re-examination (default: 14 days)"
                    />
                    <button
                      type="button"
                      disabled={busy === key}
                      className="btn-secondary text-xs py-1.5 px-3"
                      onClick={() =>
                        window.confirm(
                          'Record NOT YET for this candidate? They are emailed now and offered the complimentary re-examination.',
                        ) &&
                        run(
                          key,
                          () =>
                            api(`/api/admin/academy/certification/advanced/${c.id}/outcome`, {
                              method: 'POST',
                              body: JSON.stringify({
                                result: 'retake',
                                note: outcomeNote,
                                retake_after: retakeAfter || null,
                              }),
                            }),
                          'Recorded as "not yet" — the candidate has been offered the complimentary re-examination.'
                        )
                      }
                    >
                      Not yet — offer re-examination
                    </button>
                  </>
                )}
                {c.interview_no >= 2 && (
                  <button
                    type="button"
                    disabled={busy === key}
                    className="btn-secondary text-xs py-1.5 px-3 border-red-900 text-red-300"
                    onClick={() =>
                      window.confirm(
                        'Record DID NOT PASS for this candidate? They are emailed the outcome now.',
                      ) &&
                      run(
                        key,
                        () =>
                          api(`/api/admin/academy/certification/advanced/${c.id}/outcome`, {
                            method: 'POST',
                            body: JSON.stringify({ result: 'fail', note: outcomeNote }),
                          }),
                        'Recorded as not passed — the candidate has been informed.'
                      )
                    }
                  >
                    Did not pass
                  </button>
                )}
              </div>
            </div>
          )}

          {c.exam_paper && c.exam_paper.answered > 0 && (
            <button
              type="button"
              disabled={busy === key}
              className="btn-secondary text-xs py-1.5 px-3"
              title="Grades the answers the candidate saved, uses an attempt and emails the result to both of you"
              onClick={() => {
                if (
                  !window.confirm(
                    `Hand in ${c.full_name || c.email}'s saved answers (${c.exam_paper!.answered} of ${c.exam_paper!.questions}) for grading? This uses attempt ${c.exam_attempts + 1} and emails the result to both of you.`,
                  )
                )
                  return;
                void run(
                  key,
                  () => api(`/api/admin/academy/certification/advanced/${c.id}/hand-in-saved`, { method: 'POST' }),
                  'Saved answers handed in and graded. The result is on the card and has been emailed.',
                );
              }}
            >
              Hand in their saved answers
            </button>
          )}

          {c.status === 'exam_failed' && (
            <button
              type="button"
              disabled={busy === key}
              className="btn-secondary text-xs py-1.5 px-3"
              onClick={() =>
                run(
                  key,
                  () => api(`/api/admin/academy/certification/advanced/${c.id}/reset-exam`, { method: 'POST' }),
                  'Written examination attempts reset.'
                )
              }
            >
              Give the written exam back
            </button>
          )}

          {/* For a paper lost to a fault on the site's side: the journey goes on
              as after a graded pass (email, then booking the oral exam). */}
          {(c.status === 'purchased' || c.status === 'exam_failed') && (
            <div className="rounded-lg border border-slate-800 p-3 space-y-2">
              <div className="text-xs uppercase tracking-wider text-slate-400">Award a pass on the written exam</div>
              <p className="text-xs text-slate-400">
                Only when their paper was lost to a fault on the site's side. They are emailed that they
                passed and can book the oral examination with you. No score is recorded and no attempt
                is used.
              </p>
              <div className="flex items-center gap-2">
                <input
                  value={awardReason}
                  onChange={(e) => setAwardReason(e.target.value)}
                  placeholder="Why (kept on their record, not shown to them)"
                  maxLength={1000}
                  className="flex-1 rounded-lg bg-slate-950/70 border border-slate-800 px-2 py-1 text-white text-xs"
                />
                <button
                  type="button"
                  disabled={busy === key || awardReason.trim().length < 3}
                  className="btn-secondary text-xs py-1.5 px-3"
                  onClick={() => {
                    const paper = c.exam_paper
                      ? ` Their open paper is closed${c.exam_paper.answered ? ` and its ${c.exam_paper.answered} saved answers are set aside` : ''}.`
                      : '';
                    if (
                      !window.confirm(
                        `Record the written examination as PASSED for ${who}, without a graded paper?${paper} They are emailed now and can book the oral examination. This cannot be undone here.`,
                      )
                    )
                      return;
                    void run(
                      key,
                      () =>
                        api(`/api/admin/academy/certification/advanced/${c.id}/award-pass`, {
                          method: 'POST',
                          body: JSON.stringify({ reason: awardReason.trim() }),
                        }),
                      'Pass awarded. The candidate has been emailed and can now book the oral examination.',
                    );
                  }}
                >
                  Award a pass
                </button>
              </div>
            </div>
          )}

          {!closed && !isRequest && (
            <div className="flex items-center gap-2">
              <input
                value={cancelNote}
                onChange={(e) => setCancelNote(e.target.value)}
                placeholder="Reason"
                className="flex-1 rounded-lg bg-slate-950/70 border border-slate-800 px-2 py-1 text-white text-xs"
              />
              <button
                type="button"
                disabled={busy === key || !cancelNote}
                className="btn-ghost text-xs text-red-300"
                onClick={() =>
                  run(
                    key,
                    () =>
                      api(`/api/admin/academy/certification/advanced/${c.id}/cancel`, {
                        method: 'POST',
                        body: JSON.stringify({ note: cancelNote }),
                      }),
                    'Examination cancelled.'
                  )
                }
              >
                Cancel examination
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// ----- Certificate row -----------------------------------------------------------

function CertificateRow({
  r,
  busy,
  run,
}: {
  r: CertRow;
  busy: string | null;
  run: (key: string, fn: () => Promise<unknown>, done: string) => Promise<void>;
}) {
  const [reason, setReason] = useState('');
  const [newName, setNewName] = useState('');
  const key = `cert-${r.code}`;
  return (
    <tr className="border-t border-slate-800 align-top">
      <td className="px-3 py-2">
        <div className="font-mono text-slate-200">{r.code}</div>
        <div className="text-xs text-slate-400">
          {r.tier === 'verified' ? 'Verified Competency' : r.tier === 'attendance' ? 'Attendance' : 'Completion'}
        </div>
        <div className="flex gap-2 mt-1 text-xs">
          <a href={r.verify_url} target="_blank" rel="noopener" className="text-cyan-400">verify</a>
          <a href={`${API_BASE}${r.pdf_url}`} target="_blank" rel="noopener" className="text-cyan-400">pdf</a>
        </div>
      </td>
      <td className="px-3 py-2">
        <div className="text-slate-200">{r.learner_name}</div>
        <div className="text-xs text-slate-400">{r.email}</div>
      </td>
      <td className="px-3 py-2 text-slate-300">
        {fmt(r.issued_at)}
        {r.exam_date && <div className="text-xs text-slate-400">examined {r.exam_date}</div>}
        <div className="text-xs text-slate-500">{r.email_sent_at ? 'emailed' : 'email not sent'}</div>
      </td>
      <td className="px-3 py-2">
        <span className={`text-xs px-2 py-1 rounded-full border ${r.status === 'issued' ? 'border-emerald-700 text-emerald-200' : 'border-red-900 text-red-300'}`}>
          {r.status}
        </span>
        {!r.signature_valid && <div className="text-xs text-amber-300 mt-1">signature INVALID</div>}
        {r.revoke_reason && <div className="text-xs text-slate-400 mt-1">{r.revoke_reason}</div>}
      </td>
      <td className="px-3 py-2">
        <div className="flex flex-col gap-1">
          {r.status === 'issued' ? (
            <div className="flex items-center gap-1">
              <input
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="Reason"
                className="w-32 rounded bg-slate-950/70 border border-slate-800 px-2 py-1 text-white text-xs"
              />
              <button
                type="button"
                disabled={busy === key || reason.length < 3}
                className="btn-ghost text-xs text-red-300"
                onClick={() =>
                  run(
                    key,
                    () =>
                      api(`/api/admin/academy/certification/certificates/${r.code}/revoke`, {
                        method: 'POST',
                        body: JSON.stringify({ reason }),
                      }),
                    `${r.code} revoked.`
                  )
                }
              >
                Revoke
              </button>
            </div>
          ) : null}
          <div className="flex items-center gap-1">
            <input
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="Corrected name (optional)"
              className="w-40 rounded bg-slate-950/70 border border-slate-800 px-2 py-1 text-white text-xs"
            />
            <button
              type="button"
              disabled={busy === key}
              className="btn-ghost text-xs"
              onClick={() =>
                run(
                  key,
                  () =>
                    api(`/api/admin/academy/certification/certificates/${r.code}/reissue`, {
                      method: 'POST',
                      body: JSON.stringify({ learner_name: newName || null, resend_email: true }),
                    }),
                  `${r.code} re-issued and emailed.`
                )
              }
            >
              {r.status === 'revoked' ? 'Reinstate & re-issue' : 'Re-issue'}
            </button>
          </div>
        </div>
      </td>
    </tr>
  );
}
