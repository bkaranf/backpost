// The Journal page surface. One column: this session's entry (JournalCard), the past entries while they are open
// (JournalPast), and the all-ranked-playlists stats table (JournalStats with id="jr-stats" so it never shares ids with
// Progress).
import type {ReactElement} from 'react';
import {JournalCard, type JournalCardProps} from './Journal';
import {JournalPast, type JournalPastProps} from './JournalPast';
import {JournalStats, type JournalStatsProps} from './JournalStats';

export interface JournalPageProps {
  /** The number of the data folder (bridge.ts DataChange). */
  folder: number;
  entry: JournalCardProps;
  stats: JournalStatsProps;
  past: JournalPastProps;
  reminders: boolean;
}

export function JournalPage(props: JournalPageProps): ReactElement {
  return (
    <div id="journal-page" className="jp">
      {/* By folder: a typed name belongs to an item id, and another folder's journal uses the same ids */}
      <JournalCard key={props.folder} {...props.entry} reminders={props.reminders} pastOpen={props.past.open}
        onPast={props.past.onToggle} />
      {props.past.open ? <JournalPast {...props.past} /> : null}
      <JournalStats {...props.stats} id="jr-stats" />
    </div>
  );
}
