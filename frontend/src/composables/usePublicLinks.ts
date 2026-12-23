import { useRoute } from 'vue-router';
import { editionState } from '../config/edition';
import { trackEvent } from '../utils/analytics';

/** Only promo/referral/TradeSkill growth links carry UTM parameters; repo/docs links stay clean. */
const PROMO_SLOT_RE = /(invite|rebate|skills|guide)/i;

export function usePublicLinks() {
  const route = useRoute();

  function publicHref(href: string, slot: string, options?: { utm?: boolean }) {
    if (!href) return href;
    try {
      const url = new URL(href);
      if (url.protocol !== 'https:' && url.protocol !== 'http:') return '';
      const shouldAddUtm = options?.utm ?? PROMO_SLOT_RE.test(slot);
      if (route.meta.isPublic && shouldAddUtm) {
        url.searchParams.set('utm_source', editionState.edition);
        url.searchParams.set('utm_medium', route.path.slice(1) || 'home');
        url.searchParams.set('utm_campaign', slot);
      }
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
