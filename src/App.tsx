import React, { Suspense, lazy } from 'react';
import { Routes, Route, Navigate, Outlet, useLocation, useParams } from 'react-router-dom';
import Navbar from './components/Navbar';
import Footer from './components/Footer';
import ScrollToTop from './components/ScrollToTop';
import PageErrorBoundary from './components/PageErrorBoundary';
import ChatMount from './components/chat/ChatMount';
import { CTABand } from './components/ui';
import { cohortPage } from './lib/cohortPage';
import Home from './pages/Home';

const Services = lazy(() => import('./pages/Services'));
const Products = lazy(() => import('./pages/Products'));
const Pro3DWorksProduct = lazy(() => import('./pages/products/Pro3DWorks'));
const Pro3DWorksWelcome = lazy(() => import('./pages/products/Pro3DWorksWelcome'));
const Training = lazy(() => import('./pages/Training'));
const Insights = lazy(() => import('./pages/Insights'));
const CaseStudies = lazy(() => import('./pages/CaseStudies'));
const Testimonials = lazy(() => import('./pages/Testimonials'));
const Contact = lazy(() => import('./pages/Contact'));
const AdminLogin = lazy(() => import('./pages/admin/AdminLogin'));
const AdminDashboard = lazy(() => import('./pages/admin/AdminDashboard'));
const GasTurbineEmissionsMapping = lazy(() => import('./pages/training/GasTurbineEmissionsMapping'));
const MicroGasTurbineDesign = lazy(() => import('./pages/training/MicroGasTurbineDesign'));
const MicroGasTurbineDesignLive = lazy(() => import('./pages/training/MicroGasTurbineDesignLive'));
// Learner portal — auth-gated, deliberately NOT in routes.ts so the
// prerenderer never tries to build these.
const LearnSignIn = lazy(() => import('./pages/learn/SignIn'));
const LearnDashboard = lazy(() => import('./pages/learn/Dashboard'));
const LearnLesson = lazy(() => import('./pages/learn/Lesson'));
const LearnQuiz = lazy(() => import('./pages/learn/Quiz'));
const LearnAdvancedExam = lazy(() => import('./pages/learn/AdvancedExam'));
const VerifyCredential = lazy(() => import('./pages/Verify'));
const Consult = lazy(() => import('./pages/Consult'));
// Client-only (token in the URL), like /verify: not in routes.ts.
const ConsultBooking = lazy(() => import('./pages/ConsultBookingPage'));
const ConsultFree = lazy(() => import('./pages/ConsultFreePage'));
const LearnWelcome = lazy(() => import('./pages/learn/Welcome'));
const LearnOffer = lazy(() => import('./pages/learn/Offer'));
const AboutBassamAbdelnabi = lazy(() => import('./pages/about/BassamAbdelnabi'));

const GasTurbineCombustionConsulting = lazy(() => import('./pages/services/GasTurbineCombustionConsulting'));
const IndustrialAIConsulting = lazy(() => import('./pages/services/IndustrialAIConsulting'));
const TestCellDesign = lazy(() => import('./pages/services/TestCellDesign'));
const NotFound = lazy(() => import('./pages/NotFound'));

const OptimizingTestCellAssembly = lazy(() => import('./pages/case-studies/OptimizingTestCellAssembly'));
const EnhancingTestExecutionCostEfficiency = lazy(() => import('./pages/case-studies/EnhancingTestExecutionCostEfficiency'));
const MultichannelEmissionsSampling = lazy(() => import('./pages/case-studies/MultichannelEmissionsSampling'));
const ExtendingEmissionsProbeDurability = lazy(() => import('./pages/case-studies/ExtendingEmissionsProbeDurability'));
const DualModeLiquidFuelPumpingSystem = lazy(() => import('./pages/case-studies/DualModeLiquidFuelPumpingSystem'));
const ImprovingGaseousFuelSupplySystemResponse = lazy(() => import('./pages/case-studies/ImprovingGaseousFuelSupplySystemResponse'));
const OilFiltrationParticleRemoval = lazy(() => import('./pages/case-studies/OilFiltrationParticleRemoval'));
const TestAssetProtectionLogic = lazy(() => import('./pages/case-studies/TestAssetProtectionLogic'));
const CaseStudyFuelSupplyCapabilityExpansion = lazy(() => import('./pages/case-studies/CaseStudyFuelSupplyCapabilityExpansionSpecificationProcurementAndCommissioning'));
const NewHighperformanceDataAcquisitionSystem = lazy(() => import('./pages/case-studies/NewHighperformanceDataAcquisitionSystem'));
const ReinstatementOfPolypropylenePlant = lazy(() => import('./pages/case-studies/ReinstatementOfPolypropylenePlantHighPressureBlowDownVessel'));
const RecoveryReactorFeedCoolerHeatExchanger = lazy(() => import('./pages/case-studies/RecoveryReactorFeedCoolerHeatExchanger'));

