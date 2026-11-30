import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Download,
  ExternalLink,
  Loader2,
  Maximize2,
  Minimize2,
  Play,
  X,
} from 'lucide-react';
import { usePageMeta } from '../../lib/meta';
import {
  academy,
  ApiError,
  GateBlock,
  LessonDetail,
  lessonAssetUrl,
  slideImageUrl,
  slideVideoUrl,
} from '../../lib/academyApi';
import { PlayCredit } from '../../lib/playCredit';

/* Lesson player.
 *
 * Video is served by Cloudflare Stream through a signed, short-lived URL that
 * the API only mints after checking entitlement, so there is no public URL to
 * share. The iframe player has downloads disabled server-side; the watermark
 * over it carries the learner's own email, which is the part that actually
 * deters redistribution once a recording leaves the building.
 *
 * Progress is reported on a 15s heartbeat rather than continuously. The API
 * clamps each beat to 60s of credit. A lecture earns credit for the seconds
 * of the recording that actually play, read from the player (playCredit.ts):
 * any speed counts, pauses and jumps do not, so a page left open cannot
 * fabricate completion. Only if the player's script is blocked does the page
 * fall back to counting time with the lecture in front of the learner. */

const HEARTBEAT_MS = 15000;
// The most one heartbeat may report; the API clamps to the same.
const MAX_BEAT_CREDIT_S = 60;

// "About 12 min to go": how much more of the lecture has to play before it
// counts as complete, so nobody is left guessing why it isn't ticked yet.
const lectureLeft = (neededS: number, watchedS: number) => {
  const left = Math.max(0, neededS - watchedS);
  if (left <= 0) return 'Saving your progress…';
  const minutes = Math.ceil(left / 60);
  return `Marked complete once you have watched most of the lecture: about ${minutes} min to go`;
};

const Watermark = ({ text }: { text: string }) =>
  text ? (
    <div
      className="pointer-events-none absolute inset-0 z-10 overflow-hidden select-none"
      aria-hidden="true"
    >
      <span className="absolute top-3 right-4 text-[11px] font-mono text-white/35 drop-shadow">
        {text}
      </span>
      {/* Centered above the deck's footer band — the bottom-left corner
          collided with the slides' own footer text. */}
      <span className="absolute bottom-[13%] left-1/2 -translate-x-1/2 text-[11px] font-mono text-white/25 drop-shadow">
        {text}
      </span>
    </div>
  ) : null;

