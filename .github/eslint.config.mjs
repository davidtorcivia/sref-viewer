// Only what breaks at run time: names that do not exist, unreachable or mistaken code
const browser = 'window document location navigator history localStorage sessionStorage fetch setTimeout clearTimeout setInterval clearInterval requestAnimationFrame cancelAnimationFrame performance console alert prompt confirm URL URLSearchParams Response Headers caches AbortController AbortSignal ResizeObserver IntersectionObserver MutationObserver matchMedia getComputedStyle innerWidth innerHeight scrollY scrollX scrollTo devicePixelRatio btoa atob Image Notification CustomEvent Event Blob Node Element HTMLElement ImageData OffscreenCanvas createImageBitmap DecompressionStream TextDecoder parent top self screen crypto queueMicrotask structuredClone Option Path2D WebGL2RenderingContext';
const as = (names, v = 'readonly') => Object.fromEntries(names.split(' ').map(n => [n, v]));
const rules = { 'no-undef': 'error', 'no-dupe-keys': 'error', 'no-unreachable': 'error', 'no-const-assign': 'error', 'no-unused-vars': ['error', { args: 'none', caughtErrors: 'none', ignoreRestSiblings: true }] };

export default [
    { files: ['frontend/js/*.js'], languageOptions: { sourceType: 'module', globals: as(`${browser} Chart maplibregl`) }, rules },
    { files: ['frontend/sw.js'], languageOptions: { sourceType: 'script', globals: as(`${browser} clients`) }, rules },
    { files: ['backend/*.js'], languageOptions: { sourceType: 'commonjs', globals: as('process Buffer __dirname console fetch URL URLSearchParams AbortSignal setTimeout clearTimeout setInterval setImmediate Response Headers performance') }, rules },
];