const SecondaryAirImpact = lazy(() => import('./pages/insights/SecondaryAirImpact'));
const TransitioningDLECombustionSystemsTo100Hydrogen = lazy(() => import('./pages/insights/TransitioningDLECombustionSystemsTo100Hydrogen'));
const ImpactOfOperationalModes = lazy(() => import('./pages/insights/ImpactOfOperationalModes'));
const VortexBreakdown = lazy(() => import('./pages/insights/VortexBreakdown'));
const CombustorFlowEvolution = lazy(() => import('./pages/insights/CombustorFlowEvolution'));
const AutomatedCombustorDesign = lazy(() => import('./pages/insights/AutomatedCombustorDesign'));
const SACDynamics = lazy(() => import('./pages/insights/SACDynamics'));
const SACAerodynamics = lazy(() => import('./pages/insights/SACAerodynamics'));

// A full screen tall, so the footer does not jump when the page arrives.
const PageLoader = () => (
  <div className="min-h-screen flex items-center justify-center" role="status" aria-label="Loading page">
    <div className="w-8 h-8 border-2 border-slate-700 border-t-cyan-400 rounded-full animate-spin" />
  </div>
);

/** Stripe Checkout returns buyers to /training/{course.code}?paid=1, and the
    course code carries the cohort suffix (-YYYY-MM) while the page lives at a
    plain slug. Forward the visit, query string intact, so the payment banner
    lands on the course page instead of a 404. The suffix is matched by shape,
    so a cohort opened in the admin works from its first sale without a line
    being added here. Anything else under /training is not a page. */
const CohortRedirect = () => {
  const { cohortCode = '' } = useParams();
  const { search } = useLocation();
  const page = cohortPage(cohortCode);
  return page ? <Navigate to={`${page}${search}`} replace /> : <NotFound />;
};

/** Every case study and research insight ends with a next step. The article
    pages themselves stop at their last paragraph; without this a reader who
    has just finished one reaches the footer with nowhere to go.

    The article gets its own loading boundary. Its code arrives as a separate
    file, and if React is still waiting for that file when it wakes up the
    prerendered page, it carries on with the sibling below (the call to
    action), finds the article's HTML there instead, and throws the whole
    prerendered page away to draw it again: a visible flash on about one load
    in three. With a boundary of its own the article simply wakes up later. */
const ArticleLayout = ({ kind }: { kind: 'case-study' | 'insight' }) => (
  <>
    <Suspense fallback={<PageLoader />}>
      <Outlet />
    </Suspense>
    {kind === 'case-study' ? (
      <CTABand
        title="Have a complex engineering challenge?"
        subtitle="Let's discuss how our expertise can help you achieve your goals and drive innovation in your industry."
        primaryLabel="Start a Conversation"
        secondaryLabel="More Case Studies"
        secondaryTo="/case-studies"
      />
    ) : (
      <CTABand
        title="Want this expertise on your problem?"
        subtitle="The same rigor behind these analyses goes into every client engagement, from combustion test campaigns to hydrogen readiness studies."
        primaryLabel="Consult with Experts"
        secondaryLabel="More Research Insights"
        secondaryTo="/insights"
      />
    )}
  </>
);

