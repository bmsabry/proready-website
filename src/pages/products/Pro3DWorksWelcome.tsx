import React, { useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  AlertCircle,
  Check,
  CheckCircle2,
  Copy,
  Download,
  ExternalLink,
  KeyRound,
  RefreshCw,
} from 'lucide-react';
import { API_BASE } from '../../lib/academyApi';
import { apiErrorMessage } from '../../lib/apiError';
import { usePageMeta } from '../../lib/meta';
import highlightsData from '../../data/pro3dworks-highlights.json';

type CheckoutLookup = {
  paid?: boolean;
  status?: string;
  license_key?: string | null;
  license_key_masked?: boolean;
  plan?: string;
  plan_label?: string;
  email?: string;
  max_seats?: number;
  amount_cents?: number;
  currency?: string;
};

type PollState = 'polling' | 'ready' | 'timeout' | 'inactive' | 'unconfigured';

export default function Pro3DWorksWelcome() {
  usePageMeta(
    'Your Pro3DWorks License Key',
    'Complete activation of your Pro3DWorks desktop license key.',
    { noindex: true },
  );

  const [params] = useSearchParams();
  const sessionId = params.get('session_id') ?? '';

  const [data, setData] = useState<CheckoutLookup | null>(null);
  const [pollState, setPollState] = useState<PollState>(() =>
    !API_BASE ? 'unconfigured' : 'polling',
  );
  const [pollNonce, setPollNonce] = useState(0);
  const [error, setError] = useState('');
  const [copied, setCopied] = useState(false);
  const [portalBusy, setPortalBusy] = useState(false);
  const [portalError, setPortalError] = useState('');
  const [portalNotice, setPortalNotice] = useState('');
  const copyTimerRef = useRef<number | null>(null);
  const isKeyMasked = Boolean(data?.license_key_masked);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!sessionId) return;
    if (!API_BASE) {
      setPollState('unconfigured');
      setError(
        'Online checkout verification is not configured in this preview build. Check your email inbox for your license key or contact support.',
      );
      return;
    }

    const controller = new AbortController();
    let cancelled = false;
    let pollTimer: number | null = null;
    let attempt = 0;
    // Whether the licensing server answered at least once, and whether it
    // asked us to slow down: these decide what the page may honestly say
    // when no key has appeared.
    let answered = false;
    let rateLimited = false;

    setPollState('polling');
    setError('');

    async function poll() {
      while (!cancelled && attempt < 12) {
        attempt++;
        try {
          const res = await fetch(
            `${API_BASE}/api/software/checkout/${encodeURIComponent(sessionId)}`,
            { cache: 'no-store', signal: controller.signal },
          );
          if (res.status === 429) {
            rateLimited = true;
            break;
          }
          if (res.ok) {
            answered = true;
            const json = (await res.json()) as CheckoutLookup;
            if (cancelled) return;
            setData(json);
            const isPaid = Boolean(
              (json.paid === true || json.status === 'active') && json.license_key,
            );
            if (isPaid) {
              setPollState('ready');
              return;
            }
            if (json.status && json.status !== 'pending') {
              setPollState('inactive');
              setError(
                json.status === 'revoked'
                  ? 'This license has been revoked and cannot be activated. Contact support if you need help.'
                  : `Checkout status is "${json.status}" and no active license key is available.`,
              );
              return;
            }
          }
        } catch {
          if (cancelled || controller.signal.aborted) return;
          // retry transiently while webhook commits
        }
        if (cancelled || attempt >= 12) break;
        await new Promise<void>((resolve) => {
          pollTimer = window.setTimeout(() => {
            pollTimer = null;
            resolve();
          }, 1500);
        });
      }
      if (!cancelled) {
        setPollState('timeout');
        setError(
          rateLimited
            ? 'Too many checks in a short time. Wait a few minutes, then click Retry. Your license key is also sent to your email.'
            : answered
              ? 'We have not received a completed payment for this checkout link yet. If you just paid, your key usually arrives by email within a few minutes, so check your inbox and spam folder, or click Retry. If you did not finish checkout, nothing was charged.'
              : 'We could not reach the licensing server. If you paid, your key is also sent to you by email. Click Retry in a minute.',
        );
      }
    }

    void poll();
    return () => {
      cancelled = true;
      controller.abort();
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
    };
  }, [sessionId, pollNonce]);

  async function copyKey() {
    if (!data?.license_key || data.license_key_masked) return;
    try {
      await navigator.clipboard.writeText(data.license_key);
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      setCopied(true);
      copyTimerRef.current = window.setTimeout(() => {
        setCopied(false);
        copyTimerRef.current = null;
      }, 2500);
    } catch {
      setCopied(false);
    }
  }

  async function openPortal() {
    if (!API_BASE) return;
    const masked = Boolean(data?.license_key_masked);
    if (masked && !data?.email) return;
    if (!masked && !data?.license_key) return;
    setPortalError('');
    setPortalNotice('');
    setPortalBusy(true);
    try {
      const payload = masked ? { email: data?.email } : { license_key: data?.license_key };
      const res = await fetch(`${API_BASE}/api/software/billing-portal`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          apiErrorMessage(json, `Could not open Customer Billing Portal (${res.status}).`),
        );
      }
      setPortalNotice(
        String(
          json.message ||
            'We sent your secure Customer Billing Portal link to your purchase email inbox.',
        ),
      );
    } catch (err) {
      setPortalError(
        err instanceof Error
          ? err.message
          : 'Could not reach Customer Billing Portal. Please try again.',
      );
    } finally {
      setPortalBusy(false);
    }
  }

  return (
    <div className="bg-slate-950 text-slate-50 min-h-screen pt-28 pb-20">
      <div className="container-site max-w-3xl">
        <div className="card p-7 sm:p-10 bg-slate-900/80 border-slate-800">
          {!sessionId ? (
            <div className="text-center">
              <KeyRound className="w-10 h-10 text-cyan-400 mx-auto mb-3" />
              <h1 className="text-2xl font-bold text-white mb-2">
                Pro3DWorks License Activation
              </h1>
              <p className="text-slate-300 text-sm mb-6">
                No checkout session ID was found in the URL. Check your receipt email for your{' '}
                <code className="text-cyan-300">P3DW-…</code> license key or open the Customer Billing Portal on the product page.
              </p>
              <Link to="/products/pro3dworks#pricing" className="btn-primary text-sm">
                Return to Pro3DWorks
              </Link>
            </div>
          ) : (data?.paid === true || data?.status === 'active') && data?.license_key ? (
            <div>
              <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-xs font-mono mb-4">
                <CheckCircle2 className="w-4 h-4" /> Payment Confirmed · Key Issued
              </div>
              <h1 className="font-display text-3xl sm:text-4xl font-bold text-white mb-2">
                Thank you for purchasing Pro3DWorks v3!
              </h1>
              <p className="text-slate-300 text-sm sm:text-base mb-6">
                Plan: <strong className="text-white">{data.plan_label || data.plan}</strong> · Up to{' '}
                <strong className="text-cyan-300">{data.max_seats ?? 3} workstations</strong>
                {data.email ? (
                  <>
                    {' '}
                    · Emailed copy sent to <strong className="text-white">{data.email}</strong>
                  </>
                ) : null}
              </p>

              {/* License Key Card */}
              <div className="rounded-xl bg-slate-950 border border-cyan-500/40 p-5 mb-6">
                <div className="text-xs uppercase tracking-wider text-slate-400 mb-2">
                  Your Pro3DWorks License Key
                </div>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <code
                    className={`text-base sm:text-2xl font-mono font-bold text-cyan-300 tracking-wide whitespace-nowrap ${isKeyMasked ? '' : 'select-all'}`}
                  >
                    {data.license_key}
                  </code>
                  {!isKeyMasked && (
                    <button
                      type="button"
                      onClick={() => void copyKey()}
                      className="btn-primary text-sm py-2 px-4"
                    >
                      {copied ? <Check className="w-4 h-4" /> : <Copy className="w-4 h-4" />}
                      {copied ? 'Copied!' : 'Copy Key'}
                    </button>
                  )}
                </div>
                {isKeyMasked && (
                  <p className="mt-3 text-xs text-amber-300/90">
                    For your security, the full license key is hidden from this checkout page 60 minutes after purchase. Check your receipt email
                    {data.email ? (
                      <>
                        {' '}
                        (<strong className="text-white">{data.email}</strong>)
                      </>
                    ) : null}{' '}
                    for your full key.
                  </p>
                )}
              </div>

              {/* Activation Steps */}
              <div className="rounded-xl bg-slate-950/60 border border-slate-800 p-5 mb-6 space-y-3 text-sm text-slate-200">
                <h2 className="font-bold text-white">Activate in 30 seconds:</h2>
                <ol className="list-decimal list-inside space-y-1.5 text-slate-300">
                  <li>Download &amp; install Pro3DWorks v{highlightsData.version} on Windows x64 if not already installed.</li>
                  <li>Open Pro3DWorks and click the License pill (top right) or <strong>Help → License, 15-Day Trial &amp; Billing…</strong>.</li>
                  {isKeyMasked ? (
                    <li>Paste the full license key from your receipt email and click <strong>Activate Key</strong>.</li>
                  ) : (
                    <li>Paste your <code className="text-cyan-300">{data.license_key}</code> key and click <strong>Activate Key</strong>.</li>
                  )}
                </ol>
              </div>

              <div className="flex flex-wrap gap-3">
                <a href="/download/pro3dworks-installer" rel="nofollow" className="btn-primary text-sm">
                  <Download className="w-4 h-4" /> Download Windows Installer (.exe)
                </a>
                {isKeyMasked && !data.email ? (
                  <Link to="/products/pro3dworks#manage-license" className="btn-secondary text-sm">
                    <ExternalLink className="w-4 h-4 text-cyan-400" />
                    Manage Billing &amp; Invoices
                  </Link>
                ) : (
                  <button
                    type="button"
                    disabled={portalBusy}
                    onClick={() => void openPortal()}
                    className="btn-secondary text-sm disabled:opacity-60"
                  >
                    <ExternalLink className="w-4 h-4 text-cyan-400" />
                    {portalBusy ? 'Sending Link…' : 'Email My Billing Portal Link'}
                  </button>
                )}
                <Link to="/products/pro3dworks" className="btn-ghost text-sm px-3">
                  Product Overview →
                </Link>
              </div>
              {portalNotice && (
                <p className="mt-4 text-sm text-emerald-300" role="status">
                  {portalNotice}
                </p>
              )}
              {portalError && (
                <p className="mt-4 text-sm text-red-300" role="alert">
                  {portalError}
                </p>
              )}
            </div>
          ) : pollState === 'polling' ? (
            <div className="text-center py-6">
              <RefreshCw className="w-8 h-8 text-cyan-400 animate-spin mx-auto mb-3" />
              <h1 className="text-2xl font-bold text-white mb-2">
                Confirming Stripe payment &amp; issuing your key…
              </h1>
              <p className="text-slate-300 text-sm max-w-md mx-auto">
                Hold on a moment while Stripe notifies our licensing server and generates your Ed25519 license key.
              </p>
            </div>
          ) : (
            <div className="text-center py-6">
              <AlertCircle className="w-8 h-8 text-amber-400 mx-auto mb-3" />
              <h1 className="text-2xl font-bold text-white mb-2">
                {pollState === 'inactive'
                  ? 'License Not Active'
                  : pollState === 'unconfigured'
                    ? 'Checkout Verification Unavailable'
                    : 'No Key to Show Yet'}
              </h1>
              <p className="text-slate-300 text-sm max-w-md mx-auto" role="status">
                {error ||
                  'We could not confirm your license key yet. Retry below or check your email inbox.'}
              </p>
              <div className="mt-5 flex flex-wrap items-center justify-center gap-3">
                <button
                  type="button"
                  onClick={() => setPollNonce((n) => n + 1)}
                  className="btn-primary text-sm"
                >
                  <RefreshCw className="w-4 h-4" /> Retry
                </button>
                <Link to="/products/pro3dworks#manage-license" className="btn-secondary text-sm">
                  Customer Billing Portal
                </Link>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
