import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ChevronDown, ChevronRight, MessagesSquare } from 'lucide-react';
import { api, AuthError } from './lib';
import { Notice } from './ui';

/* The oral examination (2026-12): the examiner's screen, the question bank
 * and the record kept on each candidate.
 *
 * The screen is built to be read aloud from while on a video call: one
 * question at a time in large, high-contrast type at the top of the screen
 * (near the camera), the points to listen for, follow-up probes, red flags,
 * and the model answer only on demand. Everything autosaves to the
 * candidate's interview record; the last step records the outcome through
 * the one certification path (a pass issues the signed certificate) and
 * freezes the record. Nothing here is ever shown to a learner. */

export type OralQuestion = {
  code: string;
  position: number;
  competency: string;
  module: string;
  module_title: string;
  topic: string;
  level: string;
  core: boolean;
  ask: string;
  look_for: string[];
  model_answer: string;
  probes: string[];
  red_flags: string[];
  source: string;
  active: boolean;
};

export type OralSummary = {
  id: number;
  interview_no: number;
  asked: number;
  met: number;
  part: number;
  not: number;
  unscored: number;
  decision: string;
  outcome: string;
  outcome_at: string | null;
  updated_at: string | null;
};

type Result = 'met' | 'part' | 'not';
type Item = { code: string; result: Result | null; ticks: boolean[]; note: string; seconds: number };
type SavedItem = Item & { competency: string; topic: string; ask: string; look_for: string[] };
type OralRecord = OralSummary & {
  items: SavedItem[];
  started_at: string | null;
  ended_at: string | null;
  overall_note: string;
  certificate_id: number | null;
  locked: boolean;
};
type RecordResponse = {
  candidate: {
    id: number;
    full_name: string;
    email: string;
    status: string;
    interview_no: number;
    scheduled_at: string | null;
    meeting_url: string;
    product_code: string;
    product_title: string;
  };
  record: OralRecord | null;
  history: OralRecord[];
  writable: boolean;
  questions: OralQuestion[];
};

const LABEL: Record<Result, string> = { met: 'Met', part: 'Partly met', not: 'Not met' };
const TONE: Record<Result, string> = { met: '#39c27a', part: '#e9c046', not: '#f06a62' };
const fmtClock = (t: number, pad = false) => {
  const s = Math.max(0, Math.floor(t));
  const m = Math.floor(s / 60);
  return `${pad && m < 10 ? '0' : ''}${m}:${String(s % 60).padStart(2, '0')}`;
};
const readK = () => {
  try {
    return Number(localStorage.getItem('oral-k')) || 1;
  } catch {
    return 1;
  }
};

/** One line for the candidate card: what the interview record holds. */
export function OralRecordLine({ s }: { s: OralSummary }) {
  return (
    <span>
      {s.interview_no > 1 ? 'Re-examination' : 'Interview'} record: {s.asked} asked · met {s.met} · partly {s.part} ·
      not met {s.not}
      {s.unscored ? ` · ${s.unscored} unscored` : ''}
      {s.outcome ? ` · outcome: ${s.outcome}` : ' · open'}
    </span>
  );
}

// ----- The examiner's screen ----------------------------------------------------

