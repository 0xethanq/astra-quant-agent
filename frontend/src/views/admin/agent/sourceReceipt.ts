import type { AgentRichCardPayload } from './agentLogic';

type Check = { command: string[]; folder: string; elapsed_ms: number; exit_code: number };
export type SourceReceipt = { status: 'checks_passed' | 'checks_failed'; checked_at: string; checks: Check[] };

const encode = (value: string) => new TextEncoder().encode(value);

function unhex(value: string, length: number) {
  if (typeof value !== 'string' || value.length !== length * 2 || !/^[0-9a-f]+$/i.test(value)) {
    throw new Error('Invalid receipt encoding');
  }
  return Uint8Array.from(value.match(/../g)!, pair => parseInt(pair, 16));
}

async function digest(value: string) {
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', encode(value)));
  return Array.from(bytes, x => x.toString(16).padStart(2, '0')).join('');
}

// The trust anchor comes from the site configuration, never from a task or receipt.
export async function verifySourceReceipt(card: AgentRichCardPayload, keyHex: string, raw: string): Promise<SourceReceipt> {
  if (raw.length > 65536 || card.kind !== 'source_patch' || card.status !== 'draft') {
    throw new Error('Invalid source task');
  }
  const { payload, signature } = JSON.parse(raw);
  const key = await crypto.subtle.importKey('raw', unhex(keyHex, 32), 'Ed25519', false, ['verify']);
  if (typeof payload !== 'string' || !await crypto.subtle.verify('Ed25519', key, unhex(signature, 64), encode(payload))) {
    throw new Error('Invalid signature');
  }
  const r = JSON.parse(payload);
  const validCheck = (c: Check) => Array.isArray(c.command) && c.command.length > 0
    && c.command.every(v => typeof v === 'string') && typeof c.folder === 'string'
    && Number.isInteger(c.exit_code) && Number.isSafeInteger(c.elapsed_ms) && c.elapsed_ms >= 0;
  if (r.format !== 'astra-checks-v1' || r.deployed !== false || r.revision !== card.revision
    || r.task_sha256 !== await digest(JSON.stringify(card, null, 2)) || r.patch_sha256 !== await digest(card.patch)
    || JSON.stringify(r.files) !== JSON.stringify(Object.keys(card.files).sort())
    || !Array.isArray(r.checks) || !r.checks.length || !r.checks.every(validCheck)
    || r.status !== (r.checks.every((c: Check) => c.exit_code === 0) ? 'checks_passed' : 'checks_failed')) {
    throw new Error('Mismatched receipt');
  }
  return r;
}
