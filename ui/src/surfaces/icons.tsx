// The 16 px glyphs the Session page and the Matches list share: the old page's sprite shapes
// (app.html: i-ok, i-err, i-film, i-play) and a minus for "nothing here". Each takes the text colour of its parent.
import type {ReactElement} from 'react';

const PATHS = {
  ok: 'M6.2 11.2 2.8 7.8 1.4 9.2l4.8 4.8L14.6 5.6l-1.4-1.4z',
  problem: 'M7 2h2v8H7zM7 12h2v2H7z',
  minus: 'M3 7h10v2H3z',
  film: 'M2 3h12v10H2zm2 2v2h2V5zm0 4v2h2V9zm6-4v2h2V5zm0 4v2h2V9z',
  play: 'M4 2.5v11l9-5.5z',
  search: 'M7 2a5 5 0 0 1 4 8l3.2 3.2-1.4 1.4L9.6 11.4A5 5 0 1 1 7 2zm0 2a3 3 0 1 0 0 6 3 3 0 0 0 0-6z',
};

export type IconName = keyof typeof PATHS;

export function Icon({name, size = 16}: {name: IconName; size?: number}): ReactElement {
  return (
    <svg className="ui-ico" viewBox="0 0 16 16" width={size} height={size} aria-hidden="true" focusable="false">
      <path fillRule="evenodd" d={PATHS[name]} fill="currentColor" />
    </svg>
  );
}
