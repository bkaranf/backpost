// The word beside a Settings control after a save (controller.ts saveDone, Api.save_settings).
// Its own module, free of surface imports, so a node check runs it (tests/test_settings_save_word.py).

/** "Saved" or "No changes"; while a live match holds the restart of watching (SaveReply.after_match) the engine's
 * sentence with no end stop: "Saved. It applies when this match ends". */
export function savedWord(r: {message?: unknown; after_match?: unknown} | null | undefined): string {
  const message = r && typeof r.message === 'string' ? r.message : '';
  if (r && r.after_match === true && message) return message.replace(/\.$/, '');
  return message === 'No changes.' ? 'No changes' : 'Saved';
}
