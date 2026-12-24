/* A deeply reactive copy of `value`, for tests that change a prop's object
 * after mount (runes work only in .svelte and .svelte.ts files). */
export function reactive<T extends object>(value: T): T {
  const state = $state(value);
  return state;
}
