# Desktop workspace design review

2026-09-30. Scope: the labelled interactive proposal in ui-prototype.html.
The React application, provider adapters and backend persistence are not changed by this design slice.
The owner explicitly excluded mobile and requested one implementation subagent with independent parent verification.

## Audit and direction

The preceding prototype repeated similarly weighted rounded cards, used small secondary text and gave
the workspace heading more attention than execution evidence. The account GUI remained difficult to
scan for quota, freshness and errors. The first redesign also placed both active runs below the first
900px viewport; its sidebar owner and CLI controls appeared only at the bottom of the entire page.

The revised direction is a restrained developer workspace: graphite neutrals, one mint accent,
readable type and aligned numeric columns. Large figures indicate results and capacity, without four
separate summary cards. The selected run has an analysis surface, a context inspector and a compact
queue beneath it. Scope accompanies metrics. Processing shows output/schema evidence instead of a
training score. History preserves scope, type, launcher and output contract.

There remain three primary destinations: Thí nghiệm, Tài nguyên, Thiết lập. The request field names,
order and IDs are retained. The team information button opens a detail surface; its icon indicates
that action. The static owner row has a role icon rather than a non-functional dropdown affordance.

## Skill application

Both explicitly requested skills were read: gpt-taste and design-taste-frontend. The latter states
that dashboards, data tables and dense product UI are outside its marketing-page scope. Primer is
the applicable developer-tool foundation from its design-system map. Audit, typography, consistent
tokens, contrast, keyboard access, empty/loading/error states and restrained motion apply here.
Landing-page image heroes, huge section padding, testimonial portraits, scrolling marquees and
scroll pinning do not serve this operational interface and were not imposed on it.

The parent design plan recorded DESIGN_VARIANCE 6, MOTION_INTENSITY 4 and VISUAL_DENSITY 8.
Its deterministic Python selection (seed 163) suggested Editorial Split and Cabinet Grotesk, plus
accordion/carousel and scale/fade/hover patterns. The Fontshare Cabinet license prohibited repository
redistribution, so the deliverable uses OFL-licensed Geist and Geist Mono. Typography is not represented
as the original random selection. Accordions expose account details; the note carousel is user-driven.
Native charts provide actual prototype data visualization instead of decorative inline photographs.

The header is a concise workspace identifier with a primary request action, rather than a marketing
hero. Its headline remains one line at the tested desktop widths. The grid has two populated columns
in each row, equivalent to a wide analysis/list column and narrow context/resource column. No empty
placeholder tiles are added. Motion communicates selection, opening and pending feedback. It animates
transform/opacity, respects reduced motion and has no continuous decorative loop or scroll hijacking.

## Visual and access rules

- One page-level theme, with shared semantic tokens for canvas, surface, ink, muted text and accent.
- 6px controls and 8px grouped surfaces; no radius variation used to distinguish unrelated features.
- 34px desktop workspace title, 24px run title, 13-14px body/control text, 12px secondary labels.
- Metric numbers, run IDs, hashes and CLI text use Geist Mono with tabular figures.
- Sticky desktop sidebar; active run rows, search and type filter visible in the 900px operator view.
- Required notebook cells remain CONFIG, INSTALL, RUN, RESULT, visible in the request/detail drawers.
- Visible sample-data notices remain in the top bar, footer and drawers. Preview feedback never means
  that a real request, refresh, training run, checkpoint, sync or backup succeeded.
- Logs are collapsed until requested. Errors expose a clear reason and recovery action. Historical
  results with incompatible scopes are not presented as a ranking.
- No visible emoji, em-dash separator, invented stock photograph or manually drawn icon.
- Existing narrow-screen CSS is retained; mobile layout work and mobile acceptance are outside scope.

## Local assets and provenance

The preview loads assets locally. No analytics, CDN fonts or external integration requests are needed.
Opening only the HTML without its companion files will not reproduce the design.

| Asset | Source | License/evidence |
|---|---|---|
| Primer CSS 22.3.2 | [Official Primer CSS](https://github.com/primer/css) | MIT, vendor/primer-LICENSE.md; official compiled components and theme subset |
| Phosphor regular icons 2.1.1 | [Official Phosphor core](https://github.com/phosphor-icons/core) | MIT, vendor/phosphor-LICENSE.md; paths copied from upstream assets into the inline sprite |
| Geist/Geist Mono variable fonts | [Official Geist project](https://github.com/vercel/geist-font) | SIL OFL 1.1, vendor/geist-LICENSE.md and vendor/geist-mono-LICENSE.md |
| GSAP/ScrollTrigger 3.15.0 | [GSAP](https://gsap.com/) | Original distribution headers retained; [Standard License](https://gsap.com/standard-license/) applies |

Vietnamese, Latin extended and Latin font subsets are included. The UI does not rely on a font
installed on the coordinator PC. No Fontshare font binary or credential is committed.

## Verification boundary

Desktop visual verification uses Edge headless at 1366 × 900 and 1440 × 1000, dark and light.
Screenshots of the operator view, integrated accounts and request drawer were inspected. Main run
rows finished at y=838.6px and y=897.1px in the 1366 × 900 viewport after the density refinement.
The workspace headline and Sequence team label fit one line. The select icon uses a single correctly
positioned upstream arrow; its field background no longer tiles that icon.

The subagent's final local check, `python .runtime/design-v2/check_desktop_polish.py`, passed
70 assertions with 0 failures, script errors or external HTTP requests. It covers geometry, fonts,
six text/background contrast pairs per theme, three primary destinations, visible accounts,
request drawer sizing, focus entering the dialog and correct select-arrow positioning.
The parent runs the full interaction suite and performance audit on the final state, then records
exact results in IMPLEMENTATION_PLAN.md. A local load time is not an INP measurement, and Lighthouse
lab evidence does not establish real-user Core Web Vitals or provider latency.

No SQLite/runtime acceptance, Kaggle launch, W&B read, Notion sync or Tailscale access is validated by
this prototype. Those remain implementation checkpoints with their actual dependencies and gates.
