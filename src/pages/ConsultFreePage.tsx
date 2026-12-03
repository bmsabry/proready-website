import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CalendarCheck,
  CalendarClock,
  Check,
  Gift,
  Globe,
  Loader2,
  Video,
} from 'lucide-react';
import { usePageMeta } from '../lib/meta';
import {
  consult,
  ConsultError,
  fmtDateTime,
  fmtDay,
  fmtMinutes,
  fmtTime,
  timeZoneOptions,
  visitorTimeZone,
  type FreeInvite,
} from '../lib/consultApi';

/* /consult/free/:token
 *
 * A personal link from the support desk: it books one free call for the
 * person it was sent to. No price and no card anywhere on this page. The
 * server decides everything (whether the link can book, the open times,
 * that the email typed is the address it was sent to); this page shows
 * what it says. Client-only, noindex: the token is private. */

const inputClass =
  'w-full bg-slate-900/60 border border-slate-700 rounded-lg px-4 py-3 text-sm text-slate-100 placeholder:text-slate-400 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400/30 transition-colors';
const labelClass = 'block text-xs font-mono font-medium text-slate-300 uppercase tracking-widest mb-2';
const DAYS_SHOWN = 10;

const Shell = ({ children }: { children: React.ReactNode }) => (
  <div className="relative pt-32 pb-24">
    <div className="hero-backdrop" />
    <div className="absolute inset-0 -z-10 bg-hero-radial" />
    <div className="container-site max-w-3xl">
      <span className="eyebrow">Free consultation</span>
      {children}
    </div>
  </div>
);

const ErrorBox = ({ children, id }: { children: React.ReactNode; id?: string }) => (
  <div
    id={id}
    role="alert"
    className="flex items-start gap-3 rounded-lg border border-red-900/60 bg-red-950/40 px-4 py-3 text-sm text-red-200"
  >
    <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" aria-hidden="true" />
    <div className="min-w-0 break-words">{children}</div>
  </div>
);

const firstName = (name: string) => (name || '').trim().split(/\s+/)[0] || '';