const fmt = (s: number) => {
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = Math.floor(s % 60);
  return h
    ? `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
    : `${m}:${String(sec).padStart(2, '0')}`;
};

/* Chapter navigation over the Stream iframe.
 *
 * A three-and-a-half-hour lecture is unusable without it: the chapters come
 * from matching what was on screen to the deck's own section structure, so
 * they mark where a topic is genuinely taught rather than where a file
 * happened to be cut.
 *
 * Seeking uses Cloudflare's player SDK, which drives the existing iframe in
 * place. If the script is blocked — corporate proxy, offline, an adblocker
 * that dislikes the domain — the click falls back to reloading the iframe at
 * ?startTime=, which is slower but always works. Never leave the learner with
 * a chapter list that silently does nothing. */
const STREAM_SDK = 'https://embed.cloudflarestream.com/embed/sdk.latest.js';

const useStreamPlayer = (
  iframeRef: React.RefObject<HTMLIFrameElement>,
  enabled: boolean,
  // Lecture credit: every playhead reading goes here (see playCredit.ts).
  creditRef?: React.MutableRefObject<PlayCredit>,
  // Called when the recording plays to its end.
  endedRef?: React.MutableRefObject<(() => void) | null>
) => {
  const playerRef = useRef<any>(null);
  const [current, setCurrent] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;

    const frame = iframeRef.current;

    const attach = () => {
      const w = window as any;
      const el = iframeRef.current;
      if (cancelled || !w.Stream || !el) return;
      try {
        const player = w.Stream(el);
        playerRef.current = player;
        // A new player (first load, or reloaded at an offset) starts a fresh
        // run: its first reading must not count as a step from the old one.
        creditRef?.current.jump();
        if (creditRef) creditRef.current.attached = true;
        player.addEventListener('timeupdate', () => {
          const t = Number(player.currentTime) || 0;
          setCurrent(t);
          creditRef?.current.tick(t);
        });
        player.addEventListener('seeking', () => creditRef?.current.jump());
        player.addEventListener('ended', () => endedRef?.current?.());
      } catch {
        playerRef.current = null;
      }
    };

    // Seeking a not-yet-started video reloads the embed with ?startTime,
    // which swaps the iframe's document and orphans the old player handle.
    // Re-attaching on every load keeps the handle pointing at a live player.
    frame?.addEventListener('load', attach);

    let tag = document.querySelector<HTMLScriptElement>(`script[src="${STREAM_SDK}"]`);
    if ((window as any).Stream) {
      attach();
    } else {
      if (!tag) {
        tag = document.createElement('script');
        tag.src = STREAM_SDK;
        tag.async = true;
        document.head.appendChild(tag);
      }
      tag.addEventListener('load', attach);
    }
    return () => {
      cancelled = true;
      frame?.removeEventListener('load', attach);
      tag?.removeEventListener('load', attach);
    };
  }, [iframeRef, enabled, creditRef, endedRef]);

  const seek = useCallback(
    (seconds: number) => {
      const player = playerRef.current;
      // A player that has not loaded its metadata yet reports duration 0,
      // and assigning currentTime on it is silently dropped — the chapter
      // click would look dead until the learner pressed play first. Only
      // the reload path can open a cold video at an offset, so require a
      // real duration before trusting the in-place seek.
      const ready =
        player && Number.isFinite(player.duration) && player.duration > 0;
      // A chapter click is a jump, not watching: it earns no credit.
      creditRef?.current.jump();
      if (ready) {
        try {
          player.currentTime = seconds;
          player.play?.();
          setCurrent(seconds);
          return;
        } catch {
          /* fall through to the reload path */
        }
      }
      const el = iframeRef.current;
      if (!el) return;
      const base = el.src.split('?')[0];
      playerRef.current = null;
      el.src = `${base}?startTime=${Math.floor(seconds)}s&autoplay=true`;
      setCurrent(seconds);
    },
    [iframeRef, creditRef]
  );

  return { seek, current };
};

const ChapterList = ({
  chapters,
  current,
  onSeek,
}: {
  chapters: LessonDetail['chapters'];
  current: number;
  onSeek: (s: number) => void;
}) => {
  const activeIndex = chapters.reduce(
    (acc, c, i) => (current >= c.start_s ? i : acc),
    -1
  );
  return (
    <div className="card p-0 mb-6 overflow-hidden">
      <div className="px-4 py-3 border-b border-slate-800 flex items-baseline justify-between">
        <h2 className="text-sm font-semibold tracking-tight">Chapters</h2>
        <span className="text-[11px] font-mono text-slate-500">
          {chapters.length} sections
        </span>
      </div>
      <ol className="max-h-[22rem] overflow-y-auto divide-y divide-slate-800/70">
        {chapters.map((c, i) => (
          <li key={`${c.start_s}-${c.title}`}>
            <button
              type="button"
              onClick={() => onSeek(c.start_s)}
              aria-current={i === activeIndex ? 'true' : undefined}
              className={`w-full text-left px-4 py-2.5 flex items-baseline gap-3 transition-colors ${
                i === activeIndex
                  ? 'bg-cyan-500/10 text-cyan-200'
                  : 'hover:bg-slate-800/50 text-slate-300'
              }`}
            >
              <span className="font-mono text-xs text-slate-500 tabular-nums shrink-0 w-16">
                {fmt(c.start_s)}
              </span>
              <span className="flex-1 text-sm leading-snug">{c.title}</span>
              <span className="font-mono text-[11px] text-slate-600 shrink-0">
                {fmt(Math.max(0, c.end_s - c.start_s))}
              </span>
            </button>
          </li>
        ))}
      </ol>
    </div>
  );
};

/* In-browser deck viewer. The pixels come from the entitlement-checked,
 * per-learner-watermarked endpoint — there is no file to download, which is
 * the whole protection model for course materials. crossOrigin with
 * credentials is what lets the <img> carry the session cookie to the API.
 *
 * Present mode uses the browser Fullscreen API (button, or the F key);
 * neighbours of the current slide are prefetched so paging feels instant;
 * and every slide change is reported upward so completion can mean
 * "reached the last slide" rather than "opened the page". */
// How long a learner stays on a slide before its neighbours are fetched.
const PREFETCH_SETTLE_MS = 400;

const SlideViewer = ({
  lesson,
  onSlideViewed,
}: {
  lesson: LessonDetail;
  onSlideViewed?: (slideNumber: number, isLast: boolean) => void;
}) => {
  const slides = lesson.slides;
  const moduleId = lesson.module.id as number;
  // Resume where they left off — position_s carries the furthest slide
  // number for deck lessons.
  const [index, setIndex] = useState(() => {
    const saved = lesson.progress.position_s;
    return saved > 0 ? Math.min(saved, slides.length) - 1 : 0;
  });
  const [imgLoaded, setImgLoaded] = useState(false);
  // The slide's image request failed (session lapsed, network dropped, image
  // missing). `imgTry` forces a fresh request when the learner presses Retry.
  const [imgFailed, setImgFailed] = useState(false);
  const [imgTry, setImgTry] = useState(0);
  const [isFullscreen, setIsFullscreen] = useState(false);
  // Theater mode: a CSS full-viewport overlay used when the native
  // Fullscreen API is unavailable or denied (locked-down corporate
  // browsers, embedded contexts). Present must always work.
  const [theater, setTheater] = useState(false);
  // A movie embedded on the current slide is playing (replaces the still).
  const [playing, setPlaying] = useState(false);
  const playingRef = useRef(false);
  playingRef.current = playing;
  const stripRef = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  const current = slides[index];
  const presenting = isFullscreen || theater;

  const go = useCallback(
    (delta: number) =>
      setIndex((i) => Math.min(slides.length - 1, Math.max(0, i + delta))),
    [slides.length]
  );

  const togglePresent = useCallback(() => {
    if (document.fullscreenElement) {
      void document.exitFullscreen();
      return;
    }
    if (theater) {
      setTheater(false);
      return;
    }
    const el = shellRef.current;
    if (el?.requestFullscreen) {
      el.requestFullscreen().catch(() => setTheater(true));
    } else {
      setTheater(true);
    }
  }, [theater]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && /^(input|textarea|select)$/i.test(target.tagName)) return;
      // Ctrl/Cmd+F is "find in page" and Alt+Left is "back": not ours to take.
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      // Space on a focused button or link presses that control, nothing more.
      if (e.key === ' ' && target?.closest('button, a')) return;
      // While a slide movie is playing, space belongs to the player.
      if (
        (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') &&
        !(e.key === ' ' && playingRef.current)
      ) {
        e.preventDefault();
        go(1);
      }
      if (e.key === 'ArrowLeft' || e.key === 'PageUp') {
        e.preventDefault();
        go(-1);
      }
      if (e.key === 'f' || e.key === 'F') togglePresent();
      if (e.key === 'Escape') setTheater(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [go, togglePresent]);

  useEffect(() => {
    const onFsChange = () => setIsFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onFsChange);
    return () => document.removeEventListener('fullscreenchange', onFsChange);
  }, []);

  // Theater mode owns the viewport — stop the page behind it from scrolling.
  useEffect(() => {
    if (!theater) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = prev;
    };
  }, [theater]);

  // Show the spinner until THIS slide's pixels arrive; leaving a slide
  // always stops its movie.
  useEffect(() => {
    setImgLoaded(false);
    setImgFailed(false);
    setPlaying(false);
  }, [index]);

  // Report progress upward (furthest slide, and whether it's the last one).
  useEffect(() => {
    if (current) onSlideViewed?.(current.number, index === slides.length - 1);
  }, [index, current, slides.length, onSlideViewed]);

  // Prefetch the neighbours so Next/Prev render from the browser's private
  // cache instead of waiting a full round-trip per keypress, once the
  // learner has stopped on a slide. Paging quickly used to fetch three
  // neighbours for every slide passed, each stamped on the server
  // (2026-11-29: a fast run through one deck sent about 20 full-size
  // slides at once and ran the server out of memory).
  useEffect(() => {
    const timer = window.setTimeout(() => {
      [index + 1, index + 2, index - 1].forEach((i) => {
        const s = slides[i];
        if (!s) return;
        const img = new Image();
        img.crossOrigin = 'use-credentials';
        img.src = slideImageUrl(moduleId, s.number, 'lg');
      });
    }, PREFETCH_SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [index, slides, moduleId]);

  useEffect(() => {
    // Keep the active thumbnail in view as the learner pages through.
    const strip = stripRef.current;
    const active = strip?.querySelector<HTMLElement>(`[data-slide="${index}"]`);
    active?.scrollIntoView({ block: 'nearest', inline: 'center', behavior: 'smooth' });
  }, [index]);

  if (!slides.length || moduleId == null) return null;

  return (
    <div
      ref={shellRef}
      className={`select-none ${
        presenting
          ? `bg-black flex flex-col items-center justify-center px-6 py-4 ${
              theater ? 'fixed inset-0 z-[100]' : 'h-screen w-screen'
            }`
          : 'mb-6'
      }`}
      onContextMenu={(e) => e.preventDefault()}
    >
      <div
        className={`relative overflow-hidden bg-black ${
          presenting
            ? 'flex-1 min-h-0 w-full flex items-center justify-center'
            : 'rounded-xl border border-slate-800'
        }`}
      >
        {playing && current.has_video ? (
          <video
            key={`v-${current.number}`}
            src={slideVideoUrl(moduleId, current.number)}
            controls
            autoPlay
            crossOrigin="use-credentials"
            controlsList="nodownload noremoteplayback"
            disablePictureInPicture
            onContextMenu={(e) => e.preventDefault()}
            className={
              presenting
                ? 'max-h-full max-w-full w-auto h-auto object-contain'
                : 'w-full h-auto block max-h-[80vh] bg-black'
            }
          />
        ) : (
          <img
            key={`${current.number}-${imgTry}`}
            src={slideImageUrl(moduleId, current.number, 'lg')}
            crossOrigin="use-credentials"
            draggable={false}
            onLoad={() => setImgLoaded(true)}
            onError={() => setImgFailed(true)}
            alt={current.title || `Slide ${current.number}`}
            className={
              presenting
                ? 'max-h-full max-w-full w-auto h-auto object-contain'
                : 'w-full h-auto block'
            }
          />
        )}
        {!imgLoaded && !playing && !imgFailed && (
          <div className="absolute inset-0 grid place-items-center bg-slate-950/70 z-20">
            <span className="inline-flex items-center gap-2 text-sm font-mono uppercase tracking-widest text-cyan-400">
              <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" />
              Loading slide {current.number}…
            </span>
          </div>
        )}
        {imgFailed && !playing && (
          <div role="alert" className="absolute inset-0 grid place-items-center bg-slate-950/80 z-30 p-6 text-center">
            <div>
              <p className="text-sm text-slate-200 mb-4">
                Slide {current.number} could not be loaded. Check your connection, then try again.
                If it keeps happening, reload the page: you may have been signed out.
              </p>
              <button
                type="button"
                className="btn-secondary px-4 py-2 text-sm"
                onClick={() => {
                  setImgFailed(false);
                  setImgTry((n) => n + 1);
                }}
              >
                Try again
              </button>
            </div>
          </div>
        )}
        <Watermark text={lesson.watermark} />
        {/* Click zones: left third back, rest forward. Hidden while a movie
            plays so they never sit over the player's controls. */}
        {!playing && (
          <>
            <button
              type="button"
              aria-label="Previous slide"
              onClick={() => go(-1)}
              className="absolute inset-y-0 left-0 w-1/3 cursor-w-resize opacity-0"
            />
            <button
              type="button"
              aria-label="Next slide"
              onClick={() => go(1)}
              className="absolute inset-y-0 right-0 w-2/3 cursor-e-resize opacity-0"
            />
          </>
        )}
        {/* This slide carries a movie — offer Play over the still. */}
        {current.has_video && !playing && (
          <button
            type="button"
            aria-label="Play the video on this slide"
            onClick={() => setPlaying(true)}
            className="absolute inset-0 z-30 grid place-items-center group"
          >
            <span className="grid place-items-center w-20 h-20 rounded-full bg-slate-950/70 border border-cyan-400/60 shadow-lg backdrop-blur-sm transition-transform group-hover:scale-110">
              <Play className="w-9 h-9 text-cyan-300 translate-x-0.5" aria-hidden="true" />
            </span>
            <span className="absolute bottom-4 px-3 py-1 rounded-full bg-slate-950/80 border border-slate-700 text-xs font-mono uppercase tracking-widest text-cyan-300">
              This slide has a video. Click to play
            </span>
          </button>
        )}
        {playing && (
          <>
            <button
              type="button"
              aria-label="Close the video and return to the slide"
              onClick={() => setPlaying(false)}
              className="absolute top-3 right-3 z-30 inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-slate-950/80 border border-slate-600 text-xs text-slate-200 hover:border-cyan-400"
            >
              <X className="w-3.5 h-3.5" aria-hidden="true" /> Back to slide
            </button>
            {/* Escape hatch for browsers that throttle embedded media
                (corporate policies, battery savers): a top-level open of the
                same gated URL — the session cookie rides along. */}
            <a
              href={slideVideoUrl(moduleId, current.number)}
              target="_blank"
              rel="noopener noreferrer"
              className="absolute bottom-3 right-3 z-30 px-2.5 py-1 rounded-full bg-slate-950/80 border border-slate-700 text-[11px] text-slate-400 hover:text-cyan-300 hover:border-cyan-500/50"
            >
              Trouble playing? Open in a new tab
            </a>
          </>
        )}
      </div>

      <div
        className={`flex items-center justify-between gap-3 mt-3 ${
          presenting ? 'w-full max-w-3xl shrink-0' : ''
        }`}
      >
        <button type="button" onClick={() => go(-1)} disabled={index === 0}
          className="btn-secondary disabled:opacity-40">
          <ArrowLeft className="w-4 h-4" aria-hidden="true" /> Prev
        </button>
        <div className="text-sm text-slate-400 font-mono flex items-center gap-4">
          <span>
            {index + 1} / {slides.length}
          </span>
          {current.section && !presenting ? (
            <span className="text-slate-500 hidden sm:inline">{current.section}</span>
          ) : null}
          <button
            type="button"
            onClick={togglePresent}
            className="btn-secondary !py-1.5 !px-3 text-xs"
            title={presenting ? 'Exit presentation (F or Esc)' : 'Present fullscreen (F)'}
          >
            {presenting ? (
              <>
                <Minimize2 className="w-3.5 h-3.5" aria-hidden="true" /> Exit
              </>
            ) : (
              <>
                <Maximize2 className="w-3.5 h-3.5" aria-hidden="true" /> Present
              </>
            )}
          </button>
        </div>
        <button type="button" onClick={() => go(1)} disabled={index === slides.length - 1}
          className="btn-secondary disabled:opacity-40">
          Next <ArrowRight className="w-4 h-4" aria-hidden="true" />
        </button>
      </div>

      {!presenting && (
        <div
          ref={stripRef}
          className="mt-3 flex gap-2 overflow-x-auto pb-2"
          aria-label="Slide thumbnails"
        >
          {slides.map((s, i) => (
            <button
              key={s.number}
              type="button"
              data-slide={i}
              onClick={() => setIndex(i)}
              className={`shrink-0 rounded border ${
                i === index ? 'border-cyan-400' : 'border-slate-800 opacity-60 hover:opacity-100'
              }`}
              title={s.title || `Slide ${s.number}`}
            >
              <img
                src={slideImageUrl(moduleId, s.number, 'sm')}
                crossOrigin="use-credentials"
                draggable={false}
                loading="lazy"
                alt=""
                className="h-14 w-auto block rounded"
              />
            </button>
          ))}
        </div>
      )}
    </div>
  );
};

const Lesson: React.FC = () => {
  const { lessonId } = useParams();
  const navigate = useNavigate();
  const id = Number(lessonId);

  const [lesson, setLesson] = useState<LessonDetail | null>(null);
  const [error, setError] = useState('');
  // Structured gate refusal — lets us link to the blocking evaluation.
  const [gate, setGate] = useState<GateBlock | null>(null);
  const [loading, setLoading] = useState(true);
  const [completed, setCompleted] = useState(false);

  const lastBeat = useRef<number>(Date.now());
  // Video lessons: seconds of the recording actually played, fed by the
  // player (see playCredit.ts), and what the server has counted so far.
  const creditRef = useRef(new PlayCredit());
  const endedRef = useRef<(() => void) | null>(null);
  const playheadRef = useRef(0);
  const sentPositionRef = useRef(-1);
  const videoBeatBusy = useRef(false);
  const [watched, setWatched] = useState(0);
  // For deck lessons: the furthest slide number reached this session.
  // Reported as position_s so the server can mark the deck complete only
  // when the LAST slide has actually been reached.
  const maxSlideRef = useRef<number>(0);

  // Chapter navigation drives the Stream iframe in place; the hook only
  // attaches once a video lesson is actually on screen.
  const videoFrame = useRef<HTMLIFrameElement>(null);
  const { seek, current: playhead } = useStreamPlayer(
    videoFrame,
    lesson?.kind === 'video' && !!lesson.playback,
    creditRef,
    endedRef
  );
  playheadRef.current = playhead;

  usePageMeta(lesson?.title || 'Lesson', 'ProReadyEngineer course lesson.', {
    noindex: true,
  });

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    (async () => {
      try {
        // Asked together so the terms check below costs no extra wait.
        const [data, me] = await Promise.all([academy.lesson(id), academy.me().catch(() => null)]);
        if (cancelled) return;
        // The Training Terms are accepted on the course page. A lesson opened
        // straight from a link or a bookmark must not skip that step, so a
        // learner who has not accepted the current version is taken there
        // first. Free previews stay open to everyone.
        if (
          !data.is_preview &&
          me?.signed_in &&
          me.terms_version &&
          !me.terms_accepted &&
          !me.is_owner
        ) {
          navigate(`/learn/${data.module.product_code}`, { replace: true });
          return;
        }
        setLesson(data);
        setCompleted(data.progress.completed);
        setWatched(data.progress.watched_s || 0);
        creditRef.current = new PlayCredit();
        sentPositionRef.current = -1;
        maxSlideRef.current =
          data.kind === 'slides' ? data.progress.position_s || 0 : 0;
      } catch (err) {
        if (cancelled) return;
        // A lapsed session answers 403 here ("requires an enrollment"), not
        // 401, because previews are open to the public. Ask who is signed in:
        // nobody means sign in and come straight back to this lesson.
        if (err instanceof ApiError && (err.status === 401 || (err.status === 403 && !err.info))) {
          const me = err.status === 401 ? null : await academy.me().catch(() => null);
          if (cancelled) return;
          if (!me?.signed_in) {
            navigate(`/learn/signin?next=${encodeURIComponent(`/learn/lesson/${id}`)}`, {
              replace: true,
            });
            return;
          }
        }
        if (err instanceof ApiError && err.info?.code === 'gate_locked') {
          setGate(err.info);
        }
        setError(err instanceof ApiError ? err.message : 'Could not open this lesson.');
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [id, navigate]);

  const beat = useCallback(async () => {
    if (!lesson || lesson.is_preview) return;
    const now = Date.now();
    const delta = Math.round((now - lastBeat.current) / 1000);
    lastBeat.current = now;
    // A video whose player reports its playhead earns what it actually
    // played, at any speed; a pause or a jump earns nothing. Backlog beyond
    // one beat's allowance (a throttled background tab) goes in follow-up
    // beats rather than being lost to the server's 60 s cap.
    if (lesson.kind === 'video' && creditRef.current.live) {
      if (videoBeatBusy.current) return;
      videoBeatBusy.current = true;
      try {
        for (let round = 0; round < 4; round += 1) {
          const credit = creditRef.current.take(MAX_BEAT_CREDIT_S);
          const position = Math.floor(playheadRef.current);
          if (credit <= 0 && position === sentPositionRef.current) return;
          try {
            const res = await academy.heartbeat(lesson.id, position, credit);
            sentPositionRef.current = position;
            setWatched(res.watched_s);
            if (res.completed) setCompleted(true);
          } catch {
            creditRef.current.giveBack(credit); // kept for the next beat
            return;
          }
          if (creditRef.current.waiting < MAX_BEAT_CREDIT_S) return;
        }
      } finally {
        videoBeatBusy.current = false;
      }
      return;
    }
    // Decks report the furthest slide as position; a zero-delta beat is
    // still worth sending there (it can carry the finish). Everything else
    // keeps the original time-based behavior.
    if (delta <= 0 && lesson.kind !== 'slides') return;
    const position =
      lesson.kind === 'slides'
        ? maxSlideRef.current
        : lesson.progress.position_s + delta;
    try {
      const res = await academy.heartbeat(lesson.id, position, Math.max(delta, 0));
      if (lesson.kind === 'video') setWatched(res.watched_s);
      if (res.completed) setCompleted(true);
    } catch {
      /* a dropped beat is not worth interrupting the lesson for */
    }
  }, [lesson]);

  const onSlideViewed = useCallback(
    (slideNumber: number, isLast: boolean) => {
      if (slideNumber > maxSlideRef.current) {
        maxSlideRef.current = slideNumber;
        // Reaching the end shouldn't wait for the next 15s heartbeat.
        if (isLast) void beat();
      }
    },
    [beat]
  );

  // A lesson with nothing to time (a lab, a handout, a calculator, a link out
  // to a quiz app) is complete once it has been opened: that is the server's
  // rule. Report the opening at once. Waiting for the first 15-second tick
  // lost it, because the usual visit is to launch the tool in a new tab
  // within seconds, which hides this one and stops the ticks.
  useEffect(() => {
    if (!lesson || lesson.is_preview || lesson.progress.completed) return;
    const nothingToTime =
      lesson.duration_s <= 0 &&
      lesson.kind !== 'video' &&
      !(lesson.kind === 'slides' && lesson.slides.length > 0);
    if (!nothingToTime) return;
    let cancelled = false;
    academy
      .heartbeat(lesson.id, lesson.progress.position_s, 1)
      .then((res) => {
        if (!cancelled && res.completed) setCompleted(true);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [lesson]);

  useEffect(() => {
    if (!lesson) return;
    lastBeat.current = Date.now();
    // The recording reaching its end reports at once: the last stretch
    // should not wait for the next tick to mark the lecture complete.
    endedRef.current = () => void beat();
    const timer = window.setInterval(() => {
      // Played video counts wherever the tab is (it is real playback);
      // clock time only while the tab is in front of the learner.
      const played = lesson.kind === 'video' && creditRef.current.live;
      if (played || document.visibilityState === 'visible') beat();
      else lastBeat.current = Date.now();
    }, HEARTBEAT_MS);
    return () => {
      window.clearInterval(timer);
      endedRef.current = null;
      // Leaving the lecture: report what was played since the last tick.
      if (lesson.kind === 'video' && creditRef.current.live) void beat();
    };
  }, [lesson, beat]);

  if (loading) {
    return (
      <div className="pt-40 pb-32 text-center">
        <span className="font-mono text-sm uppercase tracking-widest text-cyan-400 animate-pulse">
          Loading lesson…
        </span>
      </div>
    );
  }

  if (error || !lesson) {
    return (
      <div className="pt-40 pb-32 container-site max-w-lg text-center">
        <div className="card p-8">
          <h1 className="text-xl font-bold mb-3">
            {gate ? 'Finish the previous section first' : "This lesson isn't available"}
          </h1>
          <p className="text-slate-300 mb-6">{error}</p>
          {gate?.needs === 'quiz' ? (
            <div className="flex flex-wrap gap-3 justify-center">
              <Link
                to={`/learn/quiz/${gate.blocking_module_id}/formative`}
                className="btn-primary"
              >
                Take the {gate.blocking_module_code} evaluation
              </Link>
              <Link to="/learn" className="btn-secondary">
                Back to your course
              </Link>
            </div>
          ) : (
            <Link to="/learn" className="btn-secondary">
              Back to your course
            </Link>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="relative pt-28 pb-20">
      <div className="absolute inset-0 -z-10 bg-hero-radial" />
      {/* Decks get more room — the slide is the content. */}
      <div
        className={`container-site ${
          lesson.kind === 'slides' && lesson.slides.length > 0
            ? 'max-w-6xl'
            : 'max-w-4xl'
        }`}
      >
        <Link
          to={lesson.module.product_code ? `/learn/${lesson.module.product_code}` : '/learn'}
          className="btn-ghost mb-6"
        >
          <ArrowLeft className="w-4 h-4" aria-hidden="true" />
          {lesson.module.code}: {lesson.module.title}
        </Link>

        <h1 className="text-2xl md:text-3xl font-bold tracking-tight mb-6">{lesson.title}</h1>

        {lesson.kind === 'video' && (
          <div className="relative rounded-xl overflow-hidden border border-slate-800 bg-black aspect-video mb-6">
            {lesson.playback ? (
              <>
                <iframe
                  ref={videoFrame}
                  src={lesson.playback.iframe}
                  title={lesson.title}
                  allow="accelerometer; gyroscope; encrypted-media; picture-in-picture;"
                  allowFullScreen
                  className="w-full h-full"
                />
                <Watermark text={lesson.watermark} />
              </>
            ) : (
              <div className="w-full h-full grid place-items-center text-center px-6">
                <div>
                  <p className="text-slate-300 font-medium">This recording is being prepared.</p>
                  <p className="text-sm text-slate-500 mt-2">
                    The lecture will appear here as soon as it finishes processing.
                  </p>
                </div>
              </div>
            )}
          </div>
        )}

        {lesson.kind === 'video' && lesson.playback && lesson.chapters.length > 0 && (
          <ChapterList
            chapters={lesson.chapters}
            current={playhead}
            onSeek={seek}
          />
        )}

        {lesson.kind === 'slides' &&
          (lesson.slides.length > 0 ? (
            <SlideViewer lesson={lesson} onSlideViewed={onSlideViewed} />
          ) : (
            <div className="card p-6 mb-6 relative overflow-hidden">
              <Watermark text={lesson.watermark} />
              <p className="text-slate-300 leading-relaxed">
                The deck for this session is being prepared and will appear here
                shortly.
              </p>
              {lesson.asset_path && !lesson.asset_path.startsWith('blob:') && (
                <a
                  href={lesson.asset_path}
                  className="btn-secondary mt-4"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Open <ExternalLink className="w-4 h-4" aria-hidden="true" />
                </a>
              )}
            </div>
          ))}

        {lesson.kind === 'calculator' && (
          <div className="card p-6 mb-6 relative overflow-hidden">
            <Watermark text={lesson.watermark} />
            <p className="text-slate-300 leading-relaxed">
              The design spreadsheet for this session.
            </p>
            {lesson.asset_path && (
              <a
                href={
                  lesson.asset_path.startsWith('blob:')
                    ? lessonAssetUrl(lesson.id)
                    : lesson.asset_path
                }
                className="btn-secondary mt-4"
                target="_blank"
                rel="noopener noreferrer"
              >
                Open <ExternalLink className="w-4 h-4" aria-hidden="true" />
              </a>
            )}
          </div>
        )}

        {lesson.kind === 'reading' && lesson.asset_path && (
          <div className="card p-6 mb-6 relative overflow-hidden">
            <Watermark text={lesson.watermark} />
            <p className="text-slate-300 leading-relaxed">
              The handout for this section downloads as a document you can keep
              and annotate. It is generic course material, licensed to your
              account for training use only.
            </p>
            <a
              href={
                lesson.asset_path.startsWith('blob:')
                  ? lessonAssetUrl(lesson.id)
                  : lesson.asset_path
              }
              className="btn-secondary mt-4"
              target="_blank"
              rel="noopener noreferrer"
            >
              Download the handout <ExternalLink className="w-4 h-4" aria-hidden="true" />
            </a>
          </div>
        )}

        {lesson.kind === 'lab' && lesson.asset_path && (
          <div className="card p-6 mb-6">
            <p className="text-slate-300 leading-relaxed mb-2">
              This interactive tool runs in its own window so it has room to work.
            </p>
            <p className="text-xs text-slate-500 mb-4">
              Training simulation only: generic behavior, not any specific
              engine. Never apply values from it to real equipment. Your access
              is personal and watermarked with your account email. The
              simulation itself runs on our servers and your browser shows the
              results, so it works only from this site while you are signed in;
              a saved copy will not start, and each launch stays valid for 24
              hours, so simply launch it again when you come back.
            </p>
            <a
              href={
                lesson.asset_path.startsWith('blob:')
                  ? lessonAssetUrl(lesson.id)
                  : lesson.asset_path
              }
              target="_blank"
              rel="noopener noreferrer"
              className="btn-primary"
            >
              Launch the tool <ExternalLink className="w-4 h-4" aria-hidden="true" />
            </a>
          </div>
        )}

        {lesson.kind === 'quiz' && lesson.asset_path && (
          <div className="card p-6 mb-6">
            <p className="text-slate-300 leading-relaxed mb-4">
              The interactive assessment for this module opens in a new tab. Your
              account carries across, with no separate sign-in.
            </p>
            <a
              href={lesson.asset_path}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-primary"
            >
              Open the assessment <ExternalLink className="w-4 h-4" aria-hidden="true" />
            </a>
          </div>
        )}

        {lesson.body && (
          <div className="prose-dark card p-6 mb-6">
            <p className="whitespace-pre-wrap">{lesson.body}</p>
          </div>
        )}

        <div className="flex items-center justify-between gap-4 pt-4 border-t border-slate-800">
          <div className="text-sm">
            {completed ? (
              <span className="inline-flex items-center gap-2 text-cyan-400">
                <Check className="w-4 h-4" aria-hidden="true" /> Complete
              </span>
            ) : lesson.kind === 'video' && lesson.progress.needed_s ? (
              <span className="text-slate-500">
                {lectureLeft(lesson.progress.needed_s, watched)}
              </span>
            ) : (
              <span className="text-slate-500">Progress saves as you go</span>
            )}
          </div>
          <div className="flex gap-3">
            {lesson.prev_lesson_id && (
              <Link to={`/learn/lesson/${lesson.prev_lesson_id}`} className="btn-secondary">
                <ArrowLeft className="w-4 h-4" aria-hidden="true" /> Previous
              </Link>
            )}
            {lesson.next_lesson_id && (
              <Link to={`/learn/lesson/${lesson.next_lesson_id}`} className="btn-primary">
                Next <ArrowRight className="w-4 h-4" aria-hidden="true" />
              </Link>
            )}
          </div>
        </div>

        <p className="mt-8 text-xs text-slate-600 flex items-center gap-2">
          <Download className="w-3.5 h-3.5" aria-hidden="true" />
          {lesson.kind === 'calculator' || (lesson.kind === 'reading' && lesson.asset_path)
            ? 'This file is yours to download and keep. It is'
            : 'Course materials are view-only and are not downloadable. This copy is'}{' '}
          registered to {lesson.watermark || 'your account'} for training use
          only, never for operation of real equipment.
        </p>
      </div>
    </div>
  );
};

export default Lesson;
