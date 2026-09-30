# Prototype assets

These assets belong to the standalone design prototype. They add no dependency to the production
React application or Python runtime. The prototype opens from the repository without a CDN,
font service or provider request. Keep this directory beside `ui-prototype.html`.

| Asset | Version and source | License / notice |
| --- | --- | --- |
| Primer CSS | `@primer/css` 22.3.2, [official repository](https://github.com/primer/css) | MIT; [retained notice](vendor/primer-LICENSE.md) |
| GSAP + ScrollTrigger | `gsap` 3.15.0, official package distribution | [GSAP Standard No Charge License](https://gsap.com/community/standard-license/); original copyright/license headers retained in both JS files |
| Phosphor regular icons | `@phosphor-icons/core` 2.1.1, [official repository](https://github.com/phosphor-icons/core) | MIT; [retained notice](vendor/phosphor-LICENSE.md) |
| Geist variable | `@fontsource-variable/geist` 5.3.0, [Fontsource](https://fontsource.org/fonts/geist) | SIL Open Font License 1.1; [retained license](vendor/geist-LICENSE.md) |
| Geist Mono variable | `@fontsource-variable/geist-mono` 5.3.0, [Fontsource](https://fontsource.org/fonts/geist-mono) | SIL Open Font License 1.1; [retained license](vendor/geist-mono-LICENSE.md) |

`primer.css` is a 139,073-byte subset of the package's official compiled CSS. It keeps the exact
light and dark_dimmed theme declarations plus primitives, base, buttons and forms. Unused component
styles, other themes and inline source maps were omitted from the 1,061,467-byte full distribution.
Control definitions were not recreated. Primer CSS is an existing control dependency for this
prototype, not a commitment to extend its component library in the production React application.

The inline SVG sprite in the HTML uses the package's original regular icon paths. The metric SVG
is an illustrative data chart. Geist has Vietnamese, Latin extended and Latin subsets; Geist Mono
serves code and numeric labels. The font binaries are unmodified.

The asset install used a project-local, ignored `.runtime/ui-redesign-assets` npm directory with
scripts disabled. It created no global CLI, daemon, browser credential, production package entry
or paid service. Scratch packages and the benchmark helper are not required to open the prototype.

Cabinet Grotesk was considered by the requested design skill's seeded exploration but was not
vendored: its downloaded Fontshare Free Font License v2.0 restricted redistribution through code
repositories. The committed fonts use the OFL alternative above.