export default function ConsultFreePage() {
  const { token = '' } = useParams();
  const navigate = useNavigate();
  const uid = useId();
  usePageMeta('Book your free call', 'Book the free call you were invited to.', { noindex: true });

  const [tz, setTz] = useState('');
  const [invite, setInvite] = useState<FreeInvite | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [day, setDay] = useState<string | null>(null);
  const [showAllDays, setShowAllDays] = useState(false);
  const [slot, setSlot] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [form, setForm] = useState({ full_name: '', email: '', company: '', phone: '', topic: '' });
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const prefilled = useRef(false);

  useEffect(() => setTz(visitorTimeZone()), []);

  const load = useCallback(async () => {
    if (!token || !tz) return;
    try {
      const v = await consult.freeInvite(token, tz);
      setInvite(v);
      setLoadError(null);
      if (!prefilled.current && v.full_name) {
        prefilled.current = true;
        setForm((f) => ({ ...f, full_name: f.full_name || v.full_name }));
      }
    } catch (e) {
      setLoadError(
        e instanceof ConsultError && e.status === 404
          ? 'This link is not valid. Please open it exactly as it appears in your email.'
          : e instanceof Error
            ? e.message
            : 'Could not load this link.',
      );
    }
  }, [token, tz]);

  useEffect(() => {
    void load();
  }, [load]);

  const days = useMemo(() => (invite?.days ?? []).filter((d) => d.slots.length > 0), [invite]);
  const zones = useMemo(() => (tz ? timeZoneOptions(tz) : []), [tz]);
  useEffect(() => {
    if (!days.length) {
      setDay(null);
      return;
    }
    if (!day || !days.some((d) => d.date === day)) setDay(days[0].date);
  }, [days, day]);

  useEffect(() => {
    if (slot) headingRef.current?.focus();
  }, [slot]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!slot || !invite) return;
    setFormError(null);
    const name = form.full_name.trim();
    const email = form.email.trim();
    const topic = form.topic.trim();
    const missing: string[] = [];
    if (!name) missing.push('your name');
    if (!email) missing.push('your email');
    if (!topic) missing.push('what the call is about');
    if (missing.length) {
      setFormError(`Please enter ${missing.join(', ').replace(/, ([^,]*)$/, ' and $1')}.`);
      return;
    }
    setSubmitting(true);
    try {
      const res = await consult.freeBook(token, {
        start: slot,
        full_name: name,
        email,
        company: form.company.trim() || undefined,
        phone: form.phone.trim() || undefined,
        topic,
        timezone: tz,
      });
      // The booking's own page, where it can be cancelled.
      let path = `/consult/booking/${encodeURIComponent(res.ref)}?t=${encodeURIComponent(res.manage_token)}`;
      try {
        const u = new URL(res.manage_url);
        path = `${u.pathname}${u.search}`;
      } catch {
        /* keep the path built above */
      }
      navigate(`${path}${path.includes('?') ? '&' : '?'}free=booked`);
    } catch (err) {
      setSubmitting(false);
      if (err instanceof ConsultError && err.status === 409) {
        // The time was taken meanwhile, or the link can no longer book: show
        // what the server said, with fresh times.
        setSlot(null);
        setNotice(err.message);
        await load();
        return;
      }
      setFormError(err instanceof Error ? err.message : 'Could not book the call. Please try again.');
    }
  }

  if (!token) {
    return (
      <Shell>
        <h1 className="text-3xl md:text-4xl font-bold tracking-tight mt-3 mb-4">This link is incomplete</h1>
        <p className="text-slate-300">Please open the link from your email again.</p>
      </Shell>
    );
  }

  if (loadError && !invite) {
    return (
      <Shell>
        <h1 className="text-3xl md:text-4xl font-bold tracking-tight mt-3 mb-4">Link not available</h1>
        <ErrorBox>{loadError}</ErrorBox>
        <div className="mt-6 flex flex-wrap gap-3">
          <Link to="/contact" className="btn-secondary">Contact us</Link>
        </div>
      </Shell>
    );
  }

  if (!invite || !tz) {
    return (
      <Shell>
        <p className="mt-6 font-mono text-sm uppercase tracking-widest text-cyan-400 animate-pulse" role="status">
          Loading your invitation…
        </p>
      </Shell>
    );
  }

  const name = firstName(invite.full_name);
  const length = fmtMinutes(invite.minutes);
  const businessTz = invite.business_timezone || 'America/New_York';
  const differentZone = Boolean(tz && tz !== businessTz);

  // ------------------------------------------------------------ cannot book
  if (invite.state !== 'open') {
    const booked = invite.state === 'booked' && invite.booking;
    return (
      <Shell>
        <h1 className="text-3xl md:text-4xl font-bold tracking-tight mt-3 mb-4">
          {booked ? (
            <>Your free call is <span className="text-gradient">booked</span></>
          ) : invite.state === 'used' ? (
            'Thank you for your call'
          ) : (
            'This link cannot book a call'
          )}
        </h1>
        {invite.message && <p className="text-slate-300 mb-6">{invite.message}</p>}
        {invite.booking && (
          <div className="card p-6 sm:p-8">
            <p className="text-white font-semibold">{fmtDateTime(invite.booking.start, tz)}</p>
            <p className="text-slate-400 text-sm mt-1">{fmtMinutes(invite.booking.minutes)} on Google Meet</p>
            {booked && invite.booking.meet_url && (
              <a
                href={invite.booking.meet_url}
                target="_blank"
                rel="noopener noreferrer"
                className="mt-4 inline-flex items-center gap-2 text-cyan-400 hover:text-cyan-300 break-all"
              >
                <Video className="w-4 h-4 shrink-0" aria-hidden="true" /> {invite.booking.meet_url}
              </a>
            )}
          </div>
        )}
        <p className="mt-8 text-sm text-slate-400">
          Need help?{' '}
          <Link to="/contact" className="text-cyan-400 hover:text-cyan-300">Contact us</Link>, or reply to the
          email the link came in.
        </p>
      </Shell>
    );
  }

  // ------------------------------------------------------------ can book
  const tzPicker = (
    <label className="flex flex-wrap items-center gap-2 text-sm text-slate-300">
      <Globe className="w-4 h-4 text-cyan-400 shrink-0" aria-hidden="true" />
      <span>Times shown in</span>
      <select
        value={tz}
        onChange={(e) => {
          setSlot(null);
          setTz(e.target.value);
        }}
        className="max-w-full bg-slate-900/60 border border-slate-700 rounded-lg px-2 py-1.5 text-sm text-slate-100 focus:outline-none focus:border-cyan-400"
        aria-label="Time zone for the times shown"
      >
        {zones.map((z) => (
          <option key={z} value={z}>
            {z.replace(/_/g, ' ')}
          </option>
        ))}
      </select>
    </label>
  );

  let body: React.ReactNode;
  if (!slot) {
    const current = days.find((d) => d.date === day) ?? null;
    const shownDays = showAllDays ? days : days.slice(0, DAYS_SHOWN);
    body = (
      <div className="space-y-6">
        {tzPicker}
        {!invite.calendar_ok ? (
          <ErrorBox>The open times cannot be shown right now. Please try again in a few minutes.</ErrorBox>
        ) : days.length === 0 ? (
          <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-6 text-center">
            <p className="text-white font-semibold">No open times right now</p>
            <p className="text-sm text-slate-300 mt-1">
              Reply to the email this link came in and we will find a time with you.
            </p>
          </div>
        ) : (
          <>
            <fieldset>
              <legend className={labelClass}>Day</legend>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2">
                {shownDays.map((d) => {
                  const active = d.date === day;
                  return (
                    <button
                      key={d.date}
                      type="button"
                      onClick={() => setDay(d.date)}
                      aria-pressed={active}
                      className={`rounded-xl border px-3 py-2.5 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400/60 ${
                        active
                          ? 'border-cyan-400 bg-cyan-500/15 text-white'
                          : 'border-slate-800 bg-slate-950/60 text-slate-200 hover:border-slate-600'
                      }`}
                    >
                      <span className="block text-sm font-semibold">{fmtDay(d.date, 'short')}</span>
                      <span className="block text-xs text-slate-400 mt-0.5">
                        {d.slots.length} time{d.slots.length === 1 ? '' : 's'}
                      </span>
                    </button>
                  );
                })}
              </div>
              {days.length > DAYS_SHOWN && (
                <button
                  type="button"
                  onClick={() => setShowAllDays((v) => !v)}
                  className="btn-ghost mt-3"
                  aria-expanded={showAllDays}
                >
                  {showAllDays ? 'Show fewer days' : `Show all ${days.length} days`}
                </button>
              )}
            </fieldset>
            {current && (
              <fieldset>
                <legend className={labelClass}>Start time on {fmtDay(current.date)}</legend>
                <div className="grid grid-cols-3 sm:grid-cols-4 lg:grid-cols-6 gap-2">
                  {current.slots.map((s) => (
                    <button
                      key={s.start}
                      type="button"
                      onClick={() => {
                        setNotice(null);
                        setSlot(s.start);
                      }}
                      className="rounded-lg border border-slate-800 bg-slate-950/60 px-2 py-2.5 text-sm font-semibold text-slate-100 hover:border-cyan-400 hover:text-white transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400/60"
                      aria-label={fmtDateTime(s.start, tz)}
                    >
                      {fmtTime(s.start, tz)}
                    </button>
                  ))}
                </div>
              </fieldset>
            )}
          </>
        )}
      </div>
    );
  } else {
    const field = (k: keyof typeof form) => ({
      id: `${uid}-${k}`,
      name: k,
      value: form[k],
      onChange: (ev: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
        setForm({ ...form, [k]: ev.target.value }),
      className: inputClass,
    });
    body = (
      <form onSubmit={submit} noValidate className="space-y-6" aria-describedby={formError ? `${uid}-err` : undefined}>
        <div className="rounded-xl border border-slate-800 bg-slate-950/60 px-4 py-3 text-sm">
          <div className="text-white font-semibold break-words">
            {fmtDateTime(slot, tz)} · {length}
          </div>
          {differentZone && (
            <div className="text-slate-400 mt-0.5 break-words">{fmtDateTime(slot, businessTz)} for the expert</div>
          )}
          <div className="mt-1.5 inline-flex items-center gap-1.5 text-xs font-mono uppercase tracking-wider text-emerald-300">
            <Gift className="w-3.5 h-3.5" aria-hidden="true" /> Free: no card needed
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-5">
          <div>
            <label htmlFor={`${uid}-full_name`} className={labelClass}>
              Full name <span className="text-cyan-400" aria-hidden="true">*</span>
            </label>
            <input {...field('full_name')} autoComplete="name" required aria-required="true" maxLength={200} />
          </div>
          <div>
            <label htmlFor={`${uid}-email`} className={labelClass}>
              Your email <span className="text-cyan-400" aria-hidden="true">*</span>
            </label>
            <input
              {...field('email')}
              type="email"
              autoComplete="email"
              required
              aria-required="true"
              maxLength={254}
              aria-describedby={`${uid}-email-hint`}
            />
            <p id={`${uid}-email-hint`} className="mt-1.5 text-xs text-slate-400">
              The address this link was sent to{invite.email_hint ? ` (${invite.email_hint})` : ''}.
            </p>
          </div>
          <div>
            <label htmlFor={`${uid}-company`} className={labelClass}>Company (optional)</label>
            <input {...field('company')} autoComplete="organization" maxLength={200} />
          </div>
          <div>
            <label htmlFor={`${uid}-phone`} className={labelClass}>Phone (optional)</label>
            <input {...field('phone')} type="tel" autoComplete="tel" maxLength={40} />
          </div>
          <div className="sm:col-span-2">
            <label htmlFor={`${uid}-topic`} className={labelClass}>
              What the call is about <span className="text-cyan-400" aria-hidden="true">*</span>
            </label>
            <textarea
              {...field('topic')}
              rows={4}
              required
              aria-required="true"
              maxLength={4000}
              aria-describedby={`${uid}-topic-hint`}
              placeholder="The unit or system, what it is doing, what you have tried, and the decision you need to make."
            />
            <p id={`${uid}-topic-hint`} className="mt-1.5 text-xs text-slate-400">
              Do not include third-party proprietary or export-controlled information.
            </p>
          </div>
        </div>

        {formError && <ErrorBox id={`${uid}-err`}>{formError}</ErrorBox>}

        <div className="flex flex-col-reverse sm:flex-row sm:justify-between sm:items-center gap-3">
          <button type="button" className="btn-secondary" onClick={() => setSlot(null)} disabled={submitting}>
            <ArrowLeft className="w-4 h-4" aria-hidden="true" /> Change time
          </button>
          <button
            type="submit"
            className="btn-primary disabled:opacity-60 disabled:cursor-wait disabled:hover:translate-y-0"
            disabled={submitting}
          >
            {submitting ? (
              <>
                <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" /> Booking…
              </>
            ) : (
              <>
                <CalendarCheck className="w-4 h-4" aria-hidden="true" /> Book my free call
              </>
            )}
          </button>
        </div>
      </form>
    );
  }

  return (
    <Shell>
      <h1 className="text-3xl md:text-4xl font-bold tracking-tight mt-3 mb-3">
        Book your <span className="text-gradient">free call</span>
      </h1>
      <p className="text-slate-300 mb-2">
        {name ? `Hi ${name}. ` : ''}This personal link books one free {length} video call with Bassam Abdelnabi
        on Google Meet. There is nothing to pay and no card is needed.
      </p>
      {invite.expires_at && (
        <p className="text-sm text-slate-400 mb-8 flex items-start gap-2">
          <CalendarClock className="w-4 h-4 mt-0.5 shrink-0 text-cyan-400" aria-hidden="true" />
          <span>Book by {fmtDateTime(invite.expires_at, tz)}. The call itself can be any open time below.</span>
        </p>
      )}

      <div className="card p-6 sm:p-8">
        <ol className="flex flex-wrap items-center gap-x-5 gap-y-2 mb-6" aria-label="Booking steps">
          {[
            { n: 1, label: 'Time', done: Boolean(slot), here: !slot },
            { n: 2, label: 'Your details', done: false, here: Boolean(slot) },
          ].map((s) => (
            <li key={s.n} className="flex items-center gap-2" aria-current={s.here ? 'step' : undefined}>
              <span
                className={`inline-flex items-center justify-center w-7 h-7 shrink-0 rounded-full text-xs font-bold border ${
                  s.here
                    ? 'bg-cyan-500 text-slate-950 border-cyan-400'
                    : s.done
                      ? 'bg-cyan-500/15 text-cyan-300 border-cyan-500/40'
                      : 'bg-slate-900 text-slate-400 border-slate-700'
                }`}
              >
                {s.done ? <Check className="w-3.5 h-3.5" aria-hidden="true" /> : s.n}
              </span>
              <span className={`text-xs sm:text-sm ${s.here ? 'text-white font-semibold' : 'text-slate-400'}`}>{s.label}</span>
            </li>
          ))}
        </ol>
        <h2 ref={headingRef} tabIndex={-1} className="text-2xl font-bold mb-5 focus:outline-none">
          {slot ? 'Your details' : 'Pick a time'}
        </h2>
        {notice && !slot && (
          <div className="mb-5">
            <ErrorBox>{notice}</ErrorBox>
          </div>
        )}
        {body}
      </div>

      <p className="mt-10 text-sm text-slate-400">
        Questions?{' '}
        <Link to="/contact" className="text-cyan-400 hover:text-cyan-300 inline-flex items-center gap-1">
          Contact us <ArrowRight className="w-3.5 h-3.5" aria-hidden="true" />
        </Link>
      </p>
    </Shell>
  );
}
