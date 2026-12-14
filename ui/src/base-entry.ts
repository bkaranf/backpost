// The stylesheets both windows share, built once by scripts/build.mjs into
// backpost/static/ui/base.css (its script is dropped). backpost/static/app/app.html and debrief/debrief.html load it
// before their own bundle's stylesheet (app.css, overlay.css), so the cascade is the one each bundle had when it
// carried these files itself. Order: the reset (scoped to surfaces by the build), component styles, theme tokens,
// Figtree, then ours.
import '@astryxdesign/core/reset.css';
import '@astryxdesign/core/astryx.css';
import '@astryxdesign/theme-neutral/theme.css';
import './fonts-figtree.css';
import './tokens.css';
