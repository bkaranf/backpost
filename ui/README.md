# Backpost UI

The React 19 + Astryx UI of the Backpost app window and overlay, in TypeScript. It builds `file://`-safe bundles into
`backpost/static/ui/`: `base.css` (shared stylesheets: scoped reset, Astryx, theme, Figtree, and kept tokens;
`src/base-entry.ts`) with four Figtree font files beside it, `app.js` and `app.css` (the React shell and app surfaces),
`overlay.js` and `overlay.css` (the overlay windows), and `chart.js` (the ECharts bundle loaded on demand by
`src/surfaces/MatchViewChart.tsx`). That folder is git-ignored and never committed: `tools/build_release.py` and the
UI tools' `--build` flag (`tools/ui_bundle_check.py`) build it.

## Run

From the repository root:

```
npm --prefix ui run typecheck    # tsc --noEmit, strict
npm --prefix ui run build        # writes backpost/static/ui/ and ui/dist/
```

In a fresh clone, install dependencies once with `npm --prefix ui ci`.

## Architecture

`backpost/static/app/app.html` loads `../ui/base.css`, `../ui/app.css` and `../ui/app.js`. After `DOMContentLoaded`,
`src/app-entry.tsx` registers all app surfaces (`src/mount.ts`), starts the React shell (`src/shell/Shell.tsx`), and
connects the state controller (`src/shell/controller.ts` and its parts) to the Python engine through `src/bridge.ts`
(`window.pywebview.api`).

## Rules the build enforces

- Nothing outside a `[data-ui-surface]` element is restyled. Astryx's global `reset.css` is wrapped in
  `@scope ([data-ui-surface])` by `scripts/build.mjs`; `src/tokens.css` matches only inside surface containers; the
  theme attributes (`data-astryx-theme="neutral"`, `data-theme="dark"`) sit on the container, never on `<html>`.
- No network URL: Figtree is bundled (`FONTS.md`); the theme's own `fonts.css` (Google Fonts) is never imported.
- Classic IIFE bundles only: no module scripts, because WebView2 loads the pages from `file://`.

## Files

- `src/app-entry.tsx`: app bundle entry; registers surfaces and starts the controller.
- `src/overlay-entry.tsx`: overlay bundle entry (pill, report sheet, pregame overlay, Journal notice, red notice).
- `src/smoke-entry.tsx`: check-only entry (`ui/dist/smoke.js`, never shipped) that adds `src/Probe.tsx` (`__probe`).
- `src/shell/`: app shell (`Shell.tsx`), state controller (`controller.ts` with its parts `core.ts`, `shortcuts.ts`,
  `restore.ts`, `journal.ts` and `progress.ts`), and shared copy (`words.ts`).
- `src/surfaces/`: page and overlay React surfaces (`Home`, `Session`, `Matches`, `MatchView`, `Progress`, `LineChart`,
  `Journal`, `Setup`, `Settings`, `Restore`, `Hotkeys`, `Pill`, `Sheet`, `Lobby`, `JournalNotice`, `RedNotice`).
- `src/parts/`: shared UI components (`Ledger`, `CompareRow`, `TargetRankBar`, `SettingPreview`, `Diff`).
- `src/bridge.ts`: typed `window.pywebview.api` contract and the `call` wrapper.
- `src/tokens.css`: Backpost design tokens (`--pr`, `--dg`, `--backpost-page`, `--rank-*`, `--team-*`).

## Notes

- Versions are exact pins. Astryx stays at 0.7.11; an upgrade is a change of its own (patch releases change DOM).
- `@astryxdesign/core` has a postinstall script that only prints a setup hint; `.npmrc` sets `ignore-scripts=true`.