export function OralExamScreen({ rowId, onClose }: { rowId: number; onClose: () => void }) {
  const [data, setData] = useState<RecordResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [set, setSet] = useState<string>('core');
  const [extra, setExtra] = useState<string[]>([]);
  const [idx, setIdx] = useState(0);
  const [items, setItems] = useState<Record<string, Item>>({});
  const [order, setOrder] = useState<string[]>([]);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const [endedAt, setEndedAt] = useState<number | null>(null);
  const [running, setRunning] = useState(false);
  const [decision, setDecision] = useState('');
  const [overall, setOverall] = useState('');
  const [retakeAfter, setRetakeAfter] = useState('');
  const [k, setK] = useState(readK);
  const [showAns, setShowAns] = useState(false);
  const [sheet, setSheet] = useState<'list' | 'record' | null>(null);
  const [save, setSave] = useState<'idle' | 'saving' | 'saved' | 'error'>('idle');
  const [done, setDone] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now());
  const dirty = useRef(false);
  const [ver, setVer] = useState(0);
  const noteRef = useRef<HTMLTextAreaElement>(null);

  const locked = !!data && (!data.writable || !!data.record?.locked);

  // The page behind stays still while the screen is open.
  useEffect(() => {
    const before = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = before;
    };
  }, []);

  useEffect(() => {
    api<RecordResponse>(`/api/admin/academy/oral/record/${rowId}`)
      .then((d) => {
        setData(d);
        const r = d.record;
        if (r) {
          const m: Record<string, Item> = {};
          r.items.forEach((i) => (m[i.code] = { code: i.code, result: i.result, ticks: i.ticks || [], note: i.note || '', seconds: i.seconds || 0 }));
          setItems(m);
          setOrder(r.items.map((i) => i.code));
          setStartedAt(r.started_at ? Date.parse(r.started_at) : null);
          setEndedAt(r.ended_at ? Date.parse(r.ended_at) : null);
          setDecision(r.decision || '');
          setOverall(r.overall_note || '');
          const known = new Set(d.questions.filter((q) => q.core).map((q) => q.code));
          setExtra(r.items.map((i) => i.code).filter((c) => !known.has(c)));
          if (r.locked) setSheet('record');
        }
      })
      .catch((e) => setError(e instanceof AuthError ? 'Your admin session has ended: sign in again.' : e.message));
  }, [rowId]);

  const qs = data?.questions ?? [];
  const byCode = useMemo(() => Object.fromEntries(qs.map((q) => [q.code, q])), [qs]);
  const mods = useMemo(() => {
    const m = new Map<string, string>();
    qs.forEach((q) => m.has(q.competency) || m.set(q.competency, `${q.module} · ${q.module_title}`));
    return [...m.entries()];
  }, [qs]);
  const list = useMemo(() => {
    if (set === 'core') return qs.filter((q) => q.core || extra.includes(q.code)).map((q) => q.code);
    if (set === 'all') return qs.map((q) => q.code);
    return qs.filter((q) => q.competency === set).map((q) => q.code);
  }, [qs, set, extra]);
  const q = byCode[list[Math.min(idx, Math.max(0, list.length - 1))]];
  const it: Item | undefined = q ? items[q.code] : undefined;

  // `content` changes (scores, ticks, notes) save within a second or two;
  // the per-second clock only marks the record dirty for the 15 s autosave.
  const touch = (code: string, change: (i: Item) => Item, content = true) => {
    if (locked) return;
    setItems((m) => {
      const cur = m[code] ?? { code, result: null, ticks: [], note: '', seconds: 0 };
      return { ...m, [code]: change(cur) };
    });
    setOrder((o) => (o.includes(code) ? o : [...o, code]));
    dirty.current = true;
    if (content) setVer((v) => v + 1);
  };

  // Clocks: the interview from Start; each question while it is on screen.
  useEffect(() => {
    const t = window.setInterval(() => {
      setNow(Date.now());
      if (running && q && !locked) touch(q.code, (i) => ({ ...i, seconds: i.seconds + 1 }), false);
    }, 1000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running, q?.code, locked]);

  const payload = useCallback(() => {
    const asked = order
      .map((c) => items[c])
      .filter((i) => i && (i.result || i.note || i.ticks.some(Boolean) || i.seconds >= 20));
    return {
      items: asked,
      started_at: startedAt ? new Date(startedAt).toISOString() : null,
      ended_at: endedAt ? new Date(endedAt).toISOString() : null,
      decision,
      overall_note: overall,
    };
  }, [order, items, startedAt, endedAt, decision, overall]);

  const latest = useRef(payload);
  latest.current = payload;
  const flush = useCallback(async () => {
    if (locked || !data) return;
    dirty.current = false;
    setSave('saving');
    try {
      await api(`/api/admin/academy/oral/record/${rowId}`, { method: 'PUT', body: JSON.stringify(latest.current()) });
      setSave('saved');
    } catch (e) {
      dirty.current = true;
      setSave('error');
      setError(e instanceof AuthError ? 'Your admin session has ended: sign in again, then press Save.' : (e as Error).message);
    }
  }, [locked, data, rowId]);
  const flushRef = useRef(flush);
  flushRef.current = flush;

  // Autosave: shortly after a change, and every 15 s while the clock runs.
  useEffect(() => {
    if (!dirty.current) return;
    const t = window.setTimeout(() => void flushRef.current(), 1200);
    return () => window.clearTimeout(t);
  }, [ver, decision, overall, startedAt, endedAt]);
  useEffect(() => {
    if (!running) return;
    const t = window.setInterval(() => dirty.current && void flushRef.current(), 15000);
    return () => window.clearInterval(t);
  }, [running]);

  const close = async () => {
    if (dirty.current) await flush();
    onClose();
  };

  const go = (d: number) => {
    const n = idx + d;
    if (n < 0 || n >= list.length) return;
    setIdx(n);
    setShowAns(false);
  };
  const jump = (code: string) => {
    let L = list;
    if (!L.includes(code)) {
      if (set === 'core') {
        setExtra((e) => [...e, code]);
        L = [...qs.filter((x) => x.core || extra.includes(x.code) || x.code === code).map((x) => x.code)];
      } else {
        setSet('all');
        L = qs.map((x) => x.code);
      }
    }
    setIdx(Math.max(0, L.indexOf(code)));
    setShowAns(false);
    setSheet(null);
  };
  const startStop = () => {
    if (locked) return;
    if (!startedAt) {
      setStartedAt(Date.now());
      setRunning(true);
      dirty.current = true;
    } else setRunning((r) => !r);
  };
  const score = (r: Result) => q && touch(q.code, (i) => ({ ...i, result: i.result === r ? null : r }));
  const sizeBy = (d: number) =>
    setK((x) => {
      const v = Math.min(1.6, Math.max(0.7, +(x + d).toFixed(2)));
      try {
        localStorage.setItem('oral-k', String(v));
      } catch {
        /* private mode */
      }
      return v;
    });

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const el = document.activeElement as HTMLElement | null;
      const typing = !!el && /^(TEXTAREA|INPUT|SELECT)$/.test(el.tagName);
      if (e.key === 'Escape') {
        if (typing) el?.blur();
        else setSheet(null);
        return;
      }
      if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
      const key = e.key.toLowerCase();
      if (sheet && !['l', 'r'].includes(key)) return;
      const act: Record<string, () => void> = {
        arrowright: () => go(1),
        arrowleft: () => go(-1),
        '1': () => score('met'),
        '2': () => score('part'),
        '3': () => score('not'),
        a: () => setShowAns((v) => !v),
        n: () => noteRef.current?.focus(),
        s: startStop,
        l: () => setSheet((s) => (s === 'list' ? null : 'list')),
        r: () => setSheet((s) => (s === 'record' ? null : 'record')),
        '+': () => sizeBy(0.1),
        '=': () => sizeBy(0.1),
        '-': () => sizeBy(-0.1),
      };
      const f = act[key];
      if (f) {
        e.preventDefault();
        f();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  async function outcome(result: 'pass' | 'retake' | 'fail') {
    if (!data) return;
    const who = data.candidate.full_name || data.candidate.email;
    const ask = {
      pass: `Record a PASS for ${who}? The signed Certificate of Verified Competency is issued and emailed to them now, and this record becomes final.`,
      retake: `Record NOT YET for ${who}? They are emailed now and offered the complimentary re-examination. This record becomes final.`,
      fail: `Record DID NOT PASS for ${who}? They are emailed the outcome now. This record becomes final.`,
    }[result];
    if (!window.confirm(ask)) return;
    setBusy(true);
    setError(null);
    try {
      setEndedAt((e) => e ?? Date.now());
      await api(`/api/admin/academy/oral/record/${rowId}`, {
        method: 'PUT',
        body: JSON.stringify({ ...payload(), decision: result, ended_at: new Date(endedAt ?? Date.now()).toISOString() }),
      });
      const r = await api<{ record: OralRecord | null; certificate?: { code: string } }>(
        `/api/admin/academy/oral/record/${rowId}/outcome`,
        { method: 'POST', body: JSON.stringify({ result, overall_note: overall, retake_after: retakeAfter || null }) },
      );
      dirty.current = false;
      setRunning(false);
      setData((d) => (d ? { ...d, writable: false, record: r.record } : d));
      setDone(
        result === 'pass'
          ? `Pass recorded. Certificate ${r.certificate?.code ?? ''} has been issued and emailed to ${who}.`
          : result === 'retake'
            ? `Recorded as "not yet". ${who} has been offered the complimentary re-examination.`
            : `Recorded as not passed. ${who} has been informed.`,
      );
    } catch (e) {
      setError(e instanceof AuthError ? 'Your admin session has ended: sign in again.' : (e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const fs = (px: number) => ({ fontSize: `${Math.round(px * k)}px` });
  // Rendered into <body> (a portal) so no transformed ancestor in the admin
  // layout can trap the full-screen overlay inside its own box.
  const shell = 'fixed inset-0 z-[1000] overflow-y-auto';
  const portal = (node: React.ReactNode) => createPortal(node, document.body);
  const shellStyle: React.CSSProperties = { background: '#0f1114', color: '#f3f0e8', fontFamily: '"Atkinson Hyperlegible", system-ui, sans-serif' };

  if (!data) {
    return portal(
      <div className={shell} style={shellStyle}>
        <div className="p-8 text-lg">
          {error ? <Notice kind="error">{error}</Notice> : 'Opening the interview…'}
          <button className="btn-secondary mt-4" onClick={onClose}>Close</button>
        </div>
      </div>,
    );
  }

  const cand = data.candidate;
  const total = startedAt ? ((endedAt ?? now) - startedAt) / 1000 : 0;
  const askedItems = order.map((c) => items[c]).filter((i) => i && (i.result || i.note || i.ticks.some(Boolean) || i.seconds >= 20));
  const scheduled = cand.status === 'scheduled';
  const btn = 'rounded-lg border border-[#2a2f37] bg-[#171a1f] px-3 min-h-[40px] text-[15px] hover:border-slate-500';

  return portal(
    <div className={shell} style={shellStyle} role="dialog" aria-label="Oral examination">
      <div className="sticky top-0 z-10 flex flex-wrap items-center gap-x-3 gap-y-2 px-[3vw] py-2 border-b border-[#2a2f37]" style={{ background: '#0f1114' }}>
        <span className="font-bold text-[16px]">
          {cand.interview_no > 1 ? 'Re-examination' : 'Oral examination'} · {cand.full_name || cand.email}
        </span>
        <span className="text-[14px] font-bold" style={{ color: '#f06a62' }} title="Do not share this screen on the call">Private</span>
        <span className="text-[13px] text-slate-400">
          {locked ? 'Final record' : save === 'saving' ? 'Saving…' : save === 'saved' ? 'Saved' : save === 'error' ? 'Not saved' : ''}
        </span>
        <span className="flex-1" />
        <span className="text-[15px]">
          Interview <b className="tabular-nums text-[19px]" style={{ color: total > 3600 ? '#f06a62' : undefined }}>{fmtClock(total, true)}</b> / 60:00
        </span>
        <span className="text-[15px]">
          This question <b className="tabular-nums text-[19px]">{fmtClock(it?.seconds ?? 0)}</b>
        </span>
        {!locked && (
          <button className={btn} onClick={startStop}>{!startedAt ? 'Start clock (S)' : running ? 'Pause (S)' : 'Resume (S)'}</button>
        )}
        <select className={btn} value={set} onChange={(e) => { setSet(e.target.value); setIdx(0); setShowAns(false); }} aria-label="Question set">
          <option value="core">Suggested set ({qs.filter((x) => x.core).length}{extra.length ? ` + ${extra.length}` : ''})</option>
          <option value="all">All {qs.length}</option>
          {mods.map(([c, t]) => (
            <option key={c} value={c}>{c} · {t}</option>
          ))}
        </select>
        <button className={btn} onClick={() => setSheet('list')}>Questions</button>
        <button className={btn} onClick={() => setSheet('record')}>Record</button>
        <button className={btn} onClick={() => sizeBy(-0.1)} aria-label="Smaller text">A−</button>
        <button className={btn} onClick={() => sizeBy(0.1)} aria-label="Larger text">A+</button>
        <button className={btn} onClick={() => void close()}>Close</button>
      </div>

      {error && <div className="px-[3vw] pt-3"><Notice kind="error">{error}</Notice></div>}
      {done && <div className="px-[3vw] pt-3"><Notice kind="success">{done}</Notice></div>}

      {!qs.length ? (
        <div className="max-w-3xl mx-auto p-8 text-lg text-slate-300">
          No oral questions are loaded for {cand.product_title} yet. Load them under Certification → Oral question bank.
        </div>
      ) : q ? (
        <main className="mx-auto pt-5 pb-48" style={{ maxWidth: 'min(1180px, 94vw)' }}>
          <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-[16px] text-slate-400 mb-2">
            <span className="rounded-full border border-[#2a2f37] px-3 py-0.5 font-bold text-[#f3f0e8]">{q.competency} · {q.module}</span>
            <span>{q.module_title}</span>
            <span>· {q.topic}</span>
            {q.level && <span>· {q.level}</span>}
            {q.core && <span className="font-bold" style={{ color: '#7cc4ff' }}>★ suggested</span>}
            <span>· {q.code}</span>
          </div>
          <h1 className="font-bold mb-5" style={{ ...fs(46), lineHeight: 1.28, maxWidth: '34ch', textWrap: 'pretty' } as React.CSSProperties}>
            {q.ask}
          </h1>
          <div className="grid gap-5 lg:grid-cols-[1.25fr_1fr]">
            <section className="rounded-2xl border border-[#2a2f37] bg-[#171a1f] px-5 py-4">
              <h2 className="text-[15px] font-bold text-slate-400 mb-2">Listen for · tick what is covered</h2>
              <ul>
                {q.look_for.map((x, i) => {
                  const on = !!it?.ticks[i];
                  return (
                    <li
                      key={i}
                      onClick={() => touch(q.code, (c) => { const t = [...c.ticks]; t[i] = !t[i]; return { ...c, ticks: t }; })}
                      className="flex gap-3 items-start rounded-lg px-1.5 py-2 cursor-pointer hover:bg-white/5"
                      style={{ ...fs(24), lineHeight: 1.35 }}
                    >
                      <span
                        className="flex-none grid place-items-center rounded-md border-2 font-bold"
                        style={{ width: '1.05em', height: '1.05em', marginTop: '.15em', fontSize: '.8em', borderColor: on ? TONE.met : '#808792', background: on ? TONE.met : 'transparent', color: '#06110a' }}
                      >
                        {on ? '✓' : ''}
                      </span>
                      <span style={{ color: on ? '#b9bec7' : undefined }}>{x}</span>
                    </li>
                  );
                })}
              </ul>
            </section>
            <section className="rounded-2xl border border-[#2a2f37] bg-[#171a1f] px-5 py-4">
              <h2 className="text-[15px] font-bold text-slate-400 mb-2">Follow-up probes</h2>
              <ol className="list-decimal pl-5" style={fs(21)}>
                {q.probes.map((p, i) => (
                  <li key={i} className="mb-2.5">{p}</li>
                ))}
              </ol>
              {q.red_flags.length > 0 && (
                <div className="mt-3 pt-3 border-t border-[#2a2f37] text-slate-300" style={fs(18)}>
                  <b style={{ color: '#f06a62' }}>Red flags:</b> {q.red_flags.join(' · ')}
                </div>
              )}
            </section>
          </div>
          <div className="mt-5">
            {showAns ? (
              <section className="rounded-2xl border border-[#2a2f37] bg-[#171a1f] px-5 py-4" style={{ ...fs(22), lineHeight: 1.5 }}>
                <h2 className="text-[15px] font-bold text-slate-400 mb-2">Model answer (A to hide)</h2>
                {q.model_answer}
              </section>
            ) : (
              <button onClick={() => setShowAns(true)} className="w-full text-left rounded-xl border border-dashed border-[#2a2f37] px-4 py-3 text-slate-400 text-[17px]">
                Show model answer (A)
              </button>
            )}
          </div>
          <div className="text-[15px] text-slate-500 mt-3">Rests on: {q.source}</div>
        </main>
      ) : (
        <p className="p-8">No questions in this set.</p>
      )}

      {q && (
        <div className="fixed left-0 right-0 bottom-0 z-10 border-t border-[#2a2f37] px-[3vw] py-2.5" style={{ background: '#0f1114' }}>
          <div className="mx-auto grid gap-2.5 items-center grid-cols-3 lg:grid-cols-[auto_auto_auto_minmax(0,1fr)_auto]" style={{ maxWidth: 'min(1180px, 94vw)' }}>
            {(['met', 'part', 'not'] as Result[]).map((r, i) => {
              const on = it?.result === r;
              return (
                <button
                  key={r}
                  disabled={locked}
                  onClick={() => score(r)}
                  className="rounded-xl border-2 px-4 min-h-[52px] font-bold text-[18px] whitespace-nowrap"
                  style={{ borderColor: on ? TONE[r] : '#2a2f37', background: on ? TONE[r] : '#171a1f', color: on ? '#111' : undefined }}
                >
                  {r === 'part' ? 'Partly' : LABEL[r]} <span className="opacity-70 text-[14px]">{i + 1}</span>
                </button>
              );
            })}
            <textarea
              ref={noteRef}
              disabled={locked}
              value={it?.note ?? ''}
              onChange={(e) => touch(q.code, (c) => ({ ...c, note: e.target.value }))}
              placeholder="Notes on this answer (N)"
              className="col-span-3 lg:col-span-1 h-[52px] resize-none rounded-xl border border-[#2a2f37] bg-[#171a1f] px-3 py-2 text-[17px]"
            />
            <div className="col-span-3 lg:col-span-1 flex items-center justify-center gap-2">
              <button className="rounded-xl border border-[#2a2f37] bg-[#171a1f] min-w-[52px] min-h-[52px] text-[22px] font-bold" onClick={() => go(-1)} aria-label="Previous">‹</button>
              <span className="tabular-nums text-slate-400 text-[16px] whitespace-nowrap">{Math.min(idx, list.length - 1) + 1} / {list.length}</span>
              <button className="rounded-xl border border-[#2a2f37] bg-[#171a1f] min-w-[52px] min-h-[52px] text-[22px] font-bold" onClick={() => go(1)} aria-label="Next">›</button>
            </div>
          </div>
          <div className="text-center text-[13px] text-slate-500 mt-1.5 hidden lg:block">
            Covered {(it?.ticks ?? []).filter(Boolean).length} of {q.look_for.length} points · ← → move · 1 2 3 score · A answer · N notes · S clock · L list · R record · + − size
          </div>
        </div>
      )}

      {sheet && (
        <div className="fixed inset-0 z-20 bg-black/60" onClick={() => setSheet(null)}>
          {sheet === 'list' ? (
            <div className="absolute left-0 top-0 bottom-0 w-[min(560px,92vw)] overflow-y-auto border-r border-[#2a2f37] p-5" style={{ background: '#0f1114' }} onClick={(e) => e.stopPropagation()}>
              <h2 className="text-2xl font-bold mb-1">All {qs.length} questions</h2>
              <p className="text-[15px] text-slate-400">★ suggested set. Picking one outside the current set adds it.</p>
              {mods.map(([c, t]) => (
                <div key={c}>
                  <h3 className="text-[16px] text-slate-400 font-bold mt-4 mb-1">{c} · {t}</h3>
                  {qs.filter((x) => x.competency === c).map((x) => {
                    const r = items[x.code]?.result;
                    return (
                      <button key={x.code} onClick={() => jump(x.code)} className={`w-full grid grid-cols-[18px_minmax(0,1fr)_auto] gap-2.5 items-center text-left rounded-lg px-1.5 py-2 text-[17px] hover:bg-white/5 ${q?.code === x.code ? 'bg-white/5' : ''}`}>
                        <span className="w-3.5 h-3.5 rounded-full border-2" style={{ borderColor: r ? TONE[r] : '#808792', background: r ? TONE[r] : 'transparent' }} />
                        <span>{x.core && <span style={{ color: '#7cc4ff' }}>★ </span>}{x.topic} <small className="text-slate-500">{x.code}{list.includes(x.code) ? '' : ' · not in set'}</small></span>
                        <small className="text-slate-500 tabular-nums">{items[x.code]?.seconds ? fmtClock(items[x.code].seconds) : ''}</small>
                      </button>
                    );
                  })}
                </div>
              ))}
            </div>
          ) : (
            <div className="absolute left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-[min(900px,94vw)] max-h-[92vh] overflow-y-auto rounded-2xl border border-[#2a2f37] p-6" style={{ background: '#0f1114' }} onClick={(e) => e.stopPropagation()}>
              <h2 className="text-3xl font-bold mb-1">Interview record</h2>
              <p className="text-[15px] text-slate-400">
                {cand.full_name || cand.email} · {cand.product_title}
                {startedAt ? ` · started ${new Date(startedAt).toLocaleString()}` : ''}
                {startedAt ? ` · ${Math.round(total / 60)} min` : ''} · {askedItems.length} questions asked
                {askedItems.some((i) => !i.result) ? ` · ${askedItems.filter((i) => !i.result).length} not yet scored` : ''}
              </p>
              <table className="w-full text-[16px] my-3">
                <thead>
                  <tr className="text-left text-slate-400 border-b border-[#2a2f37]">
                    <th className="py-1.5 pr-2">Competency</th><th className="text-right px-2">Asked</th><th className="text-right px-2">Met</th><th className="text-right px-2">Partly</th><th className="text-right px-2">Not met</th>
                  </tr>
                </thead>
                <tbody>
                  {mods.map(([c, t]) => {
                    const ci = askedItems.filter((i) => byCode[i.code]?.competency === c);
                    const n = (r: Result) => ci.filter((i) => i.result === r).length || '';
                    return (
                      <tr key={c} className="border-b border-[#2a2f37]">
                        <td className="py-1.5 pr-2">{c} · {t}</td>
                        <td className="text-right px-2 tabular-nums" style={{ color: ci.length ? undefined : '#e9c046' }}>{ci.length}</td>
                        <td className="text-right px-2 font-bold" style={{ color: TONE.met }}>{n('met')}</td>
                        <td className="text-right px-2 font-bold" style={{ color: TONE.part }}>{n('part')}</td>
                        <td className="text-right px-2 font-bold" style={{ color: TONE.not }}>{n('not')}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              <table className="w-full text-[15px] my-3">
                <thead>
                  <tr className="text-left text-slate-400 border-b border-[#2a2f37]">
                    <th className="py-1.5 pr-2">Question</th><th className="px-2">Result</th><th className="text-right px-2">Points</th><th className="px-2">Notes</th>
                  </tr>
                </thead>
                <tbody>
                  {askedItems.length ? askedItems.map((i) => (
                    <tr key={i.code} className="border-b border-[#2a2f37] align-top">
                      <td className="py-1.5 pr-2">{i.code} · {byCode[i.code]?.topic ?? data.record?.items.find((x) => x.code === i.code)?.topic}</td>
                      <td className="px-2 font-bold" style={{ color: i.result ? TONE[i.result] : undefined }}>{i.result ? LABEL[i.result] : '–'}</td>
                      <td className="text-right px-2 tabular-nums">{i.ticks.filter(Boolean).length}/{(byCode[i.code]?.look_for ?? []).length}</td>
                      <td className="px-2">{i.note}</td>
                    </tr>
                  )) : (
                    <tr><td colSpan={4} className="py-2 text-slate-400">Nothing asked yet.</td></tr>
                  )}
                </tbody>
              </table>
              <label className="block text-[15px] text-slate-300 mt-4 mb-1" htmlFor="oral-overall">Overall note (goes with the outcome; never shown to the candidate)</label>
              <textarea
                id="oral-overall"
                disabled={locked}
                rows={3}
                value={overall}
                onChange={(e) => { setOverall(e.target.value); dirty.current = true; }}
                className="w-full rounded-xl border border-[#2a2f37] bg-[#171a1f] px-3 py-2 text-[17px]"
              />
              {locked ? (
                <p className="mt-4 text-[16px]">
                  Outcome recorded: <b>{data.record?.outcome || cand.status}</b>
                  {data.record?.outcome_at ? ` on ${new Date(data.record.outcome_at).toLocaleString()}` : ''}. This record is final.
                </p>
              ) : (
                <div className="mt-4 space-y-2">
                  {!scheduled && (
                    <p className="text-[15px]" style={{ color: '#e9c046' }}>
                      The outcome can be recorded once the interview is booked (status now: {cand.status}). Your record is saved meanwhile.
                    </p>
                  )}
                  <div className="flex flex-wrap items-center gap-2.5">
                    <button disabled={busy || !scheduled} onClick={() => void outcome('pass')} className="rounded-xl px-5 min-h-[52px] font-bold text-[18px] disabled:opacity-40" style={{ background: TONE.met, color: '#06110a' }}>
                      Pass — issue signed certificate
                    </button>
                    {cand.interview_no < 2 ? (
                      <>
                        <input type="date" value={retakeAfter} onChange={(e) => setRetakeAfter(e.target.value)} className={btn} title="Earliest re-examination date (default: 14 days)" />
                        <button disabled={busy || !scheduled} onClick={() => void outcome('retake')} className={`${btn} min-h-[52px] font-bold disabled:opacity-40`}>
                          Not yet — offer re-examination
                        </button>
                      </>
                    ) : (
                      <button disabled={busy || !scheduled} onClick={() => void outcome('fail')} className={`${btn} min-h-[52px] font-bold disabled:opacity-40`} style={{ color: TONE.not }}>
                        Did not pass
                      </button>
                    )}
                    <button className={`${btn} min-h-[52px]`} onClick={() => { setEndedAt(endedAt ? null : Date.now()); setRunning(false); dirty.current = true; }}>
                      {endedAt ? 'Re-open interview' : 'End interview'}
                    </button>
                    <button className={`${btn} min-h-[52px]`} onClick={() => void flush()}>Save</button>
                  </div>
                </div>
              )}
              {data.history.length > 0 && (
                <p className="text-[14px] text-slate-400 mt-4">
                  Earlier sitting: {data.history.map((h) => `interview ${h.interview_no} · ${h.asked} asked · met ${h.met} · partly ${h.part} · not met ${h.not} · ${h.outcome || 'open'}`).join(' | ')}
                </p>
              )}
            </div>
          )}
        </div>
      )}
    </div>,
  );
}

// ----- The question bank (Certification tab) ----------------------------------------

export function OralBankCard({ productCode, onAuthError }: { productCode: string; onAuthError: () => void }) {
  const [bank, setBank] = useState<{ count: number; core_count: number; questions: OralQuestion[] } | null>(null);
  const [open, setOpen] = useState(false);
  const [openQ, setOpenQ] = useState<string | null>(null);
  const [paste, setPaste] = useState('');
  const [replace, setReplace] = useState(false);
  const [msg, setMsg] = useState<{ kind: 'error' | 'success'; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setBank(
        await api<{ count: number; core_count: number; questions: OralQuestion[] }>(
          `/api/admin/academy/oral/${encodeURIComponent(productCode)}/questions`,
        ),
      );
    } catch (e) {
      if (e instanceof AuthError) onAuthError();
      else setMsg({ kind: 'error', text: (e as Error).message });
    }
  }, [productCode, onAuthError]);
  useEffect(() => {
    void load();
  }, [load]);

  async function importBank() {
    setMsg(null);
    let questions: unknown;
    try {
      const parsed = JSON.parse(paste);
      questions = Array.isArray(parsed) ? parsed : parsed.questions;
      if (!Array.isArray(questions) || !questions.length) throw new Error('no questions');
    } catch {
      setMsg({ kind: 'error', text: 'Paste a JSON list of questions (or {"questions": [...]}).' });
      return;
    }
    if (replace && !window.confirm('Replace the whole bank? Questions not in this list are removed. Interview records keep their own copies.')) return;
    setBusy(true);
    try {
      const r = await api<{ count: number }>(`/api/admin/academy/oral/${encodeURIComponent(productCode)}/questions`, {
        method: 'POST',
        body: JSON.stringify({ questions, replace }),
      });
      setMsg({ kind: 'success', text: `Loaded. The bank now holds ${r.count} questions.` });
      setPaste('');
      await load();
    } catch (e) {
      if (e instanceof AuthError) onAuthError();
      else setMsg({ kind: 'error', text: (e as Error).message });
    } finally {
      setBusy(false);
    }
  }

  const groups = useMemo(() => {
    const m = new Map<string, OralQuestion[]>();
    (bank?.questions ?? []).forEach((q) => m.set(q.competency, [...(m.get(q.competency) ?? []), q]));
    return [...m.entries()];
  }, [bank]);

  return (
    <section className="card p-5">
      <button type="button" className="w-full flex items-center gap-2 text-left" onClick={() => setOpen((o) => !o)}>
        {open ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
        <MessagesSquare className="w-4 h-4 text-cyan-400" />
        <span className="text-base font-semibold text-white">Oral question bank</span>
        <span className="text-xs text-slate-400 ml-2">
          {bank ? `${bank.count} questions · ${bank.core_count} in the suggested set · only you see these` : 'Loading…'}
        </span>
      </button>
      {open && (
        <div className="mt-4 space-y-4 text-sm">
          {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}
          <p className="text-slate-400 text-xs">
            Open a candidate's interviewer screen from their card once the interview is booked. Each question carries what to
            ask, the points a passing answer covers, a model answer, probes, red flags and its slides.
          </p>
          {groups.map(([c, list]) => (
            <div key={c}>
              <div className="text-xs uppercase tracking-wider text-slate-400 mb-1">{c} · {list[0].module} · {list[0].module_title}</div>
              <div className="divide-y divide-slate-800 rounded-lg border border-slate-800">
                {list.map((q) => (
                  <div key={q.code} className="px-3 py-2">
                    <button type="button" className="w-full text-left flex gap-2" onClick={() => setOpenQ(openQ === q.code ? null : q.code)}>
                      <span className="text-slate-500 w-14 flex-none">{q.code}</span>
                      <span className="text-white flex-1">{q.core ? '★ ' : ''}{q.topic}</span>
                      <span className="text-slate-500 text-xs">{q.level}</span>
                    </button>
                    {openQ === q.code && (
                      <div className="mt-2 pl-16 space-y-2 text-slate-300">
                        <p className="text-white">{q.ask}</p>
                        <ul className="list-disc pl-5">{q.look_for.map((x, i) => <li key={i}>{x}</li>)}</ul>
                        <p className="text-slate-400">{q.model_answer}</p>
                        <p className="text-xs text-slate-500">Rests on: {q.source}</p>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>
          ))}
          <div className="rounded-lg border border-slate-800 p-3 space-y-2">
            <div className="text-xs uppercase tracking-wider text-slate-400">Load or update questions (JSON)</div>
            <textarea
              rows={4}
              value={paste}
              onChange={(e) => setPaste(e.target.value)}
              placeholder='[{"code": "C1-O1", "competency": "C1", "module": "GT-03", "topic": "…", "ask": "…", "look_for": ["…"], "model_answer": "…", "probes": [], "red_flags": [], "source": "GT-03 s20", "core": true}]'
              className="w-full rounded-lg bg-slate-950/70 border border-slate-700 px-2 py-1.5 text-white text-xs font-mono"
            />
            <div className="flex flex-wrap items-center gap-3">
              <label className="flex items-center gap-2 text-xs text-slate-300">
                <input type="checkbox" checked={replace} onChange={(e) => setReplace(e.target.checked)} />
                Replace the whole bank (otherwise questions are added or updated by code)
              </label>
              <button type="button" disabled={busy || !paste.trim()} className="btn-secondary text-xs py-1.5 px-3" onClick={() => void importBank()}>
                Load questions
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
