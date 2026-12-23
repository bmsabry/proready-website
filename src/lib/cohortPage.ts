/* Which public page a live cohort's course code belongs to.
 *
 * A course code is the course's name plus the cohort's year and month, such as
 * micro-gas-turbine-design-2027-05. Payment links and emails carry the code;
 * the page itself has a permanent address. Returns null for anything that is
 * not a cohort of a course with a page of its own. */
const LIVE_COURSE_PAGES = new Map<string, string>([
  ['gas-turbine-emissions-mapping', '/training/gas-turbine-emissions-mapping'],
  ['micro-gas-turbine-design', '/training/micro-gas-turbine-design-live'],
]);

export function cohortPage(code: string): string | null {
  const m = /^([a-z0-9-]+)-\d{4}-\d{2}$/.exec(code.trim().toLowerCase());
  return (m && LIVE_COURSE_PAGES.get(m[1])) ?? null;
}
