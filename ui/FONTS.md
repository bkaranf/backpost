# Fonts in the UI bundle

The build copies every font file next to `app.css` in `backpost/static/ui/`. No page requests Google Fonts or a
CDN. The Neutral theme's own `fonts.css` is one `@import` from `fonts.googleapis.com`
(`node_modules/@astryxdesign/theme-neutral/fonts.css`); the bundle does not import it and declares the faces
itself in `src/fonts-figtree.css`.

Source: the npm package below, pinned in `package.json` and `package-lock.json`, file
`files/figtree-latin-<weight>-normal.woff2` (latin subset, woff2 only). Licence and copyright line: read from the
`LICENSE` file inside the installed package.

| Family | Weights bundled | Used by | npm package | Licence | Copyright line in the package's LICENSE |
|---|---|---|---|---|---|
| Figtree | 400, 500, 600, 700 | Neutral (all text) | `@fontsource/figtree` 5.3.0 | SIL Open Font License 1.1 | Copyright 2022 The Figtree Project Authors (https://github.com/erikdkennedy/figtree) |

Notes
- The OFL asks that the licence text travels with the font files: it is in `THIRD_PARTY_NOTICES.md`
  (section "UI bundle"), which the release ships.
- Barlow ships no more: no font folder holds it under `backpost/static/`.
- Unverified: that the Fontsource files are byte-identical to the upstream font project's release. The licence
  above is what the installed package declares (`license: OFL-1.1` in its `package.json` and the OFL text in
  its `LICENSE`).
