# React best practices

Apply to plain React (Vite, CRA) projects. For Next.js see `nextjs.md`.

## File layout

- **Components**: `src/components/<Name>/index.tsx` + `src/components/<Name>/<Name>.module.css` (or `.scss`).
- **Pages / routes**: `src/pages/` (router-driven) — match the project's existing router (React Router 6+ recommended).
- **Hooks**: `src/hooks/use<Name>.ts` — one hook per file, exported as named export.
- **State** (global): `src/store/` (Zustand / Redux Toolkit) or `src/context/` (Context API). Don't introduce a new state lib mid-project.
- **API calls**: `src/api/<domain>.ts` — typed wrappers around fetch / axios. Never raw `fetch` in components.

## Naming

- **Files**: components PascalCase (`CourseCard.tsx`), hooks camelCase with `use` prefix (`useAuth.ts`), utilities camelCase (`formatDate.ts`).
- **Components**: PascalCase, one component per file.
- **Hooks**: must start with `use` — React relies on this for the rules-of-hooks check.
- **Test files**: `<Name>.test.tsx` co-located with the source.

## Hooks rules

- Call hooks at the **top level** of the component or another hook. Never inside loops, conditions, or nested functions.
- **Dependency arrays**: include every reactive value the hook reads. ESLint's `react-hooks/exhaustive-deps` should be on.
- `useEffect` is for **side effects** (data fetching, subscriptions, manual DOM). For derived state use `useMemo`. For event handlers use `useCallback` only if the function is passed to a memoized child.
- `useState` initializers are functions when the initial value is expensive: `useState(() => computeExpensive())`.

## State management

- **Local state first**: `useState` and `useReducer` for component-scoped state.
- **Lift state up** before reaching for global state.
- **Global state**: Zustand for simple stores, Redux Toolkit for complex apps with time-travel debugging needs. Never bare Redux.
- **Server state**: TanStack Query (React Query) for anything fetched from an API — caches, retries, dedupes. Don't reinvent in `useEffect`.

## Styling

- **CSS Modules** (`*.module.css` / `*.module.scss`) for component-scoped styles.
- **Tailwind** if the project uses it — class names directly on elements; long class lists split via `clsx` or `tailwind-merge`.
- **CSS-in-JS** (Emotion, styled-components) only if the project already uses it — don't introduce a third styling system.
- Design tokens: CSS custom properties (`--color-primary`) defined in a global stylesheet.

## TypeScript

- **No `any`** in new code. Use `unknown` for truly dynamic values, then narrow.
- **Component props**: explicit interface above the component, not inline.
- **Event handlers**: typed via React's built-ins (`React.MouseEvent<HTMLButtonElement>`, never `any`).
- **`as` casts** only at trust boundaries (type guards or after schema validation). Never to silence errors.

## Performance

- `React.memo` only after profiling shows the component is re-rendering needlessly. Premature memoization adds noise without measurable wins.
- `useMemo` / `useCallback` on values/functions passed to memoized children. Otherwise overhead > benefit.
- Lists with `key` — never `key={index}` on dynamic lists; use a stable ID.
- Code-split routes with `React.lazy` + `Suspense`.

## Testing

- **React Testing Library** + **Vitest** (Vite projects) or **Jest** (CRA / Webpack projects). Match the existing setup.
- Query priorities: `getByRole` > `getByLabelText` > `getByText` > `getByTestId` (last resort).
- **Avoid** `getByTestId` for things a real user can find — that's an accessibility smell.
- Mock at the network layer (MSW) for API tests, not at the function level.

## Common pitfalls — DO NOT do these

- ❌ `useEffect` for data derivation — use `useMemo` or compute inline.
- ❌ Mutating state directly: `arr.push(x)` then `setArr(arr)`. Always create a new array/object.
- ❌ Setting state in render without a guard — infinite render loop.
- ❌ Inline object/array literals as props to memoized children — defeats the memo.
- ❌ Wrapping every function in `useCallback` — measurable overhead, no benefit unless passed to memo'd children.
- ❌ `index` as `key` on lists that reorder, filter, or insert.
- ❌ Storing duplicate state (server data in both Redux and component state) — single source of truth.
