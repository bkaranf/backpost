// When the Session page shows its loading boxes. The surface is drawn at the
// app's start with every page (ui/src/shell/controller.ts draws them all at once), long before the owner opens it, and
// its first answer is asked for only when the page opens. So the wait counts from the moment the page is on screen
// with its first answer still out, not from the app's start: a 30 ms load after a click on the tab never shows a box.
// The wait itself is ui/src/loading.ts useDelayedBusy (after 200 ms, then 400 ms at least). No JSX: a node check runs
// it with a fake clock and a fake observer (tests/test_session_loading.py).
import {useEffect, useState} from 'react';
import {useDelayedBusy} from '../loading';

/** True while `el` has a box in the window (an IntersectionObserver: a page that is hidden has none); true at once
 * where the observer is missing. False while there is no element. */
export function useOnScreen(el: Element | null): boolean {
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    if (!el) {
      setSeen(false);
      return undefined;
    }
    if (typeof IntersectionObserver !== 'function') {
      setSeen(true);
      return undefined;
    }
    const watch = new IntersectionObserver(entries => {
      const last = entries[entries.length - 1];
      if (last) {
        setSeen(last.isIntersecting);
      }
    });
    watch.observe(el);
    return () => watch.disconnect();
  }, [el]);
  return seen;
}

/** True while the loading boxes show: the page `el` is on screen and `waiting` (its first answer is out) held for
 * 200 ms, then for 400 ms at least. */
export function useLoadingBoxes(el: Element | null, waiting: boolean): boolean {
  const onScreen = useOnScreen(el);
  return useDelayedBusy(onScreen && waiting);
}
