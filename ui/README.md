# Backpost UI

The React 19 + Astryx side of the app window, in TypeScript. It builds file://-safe bundles into
`backpost/static/ui/`: `base.css` (the stylesheets both windows share: the scoped reset, Astryx, the theme, Figtree,
the kept tokens; `src/base-entry.ts`) with four Figtree files beside it, `app.js` and `app.css` (the app
window), `overlay.js` and `overlay.css` (the overlay windows), and `chart.js` (the chart engine, ECharts;
`src/chart-entry.ts`), which `app.js` loads beside itself the first time a chart shows. That folder is git-ignored and
never committed: `tools/build_release.py` and the tools' `--build` flag (`tools/ui_bundle_check.py`) build it.

## Run
```
npm ci               # exact pins from package-lock.json; .npmrc sets ignore-scripts
npm run typecheck    # tsc --noEmit, strict
npm run build        # writes ../backpost/static/ui/
node ../tools/ui_mount.mjs   # the mount smoke
```

## How a surface lives in the old page
`backpost/static/app/app.html` loads `../ui/base.css`, `../ui/app.css` and `../ui/app.js` (a deferred classic
script). After
`DOMContentLoaded` the bundle sets `window.backpostUi = { owns(id), update(id, props), ids() }` (`src/mount.ts`).

Adding a surface does three things:
1. writes the component and calls `register('<id>', Component)` in `src/app-entry.tsx`;
2. marks the container in the old page with `data-ui-surface="<id>"`;
3. makes the old script ask first and draw nothing itself when the bundle owns the surface:
   ```js
   if (window.backpostUi && window.backpostUi.owns("<id>")) { window.backpostUi.update("<id>", data); return; }
   ```
`update` creates the React root on the first call and re-renders on later calls. With the bundle missing
(a checkout that was never built) `window.backpostUi` is undefined and the old script draws as before.

## Rules the build and the smoke enforce
- Nothing outside a `[data-ui-surface]` element is restyled. Astryx's global `reset.css` is wrapped in
  `@scope ([data-ui-surface])` by `scripts/build.mjs`; `src/tokens.css` only matches surface containers; the
  theme attributes (`data-astryx-theme="neutral"`, `data-theme="dark"`) sit on the container, never on `<html>`
  (`src/theme.tsx` explains how the root `<Theme>` is kept from claiming `<html>`).
- No network URL: Figtree is bundled (`FONTS.md`); the theme's own `fonts.css` (Google Fonts) is never imported.
- One bundle for the app window, every surface in it; no module script (Chromium blocks them on file://).

## Files
- `src/app-entry.tsx`: the app bundle entry; registers surfaces. `src/smoke-entry.tsx`: the check-only entry
  (`ui/dist/smoke.js`, never shipped) that adds `src/Probe.tsx` (`__probe`).
- `src/mount.ts`: the registry. `src/bridge.ts`: the typed `window.pywebview.api` and the `call` helper.
- `src/tokens.css`: the kept tokens (`--pr`, `--dg`, `--backpost-page`, `--team-blue`, `--team-orange`) on surfaces.
- `smoke/mount.html`: the page `tools/ui_mount.mjs` opens.

## Notes
- Versions are exact pins. Astryx stays at 0.7.11; an upgrade is a change of its own (patch releases change DOM).
- `@astryxdesign/core` has a postinstall script that only prints a setup hint; `ignore-scripts` skips it.
