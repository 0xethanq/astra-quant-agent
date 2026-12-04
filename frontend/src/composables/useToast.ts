/** 全局轻提示服务（App.vue 挂载 <ToastHost />；支持 duration=0 常驻及悬停/聚焦暂停计时） */
import { ref, readonly } from 'vue';

export type ToastKind = 'ok' | 'err' | 'warn' | 'info';

export interface ToastItem {
  id: number;
  kind: ToastKind;
  title: string;
  desc?: string;
  /** 毫秒；0 = 不自动消失 */
  duration: number;
}

const items = ref<ToastItem[]>([]);
const timers = new Map<number, ReturnType<typeof setTimeout>>();
const deadline = new Map<number, number>();
const leftMs = new Map<number, number>();
let seq = 0;
let paused = false;

const DEFAULT_MS: Record<ToastKind, number> = { ok: 3200, err: 6000, warn: 3200, info: 3200 };

function forget(id: number) {
  const h = timers.get(id);
  if (h !== undefined) clearTimeout(h);
  timers.delete(id);
  deadline.delete(id);
  leftMs.delete(id);
}

/** 按「剩余时间」上计时器；duration 为 0 表示常驻，不上计时器。 */
function arm(it: ToastItem) {
  const left = leftMs.get(it.id) ?? it.duration;
  if (left <= 0) return;
  deadline.set(it.id, Date.now() + left);
  timers.set(it.id, setTimeout(() => dismiss(it.id), left));
}

function push(kind: ToastKind, title: string, desc?: string, duration?: number): number {
  const id = ++seq;
  const ttl = duration === undefined ? DEFAULT_MS[kind] : duration;
  const it: ToastItem = { id, kind, title, desc, duration: ttl };
  items.value.push(it);
  leftMs.set(id, ttl);
  // 同屏最多 4 条，超出丢最旧
  if (items.value.length > 4) {
    for (const dropped of items.value.splice(0, items.value.length - 4)) forget(dropped.id);
  }
  if (!paused) arm(it);
  return id;
}

function dismiss(id: number) {
  forget(id);
  const i = items.value.findIndex((x) => x.id === id);
  if (i >= 0) items.value.splice(i, 1);
}

/** 暂停所有倒计时（鼠标移入提示区 / 焦点进入时调用）。 */
function pause() {
  if (paused) return;
  paused = true;
  for (const [id, h] of [...timers]) {
    clearTimeout(h);
    timers.delete(id);
    leftMs.set(id, Math.max(0, (deadline.get(id) ?? 0) - Date.now()));
  }
}

/** 恢复倒计时（鼠标移出 / 焦点离开时调用）；暂停期间已到期的立即消失。 */
function resume() {
  if (!paused) return;
  paused = false;
  for (const it of items.value) {
    if (timers.has(it.id)) continue;
    if (it.duration > 0 && (leftMs.get(it.id) ?? it.duration) <= 0) dismiss(it.id);
    else arm(it);
  }
}

export function useToast() {
  return {
    items: readonly(items),
    /** `duration` 省略用默认（ok/warn/info 3200ms，err 6000ms）；传 0 = 不自动消失。 */
    ok: (title: string, desc?: string, duration?: number) => push('ok', title, desc, duration),
    err: (title: string, desc?: string, duration?: number) => push('err', title, desc, duration),
    warn: (title: string, desc?: string, duration?: number) => push('warn', title, desc, duration),
    info: (title: string, desc?: string, duration?: number) => push('info', title, desc, duration),
    dismiss,
    pause,
    resume,
  };
}
