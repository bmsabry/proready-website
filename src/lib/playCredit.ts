/* Credit for a lecture video: seconds of the recording actually played.
 *
 * Until 2026-11-30 a video lesson earned credit for clock time with the page
 * open, so a learner who watched at 1.25x or 1.5x reached the end of the
 * lecture well short of the 92% the server asks for, and a paused video kept
 * earning. A learner finished GT-03 (90.8 min) and was still locked out of
 * the next module.
 *
 * Now the player's own playhead decides: every forward step it takes while
 * playing counts, at whatever speed. A jump (seeking, a chapter click, the
 * player reloading at an offset) counts nothing, and neither does going back,
 * so skipping ahead cannot finish a lecture. Credit builds up here and is
 * handed to the heartbeat in whole seconds, at most one beat's allowance at a
 * time; the rest waits for the next beat. */

/* The largest playhead step treated as playback rather than a jump. The
 * player reports about four times a second; in a background tab the reports
 * can slow to about one a second, which at 2x speed is a 2 s step. */
export const MAX_PLAY_STEP_S = 5;

export class PlayCredit {
  private last: number | null = null;
  private pending = 0;
  /* True once the player has reported its playhead at least once. */
  seen = false;
  /* True once the player's script is connected and listening. From then on
   * only playback counts: a page left open with the video stopped earns
   * nothing. Without it (the script blocked by a proxy or an ad blocker)
   * the page falls back to counting time with the lecture in front of the
   * learner, as before. */
  attached = false;

  /* Is the player reporting (or about to report) what it plays? */
  get live(): boolean {
    return this.seen || this.attached;
  }

  /* A playhead reading from the player, in seconds of the recording. */
  tick(t: number): void {
    if (!Number.isFinite(t)) return;
    this.seen = true;
    const last = this.last;
    this.last = t;
    if (last === null) return;
    const step = t - last;
    if (step > 0 && step <= MAX_PLAY_STEP_S) this.pending += step;
  }

  /* The playhead moved by a jump, or the player was replaced: the next
   * reading starts a fresh run instead of being measured from this one. */
  jump(): void {
    this.last = null;
  }

  /* Whole seconds ready to report, at most `max`; the rest stays here. */
  take(max: number): number {
    const n = Math.max(0, Math.min(Math.floor(this.pending), max));
    this.pending -= n;
    return n;
  }

  /* Put back credit a heartbeat could not deliver. */
  giveBack(n: number): void {
    if (n > 0) this.pending += n;
  }

  /* Seconds waiting to be reported. */
  get waiting(): number {
    return this.pending;
  }
}
