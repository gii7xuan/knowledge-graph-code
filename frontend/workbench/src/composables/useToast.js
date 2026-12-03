import { ref } from 'vue';
const toasts = ref([]);
export function useToast() {
  function toast(message, tone = 'success') {
    const id = Date.now() + Math.random(); toasts.value.push({ id, message, tone });
    setTimeout(() => { toasts.value = toasts.value.filter(item => item.id !== id); }, 4500);
  }
  return { toasts, toast };
}
