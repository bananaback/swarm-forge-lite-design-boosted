/**
 * Tiny reactive store (no external state library).
 *
 * - `getState()` / `setState()` / `subscribe()` are the whole API.
 * - State values are immutable snapshots by convention: every update replaces
 *   the state object so `useSyncExternalStore` sees a new reference.
 * - Listeners are notified synchronously once per committed state change.
 *   Batching/coalescing lives in `watchStore.ts` (SSE bursts commit once).
 */

export type Listener = () => void;
export type Unsubscribe = () => void;
export type EqualityFn<T> = (a: T, b: T) => boolean;

/** Minimal readable store surface accepted by React hooks / selectors. */
export interface ReadableStore<T> {
  getState: () => T;
  subscribe: (listener: Listener) => Unsubscribe;
}

/** Writable store: readable surface plus synchronous updates and cached select. */
export interface Store<T> extends ReadableStore<T> {
  setState: (updater: T | ((prev: T) => T)) => void;
  select: <S>(selector: (state: T) => S, isEqual?: EqualityFn<S>) => S;
}

/**
 * Create a tiny synchronous store.
 *
 * @param initial - initial state snapshot.
 * @param options.isEqual - equality used to skip no-op updates (default `Object.is`).
 */
export function createStore<T>(
  initial: T,
  options: { isEqual?: EqualityFn<T> } = {},
): Store<T> {
  let state = initial;
  const listeners = new Set<Listener>();
  const isEqual = options.isEqual ?? Object.is;

  const getState = (): T => state;

  const setState = (updater: T | ((prev: T) => T)): void => {
    const next =
      typeof updater === "function"
        ? (updater as (prev: T) => T)(state)
        : updater;
    if (isEqual(state, next)) return;
    state = next;
    // Snapshot listeners so (un)subscribing during notification is safe.
    for (const listener of [...listeners]) listener();
  };

  const subscribe = (listener: Listener): Unsubscribe => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };

  // Single-slot memo for non-React callers that select the same slice often.
  let lastSelectSelector: ((state: T) => unknown) | null = null;
  let lastSelectState: T | undefined;
  let lastSelectValue: unknown;

  const select = <S>(selector: (state: T) => S, eq: EqualityFn<S> = Object.is): S => {
    if (lastSelectSelector === selector && lastSelectState === state) {
      return lastSelectValue as S;
    }
    const next = selector(state);
    if (
      lastSelectSelector === selector &&
      lastSelectState !== undefined &&
      eq(lastSelectValue as S, next)
    ) {
      lastSelectState = state;
      return lastSelectValue as S;
    }
    lastSelectSelector = selector;
    lastSelectState = state;
    lastSelectValue = next;
    return next;
  };

  return { getState, setState, subscribe, select };
}
