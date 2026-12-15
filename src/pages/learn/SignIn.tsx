import React, { useEffect, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight, CheckCircle2, Mail } from 'lucide-react';
import { usePageMeta } from '../../lib/meta';
import { academy, ApiError } from '../../lib/academyApi';

/* Passwordless sign-in.
 *
 * Two jobs in one page. With `?token=...` it offers a button that exchanges
 * the magic link for a session and redirects. Without one it collects an
 * email and asks the API to send a link — and always reports success, because
 * the API deliberately cannot tell us whether the address exists and we must
 * not leak it either.
 *
 * The button is not decoration. Corporate mail security (Microsoft Defender
 * Safe Links and the like) opens every link in an incoming email inside a
 * sandbox that runs the page's JavaScript — production logs show a Microsoft
 * address exchanging a learner's one-time token 20–30 seconds after the mail
 * was sent, so by the time the learner clicked, the link was already used
 * and they were sent round again. A scanner loads pages; it does not press
 * buttons. So the token is only spent on a click. */

const SignIn: React.FC = () => {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const token = params.get('token');
  // ?reason=password: someone locked out of the GT-05 … GT-15 module apps.
  // Same passwordless sign-in, but the copy says why they are here and the
  // link lands them on the course page with the change-password form open.
  const resetting = params.get('reason') === 'password';
  // ?next=/learn/...: where a signed-out deep link (e.g. the certificate
  // email's "Book my examination" button) wanted to go. Only learn-area
  // paths are honoured, so the parameter cannot send anyone off-site.
  const rawNext = params.get('next') || '';
  const nextPath = /^\/learn(\/|\?|$)/.test(rawNext) ? rawNext : '';

  const [email, setEmail] = useState('');
  const [state, setState] = useState<'idle' | 'sending' | 'sent' | 'error'>('idle');
  const [error, setError] = useState('');
  const [verifying, setVerifying] = useState(false);
  // A link that failed is shown as a message above the email form; the
  // token is dropped so a retry means "send me a fresh one".
  const [tokenSpent, setTokenSpent] = useState(false);

  usePageMeta('Sign in', 'Sign in to your ProReadyEngineer courses.', {
    noindex: true,
  });

  // Someone already signed in who follows a "Sign in" link belongs in their
  // courses, not at the email form.
  useEffect(() => {
    if (token) return;
    let cancelled = false;
    academy
      .me()
      .then((me) => {
        if (!cancelled && me.signed_in) navigate(nextPath || '/learn', { replace: true });
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [token, navigate, nextPath]);

  // Only ever called from the button: the token must not be spent by a page
  // load (see the note at the top of the file).
  const finishSignIn = async () => {
    if (!token) return;
    setVerifying(true);
    setError('');
    try {
      const res = await academy.verify(token);
      const safeNext =
        res.next_path && /^\/learn(\/|\?|$)/.test(res.next_path)
          ? res.next_path
          : '/learn';
      navigate(safeNext, { replace: true });
    } catch (err) {
      // A link opened twice (mail app preview, then "open in browser";
      // a re-tap) is used up on the second load — but if the first load
      // already signed this browser in, that is not an error the person
      // needs to see. Production logs show exactly this pattern.
      try {
        const me = await academy.me();
        if (me.signed_in) {
          navigate('/learn', { replace: true });
          return;
        }
      } catch {
        /* not signed in — fall through to the message */
      }
      setVerifying(false);
      setTokenSpent(true);
      setError(
        err instanceof ApiError
          ? err.message
          : 'That sign-in link could not be used.'
      );
    }
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setState('sending');
    setError('');
    try {
      await academy.requestLink(
        email.trim(),
        resetting ? '/learn?password=1' : nextPath || '/learn'
      );
      setState('sent');
    } catch (err) {
      setState('error');
      setError(err instanceof ApiError ? err.message : 'Something went wrong.');
    }
  };

  return (
    <div className="relative min-h-screen pt-32 pb-20">
      <div className="hero-backdrop" />
      <div className="absolute inset-0 -z-10 bg-hero-radial" />
      <div className="container-site max-w-md">
        <div className="card p-8">
          {verifying ? (
            <div className="text-center py-6">
              <div className="animate-pulse text-cyan-400 font-mono text-sm uppercase tracking-widest">
                Signing you in…
              </div>
            </div>
          ) : token && !tokenSpent ? (
            <div className="text-center">
              <CheckCircle2 className="w-10 h-10 text-cyan-400 mx-auto mb-4" aria-hidden="true" />
              <h1 className="text-2xl font-bold mb-3">You're almost in</h1>
              <p className="text-slate-300 leading-relaxed">
                Press the button to finish signing in. Each link works once.
              </p>
              <button
                type="button"
                onClick={finishSignIn}
                className="btn-primary w-full mt-6"
              >
                Continue to my courses
                <ArrowRight className="w-4 h-4" aria-hidden="true" />
              </button>
            </div>
          ) : state === 'sent' ? (
            <div className="text-center">
              <CheckCircle2 className="w-10 h-10 text-cyan-400 mx-auto mb-4" aria-hidden="true" />
              <h1 className="text-2xl font-bold mb-3">Check your email</h1>
              <p className="text-slate-300 leading-relaxed">
                If <strong className="text-white">{email}</strong> has access to a
                course, a sign-in link is on its way. It works once and expires in
                30 minutes.
                {resetting && (
                  <>
                    {' '}
                    Open it and your course page will ask for the new password for
                    the interactive modules.
                  </>
                )}
              </p>
              {/* Asking again does not help when the mailbox itself refuses
                  mail: a learner whose Gmail was full asked for 12 links in
                  two days (2026-11-22). Say what to do instead. Worded for
                  everyone, so it reveals nothing about whether the address
                  has an account. */}
              <div className="mt-6 text-left text-sm text-slate-400 leading-relaxed border-t border-slate-800 pt-4">
                <p className="font-semibold text-slate-300 mb-2">Nothing after 5 minutes?</p>
                <ul className="list-disc pl-5 space-y-1">
                  <li>Look in Spam, Promotions and Updates.</li>
                  <li>
                    If your mailbox is full (Gmail warns when storage runs out),
                    no email can reach you until you free some space.
                  </li>
                  <li>
                    Asking for more links won't help while the mailbox refuses
                    mail. Instead,{' '}
                    <Link to="/contact" className="text-cyan-400 hover:text-cyan-300">
                      contact us
                    </Link>{' '}
                    with your phone or WhatsApp number and we'll send you a
                    sign-in link that way.
                  </li>
                </ul>
              </div>
              <button
                type="button"
                onClick={() => setState('idle')}
                className="btn-ghost mt-6 mx-auto"
              >
                Use a different address
              </button>
            </div>
          ) : (
            <>
              <span className="eyebrow mb-5">
                {resetting ? 'Password reset' : 'Learner sign-in'}
              </span>
              <h1 className="text-2xl font-bold mt-3 mb-2">
                {resetting ? 'Set a new password for the interactive modules' : 'Welcome back'}
              </h1>
              {resetting ? (
                <p className="text-slate-300 mb-6 leading-relaxed">
                  The GT-05 to GT-15 interactive modules ask for an email and a
                  password. You don't need the old one: enter the email you
                  purchased with, open the one-time link we send, and your course
                  page will offer to save a new password. The old one stops
                  working the moment you do.
                </p>
              ) : (
                <p className="text-slate-300 mb-6 leading-relaxed">
                  Enter the email you registered or purchased with. We'll send a
                  sign-in link; there's no password to remember. Inside you will
                  find every course you have access to, your progress, and your
                  certificates.
                </p>
              )}

              {error && (
                <p className="mb-4 text-sm text-amber-300" role="alert">
                  {error}
                </p>
              )}

              <form onSubmit={submit}>
                <label htmlFor="email" className="block text-xs font-mono uppercase tracking-widest text-slate-400 mb-2">
                  Email address
                </label>
                <div className="relative">
                  <Mail
                    className="w-4 h-4 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2"
                    aria-hidden="true"
                  />
                  <input
                    id="email"
                    type="email"
                    required
                    autoComplete="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="you@company.com"
                    className="w-full pl-9 pr-3 py-3 rounded-lg bg-slate-900/80 border border-slate-700 text-white placeholder-slate-500 focus:border-cyan-500 focus:outline-none focus:ring-1 focus:ring-cyan-500"
                  />
                </div>
                <button
                  type="submit"
                  disabled={state === 'sending' || !email.trim()}
                  className="btn-primary w-full mt-5 disabled:opacity-60 disabled:cursor-not-allowed"
                >
                  {state === 'sending' ? 'Sending…' : 'Email me a sign-in link'}
                  {state !== 'sending' && <ArrowRight className="w-4 h-4" aria-hidden="true" />}
                </button>
              </form>

              {!resetting && (
                <p className="mt-6 text-sm text-slate-400">
                  Forgot the password for the GT-05 to GT-15 interactive modules?{' '}
                  <Link to="/learn/signin?reason=password" className="text-cyan-400 hover:text-cyan-300">
                    Reset it here
                  </Link>{' '}
                  — sign in by email link and choose a new one on your course page.
                </p>
              )}
              <p className="mt-3 text-sm text-slate-400">
                Don't have a course yet?{' '}
                <Link to="/training/micro-gas-turbine-design" className="text-cyan-400 hover:text-cyan-300">
                  See what's available
                </Link>
                .
              </p>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

export default SignIn;
