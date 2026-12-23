/**
 * Safe post-login redirect validation for the admin console.
 * Only same-origin relative paths under `/admin/` (excluding `/admin/login`) are permitted.
 */
export const DEFAULT_ADMIN_HOME = '/admin/agent'

export function sanitizeAdminRedirect(raw: unknown): string {
  const candidate = Array.isArray(raw) ? raw[0] : raw
  if (typeof candidate !== 'string') return DEFAULT_ADMIN_HOME
  const value = candidate.trim()
  if (!value) return DEFAULT_ADMIN_HOME
  // Must start strictly with `/admin/` and never allow protocol-relative `//`, backslashes, or control chars.
  if (!value.startsWith('/admin/')) return DEFAULT_ADMIN_HOME
  if (value.startsWith('//') || value.includes('\\') || /[\u0000-\u001f\u007f]/.test(value)) {
    return DEFAULT_ADMIN_HOME
  }
  const pathOnly = value.split(/[?#]/, 1)[0].replace(/\/+$/, '') || '/'
  if (pathOnly === '/admin/login' || pathOnly.startsWith('/admin/login/')) {
    return DEFAULT_ADMIN_HOME
  }
  return value
}
