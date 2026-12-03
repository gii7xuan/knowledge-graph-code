import { onMounted, onUnmounted } from 'vue';
export function usePolling(callback, interval = 2000) {
  let timer, disposed = false, busy = false, enabled = true, refreshRequested = false;
  async function refresh() {
    clearTimeout(timer);
    if (disposed || busy || document.hidden) return;
    busy = true;
    try { enabled = (await callback()) !== false; }
    finally {
      busy = false;
      if (refreshRequested) {
        refreshRequested = false;
        enabled = true;
        if (!disposed && !document.hidden) timer = setTimeout(refresh, 0);
      } else if (!disposed && enabled && !document.hidden) {
        timer = setTimeout(refresh, interval);
      }
    }
  }
  function resume() {
    enabled = true;
    if (busy) { refreshRequested = true; return; }
    return refresh();
  }
  function visibility() { clearTimeout(timer); if (!document.hidden && enabled) refresh(); }
  onMounted(() => { document.addEventListener('visibilitychange', visibility); refresh(); });
  onUnmounted(() => { disposed = true; clearTimeout(timer); document.removeEventListener('visibilitychange', visibility); });
  return { refresh: resume };
}
