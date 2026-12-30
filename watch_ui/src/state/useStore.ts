/**
 * React bindings for the tiny store: `useSyncExternalStore` + selector slice
 * subscriptions. A component re-renders only when its selected slice changes
 * (reference equality by default, or a custom equality such as `shallowEqual`).
 */

import { useCallback, useRef, useSyncExternalStore } from "react";
import type { EqualityFn, ReadableStore } from "./store";
import { watchStore, type WatchState } from "./watchStore";

/**
 * Subscribe to one selected slice of a store.
 *
 * The selector result is cached per state snapshot so `getSnapshot` is
 * referentially stable across renders; when the store commits a new state but
 * the selected value is equal (default `Object.is`), the previous value is
 * reused and React skips the re-render.
 */
export interface SelectorCache<T, S> {
  state: T;
  selector: (state: T) => S;
  value: S;
}

/**
 * Pure selector-cache resolver (exported for unit tests).
 *
 * - Same state + same selector identity -> cached value.
 * - Different selector identity (even with unchanged store state) -> recompute,
 *   so selectors depending on props/local state never return a stale slice.
 * - New value equal to the previous value (default `Object.is`) -> reuse the
 *   previous reference so React skips the re-render.
 */
export function resolveSelectorSnapshot<T, S>(
  cache: SelectorCache<T, S> | null,
  state: T,
  selector: (state: T) => S,
  isEqual: EqualityFn<S> = Object.is,
): { cache: SelectorCache<T, S>; value: S } {
  if (cache !== null && cache.state === state && cache.selector === selector) {
    return { cache, value: cache.value };
  }
  const value = selector(state);
  if (cache !== null && isEqual(cache.value, value)) {
    return { cache: { state, selector, value: cache.value }, value: cache.value };
  }
  return { cache: { state, selector, value }, value };
}

export function useStore<T, S>(
  store: ReadableStore<T>,
  selector: (state: T) => S,
  isEqual: EqualityFn<S> = Object.is,
): S {
  const cacheRef = useRef<SelectorCache<T, S> | null>(null);
  const selectorRef = useRef(selector);
  selectorRef.current = selector;
  const isEqualRef = useRef(isEqual);
  isEqualRef.current = isEqual;

  const getSnapshot = useCallback((): S => {
    const resolved = resolveSelectorSnapshot(
      cacheRef.current,
      store.getState(),
      selectorRef.current,
      isEqualRef.current,
    );
    cacheRef.current = resolved.cache;
    return resolved.value;
  }, [store]);

  const subscribe = useCallback(
    (onStoreChange: () => void) => store.subscribe(onStoreChange),
    [store],
  );

  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/** Subscribe to a slice of the global watch store. */
export function useWatchStore<S>(
  selector: (state: WatchState) => S,
  isEqual: EqualityFn<S> = Object.is,
): S {
  return useStore(watchStore, selector, isEqual);
}

/** Shallow object equality for selector results that build small objects. */
export function shallowEqual<T>(a: T, b: T): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== "object" || a === null || typeof b !== "object" || b === null) {
    return false;
  }
  const aRecord = a as Record<string, unknown>;
  const bRecord = b as Record<string, unknown>;
  const aKeys = Object.keys(aRecord);
  const bKeys = Object.keys(bRecord);
  if (aKeys.length !== bKeys.length) return false;
  for (const key of aKeys) {
    if (!Object.prototype.hasOwnProperty.call(bRecord, key)) return false;
    if (!Object.is(aRecord[key], bRecord[key])) return false;
  }
  return true;
}
