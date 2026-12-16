import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * Sizes a tabbed container to its tallest panel, so switching tabs never moves
 * the triggers out from under the pointer.
 *
 * Every panel is measured, including the ones not on screen: the caller renders
 * the inactive ones inside a zero-height layer and passes each through
 * `measuredPanelProps(key)`. Measuring only what has been *shown* would still let
 * the dialog grow the first time a taller tab is opened.
 *
 * Heights are tracked per panel rather than as a running maximum, so a panel that
 * shrinks (a badge removed) releases the space instead of pinning the dialog to a
 * height nothing needs any more.
 */
/**
 * `offsetHeight`, not `getBoundingClientRect()`: a dialog opens under a
 * `zoom-in-95` animation, and a rect measured mid-zoom comes back 5% short —
 * enough to leave the container a few pixels under the tallest panel until the
 * user switches tabs and forces a re-measure. `offsetHeight` ignores transforms,
 * so the first measurement is already the final one.
 */
const panelHeight = (el: HTMLElement) => el.offsetHeight

/**
 * @param floor Minimum height in px, held even while every panel is shorter.
 *
 * For a dialog whose panels GROW as they are filled in: the tallest-panel rule
 * only reacts once the content exists, so configuring one step by step resized the
 * box at each step — the dropdowns that appear after a dataset is picked, then the
 * rows that appear after that. Reserving the settled height up front means the
 * dialog is laid out once, at the size it will end up at.
 */
export function useTallestPanel(floor = 0) {
  const [heights, setHeights] = useState<Record<string, number>>({})
  const observers = useRef(new Map<string, ResizeObserver>())

  /** Ref factory for one measured panel. Keyed, since panels mount and unmount. */
  const measuredPanelProps = useCallback((key: string) => ({
    // A callback ref, not a stored one: the element is replaced whenever the tab
    // changes, and an observer bound once would keep watching the detached node.
    ref: (el: HTMLDivElement | null) => {
      observers.current.get(key)?.disconnect()
      if (!el) {
        observers.current.delete(key)
        return
      }
      const measure = () => {
        const h = panelHeight(el)
        setHeights((prev) => (prev[key] === h ? prev : { ...prev, [key]: h }))
      }
      measure()
      const observer = new ResizeObserver(measure)
      observer.observe(el)
      observers.current.set(key, observer)
    },
  }), [])

  useEffect(() => {
    const registry = observers.current
    return () => {
      registry.forEach((o) => o.disconnect())
      registry.clear()
    }
  }, [])

  const tallest = Math.max(0, floor, ...Object.values(heights))

  // `minHeight`, so a caller that leaves its active panel in normal flow still gets
  // at least the tallest panel's height. A caller that positions EVERY panel
  // absolutely — the only way the container's size stops tracking the active panel —
  // gets its whole height from here, and `minHeight` is what sets it.
  return {
    containerProps: { style: { minHeight: tallest || undefined } },
    measuredPanelProps,
    tallest,
  }
}