function App() {
  const { pathname } = useLocation();
  return (
    <>
      <ScrollToTop />
      <div className="min-h-screen flex flex-col">
        <a href="#main-content" className="skip-link">Skip to main content</a>
        <Navbar />
        <main id="main-content" tabIndex={-1} className="flex-grow">
          <PageErrorBoundary resetKey={pathname}>
          <Suspense fallback={<PageLoader />}>
            <Routes>
              <Route path="/" element={<Home />} />
              <Route path="/services" element={<Services />} />
              <Route path="/products" element={<Products />} />
              <Route path="/products/pro3dworks" element={<Pro3DWorksProduct />} />
              <Route path="/products/pro3dworks/welcome" element={<Pro3DWorksWelcome />} />
              <Route path="/services/gas-turbine-combustion" element={<GasTurbineCombustionConsulting />} />
              <Route path="/services/industrial-ai" element={<IndustrialAIConsulting />} />
              <Route path="/services/test-cell-design" element={<TestCellDesign />} />
              <Route path="/training" element={<Training />} />
              <Route path="/training/gas-turbine-emissions-mapping" element={<GasTurbineEmissionsMapping />} />
              <Route path="/training/micro-gas-turbine-design" element={<MicroGasTurbineDesign />} />
              <Route path="/training/micro-gas-turbine-design-live" element={<MicroGasTurbineDesignLive />} />
              <Route path="/training/:cohortCode" element={<CohortRedirect />} />
              <Route path="/learn" element={<LearnDashboard />} />
              <Route path="/learn/signin" element={<LearnSignIn />} />
              <Route path="/learn/welcome" element={<LearnWelcome />} />
              <Route path="/learn/offer/:token" element={<LearnOffer />} />
              <Route path="/learn/lesson/:lessonId" element={<LearnLesson />} />
              <Route path="/learn/quiz/:moduleId/:itemSet" element={<LearnQuiz />} />
              <Route path="/learn/advanced-exam/:productCode" element={<LearnAdvancedExam />} />
              <Route path="/verify/:code" element={<VerifyCredential />} />
              <Route path="/learn/:productCode" element={<LearnDashboard />} />
              <Route path="/insights" element={<Insights />} />
              <Route path="/case-studies" element={<CaseStudies />} />
              <Route path="/testimonials" element={<Testimonials />} />
              <Route element={<ArticleLayout kind="case-study" />}>
              <Route path="/case-studies/optimizing-test-cell-assembly" element={<OptimizingTestCellAssembly />} />
              <Route path="/case-studies/enhancing-test-execution-cost-efficiency" element={<EnhancingTestExecutionCostEfficiency />} />
              <Route path="/case-studies/multichannel-emissions-sampling" element={<MultichannelEmissionsSampling />} />
              <Route path="/case-studies/extending-emissions-probe-durability" element={<ExtendingEmissionsProbeDurability />} />
              <Route path="/case-studies/dual-mode-liquid-fuel-pumping-system" element={<DualModeLiquidFuelPumpingSystem />} />
              <Route path="/case-studies/improving-gaseous-fuel-supply-system-response" element={<ImprovingGaseousFuelSupplySystemResponse />} />
              <Route path="/case-studies/oil-filtration-and-particle-removal" element={<OilFiltrationParticleRemoval />} />
              <Route path="/case-studies/test-asset-protection-logic" element={<TestAssetProtectionLogic />} />
              <Route path="/case-studies/new-highperformance-data-acquisition-system" element={<NewHighperformanceDataAcquisitionSystem />} />
              <Route path="/case-studies/reinstatement-of-polypropylene-plant-high-pressure-blow-down-vessel" element={<ReinstatementOfPolypropylenePlant />} />
              <Route path="/case-studies/recovery-reactor-feed-cooler-heat-exchanger" element={<RecoveryReactorFeedCoolerHeatExchanger />} />
              <Route path="/case-studies/case-study-fuel-supply-capability-expansion-specification-procurement-and-commissioning" element={<CaseStudyFuelSupplyCapabilityExpansion />} />
              </Route>
              <Route element={<ArticleLayout kind="insight" />}>
              <Route path="/insights/secondary-air-impact" element={<SecondaryAirImpact />} />
              <Route path="/insights/transitioning-dle-combustion-systems-to-100-hydrogen" element={<TransitioningDLECombustionSystemsTo100Hydrogen />} />
              <Route path="/insights/operational-modes-impact" element={<ImpactOfOperationalModes />} />
              <Route path="/insights/vortex-breakdown" element={<VortexBreakdown />} />
              <Route path="/insights/combustor-flow-evolution" element={<CombustorFlowEvolution />} />
              <Route path="/insights/automated-combustor-design" element={<AutomatedCombustorDesign />} />
              <Route path="/insights/sac-dynamics" element={<SACDynamics />} />
              <Route path="/insights/sac-aerodynamics" element={<SACAerodynamics />} />
              </Route>
              <Route path="/contact" element={<Contact />} />
              <Route path="/consult" element={<Consult />} />
              <Route path="/consult/booking/:ref" element={<ConsultBooking />} />
              <Route path="/consult/free/:token" element={<ConsultFree />} />
              <Route path="/about/bassam-abdelnabi" element={<AboutBassamAbdelnabi />} />
              <Route path="/admin/login" element={<AdminLogin />} />
              <Route path="/admin" element={<AdminDashboard />} />
              <Route path="*" element={<NotFound />} />
            </Routes>
          </Suspense>
          </PageErrorBoundary>
        </main>
        <Footer />
      </div>
      {/* Public AI assistant: draws nothing until the page has settled, and
          never on /learn, /admin, /verify, /consult/booking or /consult/free. */}
      <ChatMount />
    </>
  );
}

export default App;
