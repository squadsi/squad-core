# Next.js best practices

For React-only projects see `react.md`. This file covers Next.js-specific conventions.

## App Router vs Pages Router

- **New work** (Next 13.4+): App Router (`app/` directory). Server Components by default.
- **Existing Pages Router projects**: stay on Pages Router. DO NOT mix routers in the same project — pick one and commit.
- Detect via the project's directory: `app/` present → App Router. `pages/` present → Pages Router.

## File layout (App Router)

- **Routes**: `app/<route>/page.tsx`. Folder name is the URL segment.
- **Layouts**: `app/<route>/layout.tsx` — wraps every nested page in that route.
- **Loading / error / not-found**: `app/<route>/loading.tsx`, `error.tsx`, `not-found.tsx`. Co-located with the route.
- **API routes**: `app/api/<endpoint>/route.ts` — exports `GET`, `POST`, etc.
- **Server actions**: `'use server'` directive at the top of the file (or function). Mutations go here, not in API routes for App-Router-native flows.
- **Components**: `components/<Name>/index.tsx` — same pattern as plain React.
- **Lib / utilities**: `lib/<domain>.ts`.

## Server vs Client components

- **Server Components are the default** in App Router. They run on the server, can directly access DBs, and DO NOT ship JS to the client.
- **`'use client'` directive** at the top of any file that needs: state, effects, browser APIs, event handlers, or React Context.
- **Push `'use client'` as deep as possible** — a top-level layout marked `'use client'` makes the entire subtree client-rendered.
- **Pass server data DOWN** through props from server components to client components. Never the reverse.

## Data fetching

- **Server Components**: `await fetch(...)` directly. Next.js dedupes and caches automatically.
- **Cache control**: `fetch(url, { cache: 'no-store' })` for dynamic, `next: { revalidate: 60 }` for ISR-like.
- **Client Components**: TanStack Query (React Query) for client-side fetching. Never raw `useEffect(fetch)`.
- **Server Actions** for form submissions and mutations — type-safe, progressively enhanced, no client JS required for the happy path.

## Routing & navigation

- `Link` component for internal navigation — never `<a href="/...">` for app routes.
- `useRouter()` from `next/navigation` (App Router) or `next/router` (Pages Router) — different modules, don't import the wrong one.
- **Dynamic routes**: `app/blog/[slug]/page.tsx` — params arrive as `{ params: { slug } }`.
- **Catch-all**: `app/blog/[...rest]/page.tsx`. Optional catch-all: `[[...rest]]`.

## Styling

- **CSS Modules** (`*.module.css`) — first choice, scoped, zero-runtime.
- **Tailwind** — fully supported, configure in `tailwind.config.ts`.
- **CSS-in-JS** — works but loses Server Component benefits (forces client rendering). Avoid in App Router unless the existing project uses it everywhere.
- **Global styles**: `app/globals.css` imported in `app/layout.tsx`.

## Images & assets

- **`next/image`** for every image — handles lazy-loading, responsive sizes, format negotiation. Never raw `<img>` for project images.
- **`public/`** for static assets — referenced as absolute paths (`/logo.png`).
- **Fonts**: `next/font` for self-hosted Google Fonts and local fonts. Zero layout shift.

## API & data layer

- **Server-side environment variables**: `process.env.X` in server code. **Client-side**: must be prefixed `NEXT_PUBLIC_` to be available in the browser.
- **Database connections** in Server Components or Route Handlers — never in Client Components.
- **Auth**: `next-auth` (Auth.js) or Clerk. Don't roll your own session management.

## Performance

- **Streaming** with `Suspense` boundaries — wrap slow data fetches so the rest of the page renders fast.
- **Static generation** when possible: pages that don't read user-specific data should be statically rendered (no `cookies()`, no `headers()`, no `cache: 'no-store'`).
- **Bundle analysis**: `@next/bundle-analyzer` to spot large client-component dependencies.

## Common pitfalls — DO NOT do these

- ❌ Mixing App Router and Pages Router in the same project.
- ❌ `'use client'` at the top of every file — defeats Server Components entirely.
- ❌ `useEffect(fetch)` in Server Components (won't compile) or for server-fetchable data in Client Components.
- ❌ Importing `useRouter` from the wrong module (Pages vs App) — runtime error.
- ❌ Raw `<img>` instead of `next/image` for project images.
- ❌ Database queries in Client Components — security and bundle-size disaster.
- ❌ `process.env.SECRET_KEY` in Client Components without `NEXT_PUBLIC_` — undefined at runtime.
- ❌ Using `'use server'` in client-marked files — won't compile.
