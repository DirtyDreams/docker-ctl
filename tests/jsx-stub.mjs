/** jsx/jsxs jako zwykłe obiekty — testy czytają propsy, nie renderują. */
export const jsx = (type, props, key) => ({ type, props: props || {}, key })
export const jsxs = jsx
export const Fragment = 'Fragment'
