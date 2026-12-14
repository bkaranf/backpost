// The Journal page surface. One column with two cards: this session's entry (JournalCard) and the
// all-ranked-playlists stats table (JournalStats with id="jr-stats" so it never shares ids with Progress).
import type {ReactElement} from 'react';
import {JournalCard, type JournalCardProps} from './Journal';
import {JournalStats, type JournalStatsProps} from './JournalStats';

export interface JournalPageProps {
  entry: JournalCardProps;
  stats: JournalStatsProps;
  reminders: boolean;
}

export function JournalPage(props: JournalPageProps): ReactElement {
  return (
    <div id="journal-page" className="jp">
      <JournalCard {...props.entry} reminders={props.reminders} />
      <JournalStats {...props.stats} id="jr-stats" />
    </div>
  );
}
