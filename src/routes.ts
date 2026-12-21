/**
 * Public routes that get prerendered to static HTML at build time and
 * listed in sitemap.xml. Admin routes are intentionally excluded.
 * Bump `lastmod` when a page's content meaningfully changes.
 */
import { CONSULT_PUBLIC, PROFILE_PUBLIC } from './lib/features';

export type RouteEntry = {
  path: string;
  lastmod: string;
  priority?: number;
  changefreq?: 'weekly' | 'monthly' | 'yearly';
  /** false: still prerendered (works by direct URL) but left out of sitemap.xml. */
  sitemap?: boolean;
};

const M = '2026-06-10'; // site-wide template update

export const PRERENDER_ROUTES: RouteEntry[] = [
  { path: '/', lastmod: '2026-12-20', priority: 1.0 },
  { path: '/services', lastmod: M, priority: 0.9 },
  { path: '/products', lastmod: '2026-12-21', priority: 0.9, changefreq: 'weekly' },
  { path: '/products/pro3dworks', lastmod: '2026-12-21', priority: 0.95, changefreq: 'weekly' },
  { path: '/services/gas-turbine-combustion', lastmod: M, priority: 0.9 },
  { path: '/services/industrial-ai', lastmod: M, priority: 0.9 },
  { path: '/services/test-cell-design', lastmod: M, priority: 0.9 },
  { path: '/training', lastmod: '2026-12-20', priority: 0.8, changefreq: 'weekly' },
  { path: '/training/gas-turbine-emissions-mapping', lastmod: '2026-12-20', priority: 0.8, changefreq: 'weekly' },
  { path: '/training/micro-gas-turbine-design', lastmod: '2026-12-20', priority: 0.9, changefreq: 'weekly' },
  { path: '/training/micro-gas-turbine-design-live', lastmod: '2026-12-20', priority: 0.9, changefreq: 'weekly' },
  { path: '/insights', lastmod: M, priority: 0.8 },
  { path: '/case-studies', lastmod: M, priority: 0.8 },
  { path: '/testimonials', lastmod: M, priority: 0.7 },
  { path: '/contact', lastmod: M, priority: 0.7 },
  { path: '/consult', lastmod: '2026-11-09', priority: 0.9, changefreq: 'weekly', sitemap: CONSULT_PUBLIC },
  { path: '/about/bassam-abdelnabi', lastmod: '2026-11-10', priority: 0.8, sitemap: PROFILE_PUBLIC },
  { path: '/case-studies/optimizing-test-cell-assembly', lastmod: M },
  { path: '/case-studies/enhancing-test-execution-cost-efficiency', lastmod: M },
  { path: '/case-studies/multichannel-emissions-sampling', lastmod: M },
  { path: '/case-studies/extending-emissions-probe-durability', lastmod: M },
  { path: '/case-studies/dual-mode-liquid-fuel-pumping-system', lastmod: M },
  { path: '/case-studies/improving-gaseous-fuel-supply-system-response', lastmod: M },
  { path: '/case-studies/oil-filtration-and-particle-removal', lastmod: M },
  { path: '/case-studies/test-asset-protection-logic', lastmod: M },
  { path: '/case-studies/new-highperformance-data-acquisition-system', lastmod: M },
  { path: '/case-studies/reinstatement-of-polypropylene-plant-high-pressure-blow-down-vessel', lastmod: M },
  { path: '/case-studies/recovery-reactor-feed-cooler-heat-exchanger', lastmod: M },
  { path: '/case-studies/case-study-fuel-supply-capability-expansion-specification-procurement-and-commissioning', lastmod: M },
  { path: '/insights/secondary-air-impact', lastmod: M },
  { path: '/insights/transitioning-dle-combustion-systems-to-100-hydrogen', lastmod: M },
  { path: '/insights/operational-modes-impact', lastmod: M },
  { path: '/insights/vortex-breakdown', lastmod: M },
  { path: '/insights/combustor-flow-evolution', lastmod: M },
  { path: '/insights/automated-combustor-design', lastmod: M },
  { path: '/insights/sac-dynamics', lastmod: M },
  { path: '/insights/sac-aerodynamics', lastmod: M },
];
