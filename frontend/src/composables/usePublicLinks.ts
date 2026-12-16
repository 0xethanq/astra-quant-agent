import { useRoute } from 'vue-router';
import { editionState } from '../config/edition';
import { trackEvent } from '../utils/analytics';

export function usePublicLinks() {
  const route = useRoute();

  function publicHref(href: string, slot: string) {
    if (!href || !route.meta.isPublic) return href;
    try {
      const url = new URL(href);
      if (url.protocol !== 'https:' && url.protocol !== 'http:') return '';
      url.searchParams.set('utm_source', editionState.edition);
      url.searchParams.set('utm_medium', route.path.slice(1) || 'home');
      url.searchParams.set('utm_campaign', slot);
      return url.href;
    } catch {
      return '';
    }
  }

  function externalClick(slot: string) {
    if (route.meta.isPublic) trackEvent('external_click', { target: slot, placement: route.path });
  }

  return { publicHref, externalClick };
}
