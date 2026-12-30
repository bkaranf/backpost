// The faces the overlay pill and sheet wait for before they report a render (their fonts-ready checks), from one
// place. A face is a weight and a role of the type scale. The px of each role is the --fs-* token of ui/src/tokens.css
// (the row overlay-face-sizes-type-tokens of tests/test_ui_source_rules.py holds the two equal); each list names every
// weight and size its surface's css draws (the rows <surface>-faces-drawn-are-listed and
// <surface>-listed-faces-are-drawn of the same file read pill.css with keyhint.css and sheet.css, and fail on a pair
// the css draws that the list lacks, or on a list entry no rule draws). The weight picks the font file
// (fonts-figtree.css: 400, 500, 600 and 700).

/** The type scale in px, one entry per --fs-* token of tokens.css. */
export const SIZE_PX = {hero: 72, page: 28, highlight: 24, title: 20, body: 16, row: 14, caption: 13} as const;
export type Role = keyof typeof SIZE_PX;
export type Weight = 400 | 500 | 600 | 700;
export type Face = readonly [weight: Weight, role: Role];

/** The one family of every surface. */
export const FAMILY = 'Figtree';

/** pill.css: the result 700 highlight, the marks and the lines 500 row; keyhint.css: the keycaps 600 row. */
export const PILL_FACES: readonly Face[] = [
  [700, 'highlight'],
  [500, 'row'],
  [600, 'row'],
];

/** sheet.css: the result 700 hero; the word result, the values and the tiles 700 highlight; the labels 600 title; the
 *  body text in 600, 500 and 400; the moved lists: the values 700 body, the titles, the Above SSL or Below
 *  SSL word and the change 600 row, the rows and the "About the same" line 400 row. */
export const SHEET_FACES: readonly Face[] = [
  [700, 'hero'],
  [700, 'highlight'],
  [600, 'title'],
  [600, 'body'],
  [500, 'body'],
  [400, 'body'],
  [700, 'body'],
  [600, 'row'],
  [400, 'row'],
];

/** The face as the CSS Font Loading API reads it: weight, size, family. */
export const faceText = ([weight, role]: Face): string => `${weight} ${SIZE_PX[role]}px ${FAMILY}`;

/** True when every face of the list is loaded. */
export const facesLoaded = (faces: readonly Face[]): boolean =>
  faces.every(face => document.fonts.check(faceText(face)));

/** Loads every face of the list. Resolves when all loads end, also when one fails: the surface then draws in the
 *  stand-in face rather than never. */
export function loadFaces(faces: readonly Face[]): Promise<void> {
  return Promise.all(faces.map(face => document.fonts.load(faceText(face)))).then(
    () => undefined,
    () => undefined,
  );
}
