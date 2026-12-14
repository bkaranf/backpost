// The state of a match's stored frame detail on the match view (matches.match_detail `detail_state`,
// match_store.lookup). The frame-derived parts (Match flow, the Boost, Positioning and Speed tabs, the goals for) wait
// for it; the rest of the page shows at once.
// - pending: the detail is being rebuilt. A calm loading state (grey placeholder bars, no spinner, no colour) where
//   each part will be; the controller asks again on its 5 s poll (none while the window is hidden) and the parts fill in.
// - unavailable: "<Part> is not available for this match." with the stored reason (matches.detail_reason) under it;
//   no placeholder.
// - ready (or absent, an older answer): the parts draw as before.
// The words name the part ("Positioning is not available for this match."), never "timeline could
// not be built"; the pending line names the parts that wait (no Goals tab).
// A failed load of the whole match is the view's own error state (red mark, Try again): the three never look alike.
// Every string from data is React text.
import type {ReactElement} from 'react';
import {str, type MvDetail} from './MatchViewModel';
import {Section} from './MatchViewParts';
import {Icon} from './icons';

export type DetailState = 'ready' | 'pending' | 'unavailable';

export const PENDING_TITLE = 'Building the match timeline';
export const PENDING_TEXT = 'This part shows here when it is ready. The rest of the match is below.';
/** The pending line under the head: the parts that wait for the detail. */
export const PENDING_LINE = `${PENDING_TITLE}. Match flow, positioning and speed show when it is ready.`;
/** "<Part> is not available for this match." */
export const unavailableText = (part: string): string => `${part} is not available for this match.`;
/** The unavailable line under the head: the parts it covers in one sentence. */
export const UNAVAILABLE_LINE = 'Match flow, positioning and speed are not available for this match.';

/** The detail state of an answer; anything but "pending" and "unavailable" is ready. */
export function detailOf(d: MvDetail): DetailState {
  return d.detail_state === 'pending' ? 'pending' : d.detail_state === 'unavailable' ? 'unavailable' : 'ready';
}

/** The body of a part that waits for the detail: the loading bars, or the unavailable line with its reason. */
export function DetailBody({d, part}: {d: MvDetail; part: string}): ReactElement | null {
  const state = detailOf(d);
  if (state === 'pending') {
    return (
      <div className="mv-detail mv-detail-pending" data-detail="pending" role="status" aria-busy="true" aria-label={`${part}: ${PENDING_TITLE}`}>
        <span className="mv-detail-bars" aria-hidden="true">
          <i />
          <i />
          <i />
        </span>
        <p className="mv-detail-title">{PENDING_TITLE}</p>
        <p className="mv-hint">{PENDING_TEXT}</p>
      </div>
    );
  }
  if (state === 'unavailable') {
    return (
      <div className="mv-detail mv-detail-none" data-detail="unavailable">
        <Icon name="minus" />
        <div className="mv-detail-words">
          <p className="mv-detail-title">{unavailableText(part)}</p>
          {str(d.detail_reason) ? <p className="mv-hint">{str(d.detail_reason)}</p> : null}
        </div>
      </div>
    );
  }
  return null;
}

/** A whole tab that waits for the detail (Boost, Positioning, Speed): its title and the state's body. */
export function WaitSection({d, title}: {d: MvDetail; title: string}): ReactElement {
  return (
    <Section title={title} className="mv-stat">
      <DetailBody d={d} part={title} />
    </Section>
  );
}

/** One line under the head while the detail is not ready, so the Goals tab and the tabs say why parts wait. */
export function DetailLine({d}: {d: MvDetail}): ReactElement | null {
  const state = detailOf(d);
  if (state === 'ready') {
    return null;
  }
  return (
    <p id="m-detail" className={`mv-detail-line mv-detail-line-${state}`} data-detail={state} role={state === 'pending' ? 'status' : undefined}>
      {state === 'pending' ? (
        <>
          <span className="mv-detail-dot" aria-hidden="true" />
          <span>{PENDING_LINE}</span>
        </>
      ) : (
        <>
          <Icon name="minus" />
          <span>
            {UNAVAILABLE_LINE}
            {str(d.detail_reason) ? ` ${str(d.detail_reason)}` : null}
          </span>
        </>
      )}
    </p>
  );
}
