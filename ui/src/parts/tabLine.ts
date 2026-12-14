// Shared tab underline measurement and placement. Measures the selected tab's label element (via a DOM Range)
// relative to the line's own containing block, and positions the line with translate + scaleX against the line's full
// layout width (CSS width: 100%, never width: 1px, which Chromium snaps to integer device pixels before scaling under
// fractional Windows DPI such as 125% or 150%). Re-places on tab change, row/tab resize, DOM mutations inside the row,
// window resize, and document.fonts.ready.
import {useEffect, useLayoutEffect, useRef, type MutableRefObject, type RefObject} from 'react';

interface TabLineBox {
  /** Label text left edge in CSS px from the container's padding-box left. */
  left: number;
  /** Label text width in CSS px. */
  width: number;
  /** Tab button bottom edge in CSS px from the container's padding-box top. */
  bottom: number;
  /** Container padding-box width in CSS px (the resolved width of a width: 100% absolute child). */
  containerWidth: number;
}

interface PlaceTabLineOptions {
  /** 'xy' (default) positions both x and y (supports wrapped rows, line anchored at top: 0); 'x' sets translateX only
   *  (single-row bar with line anchored at bottom: 0). */
  axis?: 'xy' | 'x';
  /** Selector inside the tab button naming the label element. */
  labelSelector: string;
}

export interface UseTabLineOptions extends PlaceTabLineOptions {
  rowRef: RefObject<HTMLElement | null>;
  lineRef: RefObject<HTMLElement | null>;
  activeKey: string | null;
  getActiveTab: () => HTMLElement | null;
  /** Set to true before a pointer-triggered tab change to slide; reset to false after placement. */
  slideRef: MutableRefObject<boolean>;
  /** Selector for tab buttons observed for resize inside the row. */
  tabSelector: string;
}

/** Measure the tight bounding rect of the label element inside `tab` using a DOM Range. */
function labelTextRect(tab: HTMLElement, labelSelector: string): DOMRect | null {
  const target = tab.querySelector<HTMLElement>(labelSelector);
  if (!target) return null;
  const range = document.createRange();
  range.selectNodeContents(target);
  const rect = range.getBoundingClientRect();
  if (rect.width > 0 || rect.height > 0) return rect;
  const elRect = target.getBoundingClientRect();
  return elRect.width > 0 || elRect.height > 0 ? elRect : null;
}

/** Measure `tab`'s label text and bottom edge relative to `container`'s padding box. */
function measureTabLabel(tab: HTMLElement, container: HTMLElement, labelSelector: string): TabLineBox | null {
  const labelRect = labelTextRect(tab, labelSelector);
  if (!labelRect || labelRect.width <= 0) return null;
  const tabRect = tab.getBoundingClientRect();
  const cRect = container.getBoundingClientRect();
  const cs = getComputedStyle(container);
  const borderL = parseFloat(cs.borderLeftWidth) || 0;
  const borderR = parseFloat(cs.borderRightWidth) || 0;
  const borderT = parseFloat(cs.borderTopWidth) || 0;
  const containerWidth = cRect.width - borderL - borderR;
  if (containerWidth <= 0) return null;
  const originX = cRect.left + borderL;
  const originY = cRect.top + borderT;
  return {
    left: labelRect.left - originX + container.scrollLeft,
    width: labelRect.width,
    bottom: tabRect.bottom - originY + container.scrollTop,
    containerWidth,
  };
}

/** Place `line` directly under `tab`'s label text. Slides in CSS --dur-line when `slide` is true and the line was
 *  already shown; jumps on first draw, keyboard pick, resize, or font load. */
function placeTabLine(
  line: HTMLElement,
  tab: HTMLElement | null,
  slide: boolean,
  options: PlaceTabLineOptions,
): void {
  if (!tab) {
    line.dataset.on = 'false';
    return;
  }
  const container = (line.offsetParent as HTMLElement | null) ?? line.parentElement;
  if (!container) {
    line.dataset.on = 'false';
    return;
  }
  const box = measureTabLabel(tab, container, options.labelSelector);
  if (!box || box.width <= 0 || box.containerWidth <= 0) {
    line.dataset.on = 'false';
    return;
  }
  const lineCs = getComputedStyle(line);
  const baseWidth = parseFloat(lineCs.width) || box.containerWidth;
  if (baseWidth <= 0) {
    line.dataset.on = 'false';
    return;
  }
  const scale = box.width / baseWidth;
  const jump = !slide || line.dataset.on !== 'true';
  if (jump) line.style.transition = 'none';
  if (options.axis === 'x') {
    line.style.transform = `translateX(${box.left}px) scaleX(${scale})`;
  } else {
    const lineHeight = line.offsetHeight || parseFloat(lineCs.height) || 2;
    line.style.transform = `translate(${box.left}px, ${box.bottom - lineHeight}px) scaleX(${scale})`;
  }
  line.dataset.on = 'true';
  if (jump) {
    void line.offsetWidth;  // commit the jump before the transition comes back
    line.style.transition = '';
  }
}

/** Keep a tab underline aligned with the active tab's label across tab changes, row/tab resizes, window resizes, and
 *  web font loading (`document.fonts.ready`). */
export function useTabLine(options: UseTabLineOptions): void {
  const {rowRef, lineRef, activeKey, slideRef, tabSelector, labelSelector, axis} = options;
  const latest = useRef(options);
  latest.current = options;

  useLayoutEffect(() => {
    const line = lineRef.current;
    if (line) {
      placeTabLine(line, latest.current.getActiveTab(), slideRef.current, {axis, labelSelector});
    }
    slideRef.current = false;
  }, [activeKey, axis, labelSelector, lineRef, slideRef]);

  useEffect(() => {
    const row = rowRef.current;
    if (!row) return undefined;
    let alive = true;
    const replace = (): void => {
      if (!alive || !lineRef.current) return;
      placeTabLine(lineRef.current, latest.current.getActiveTab(), false, {
        axis: latest.current.axis,
        labelSelector: latest.current.labelSelector,
      });
    };

    const resize = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(replace) : null;
    const observed = new Set<Element>();
    const syncObserved = (): void => {
      if (!resize) return;
      if (!observed.has(row)) {
        resize.observe(row);
        observed.add(row);
      }
      for (const el of row.querySelectorAll(`${tabSelector}, ${labelSelector}`)) {
        if (!observed.has(el)) {
          resize.observe(el);
          observed.add(el);
        }
      }
    };
    syncObserved();

    const mutate =
      typeof MutationObserver !== 'undefined'
        ? new MutationObserver(() => {
            syncObserved();
            replace();
          })
        : null;
    mutate?.observe(row, {childList: true, subtree: true});

    window.addEventListener('resize', replace);

    const fonts = typeof document !== 'undefined' ? document.fonts : undefined;
    if (fonts && typeof fonts.ready?.then === 'function') {
      void fonts.ready.then(replace);
    }
    fonts?.addEventListener?.('loadingdone', replace);

    return () => {
      alive = false;
      resize?.disconnect();
      mutate?.disconnect();
      window.removeEventListener('resize', replace);
      fonts?.removeEventListener?.('loadingdone', replace);
    };
  }, [rowRef, lineRef, tabSelector, labelSelector]);
}
