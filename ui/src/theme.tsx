// The theme wrapper of one surface: Astryx <Theme> with Neutral, forced dark.
// A <Theme> with no parent Theme treats itself as the app root and writes data-theme and data-astryx-theme
// on <html>, which would put the whole old page inside the theme's @scope. So the theme
// attributes sit on each surface container, never on <html>. ThemeNestingContext is how Astryx itself marks
// a detached React root that sits inside an app (its toast viewport does the same); it is not in the package's
// export map, so it is imported by file path. Astryx is pinned to 0.7.11; re-check this on an upgrade
// (tools/ui_mount.mjs fails when <html> gains data-astryx-theme).
import type {ReactElement, ReactNode} from 'react';
import {Theme} from '@astryxdesign/core/theme';
import {neutralTheme} from '@astryxdesign/theme-neutral/built';
import {ThemeNestingContext} from '../node_modules/@astryxdesign/core/dist/theme/Theme.js';

export const THEME_NAME = neutralTheme.name;
export const THEME_MODE = 'dark';

export function SurfaceTheme({children}: {children: ReactNode}): ReactElement {
  return (
    <ThemeNestingContext value={true}>
      <Theme theme={neutralTheme} mode={THEME_MODE}>
        {children}
      </Theme>
    </ThemeNestingContext>
  );
}
