/** Hooki jako no-op: funkcje mapujące są czyste i nie wołają hooków. */
export const useCallback = fn => fn
export const useEffect = () => {}
export const useState = init => [typeof init === 'function' ? init() : init, () => {}]
export const useMemo = fn => fn()
export const useRef = v => ({ current: v })
