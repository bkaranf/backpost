// The "Your lobbies" choice of the rank row (backpost/lobby_baseline.py) in the pages' sentences: it stands where a
// rank's name stands, but reads as words, not as a name.
export const LOBBIES = 'lobbies';
const LABEL = 'Your lobbies';

export const isLobbies = (label: string): boolean => label === LABEL;

/** The compared name inside a sentence: "Champion", "your lobbies". */
export const inSentence = (label: string): string => (isLobbies(label) ? 'your lobbies' : label);

/** "the Champion median", "the median of the players in your lobbies": the number of the match page. */
export const theMedian = (label: string): string =>
  isLobbies(label) ? 'the median of the players in your lobbies' : `the ${label} median`;

/** What Progress sets your averages against: a rank's median of 10-match averages, or the average of your lobbies. */
export const progressMiddle = (label: string): 'median' | 'average' => (isLobbies(label) ? 'average' : 'median');

/** "the Champion median", "the average of the players in your lobbies": the number of Progress. */
export const theProgressMiddle = (label: string): string =>
  isLobbies(label) ? 'the average of the players in your lobbies' : theMedian(label);
