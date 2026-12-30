// The element that the theme wrapper (theme.tsx) puts around a surface, without Astryx's Theme component. The overlay draws
// no Astryx component, so its bundle needs none of the theme's code. tests/test_overlay_bundle_imports.py holds the two
// equal. The build keeps the rules of these classes in base.css because it finds their names here (scripts/build.mjs).
import {createElement, type ReactElement, type ReactNode} from 'react';

export const THEME_NAME = 'neutral';
export const THEME_MODE = 'dark';

export function PlainTheme({children}: {children?: ReactNode}): ReactElement {
  return createElement('div',
    {className: 'xjp7ctv x1tgivj0 x9ynric xntwwlm', 'data-astryx-theme': THEME_NAME, 'data-theme': THEME_MODE}, children);
}
