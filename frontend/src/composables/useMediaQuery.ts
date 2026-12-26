/** Reactive matchMedia composable with SSR/test-safe fallback and automatic cleanup. */
import { onBeforeUnmount, ref, type Ref } from 'vue';

export function useMediaQuery(query: string): Ref<boolean> {
  const mql =
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(query)
      : null;
  const matches = ref(Boolean(mql?.matches));

  if (mql) {
    const onChange = (event: MediaQueryListEvent) => {
      matches.value = event.matches;
    };
    if (typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', onChange);
      onBeforeUnmount(() => mql.removeEventListener('change', onChange));
    } else if (typeof mql.addListener === 'function') {
      mql.addListener(onChange);
      onBeforeUnmount(() => mql.removeListener(onChange));
    }
  }

  return matches;
}
