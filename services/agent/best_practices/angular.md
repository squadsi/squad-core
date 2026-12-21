# Angular best practices

These rules apply to every Angular project SquadCode touches. They are loaded into the analyzer + planner context BEFORE the project's own CLAUDE.md, so a project can still override any rule by stating the override in its CLAUDE.md.

## Styles

- **Design tokens** (colors, typography, spacing, breakpoints) live in **SCSS** with CSS custom properties (`--mas-color-primary`, `--mas-spacing-md`). NEVER `.ts`. Token files belong in `src/styles/` or `src/app/shared/styles/` with the `.scss` extension.
- **Component styles** live in `<component-name>.component.scss` co-located with the component. Use `:host { ... }` to scope.
- **TypeScript files in styles directories** (`*.styles.ts`) are reserved for **type-safe class-list utilities** (e.g., Tailwind class compositions, conditional class helpers) — NOT for raw colors, spacing, or design tokens.
- **Tailwind**: extensions go in `tailwind.config.ts` under `theme.extend`. Do NOT create a separate `tailwind-extensions.ts` file.
- **Global styles**: `src/styles.scss` is the entry point. Imports go through `@use` (not `@import`, which is deprecated in Sass).

## File layout

- **Views / pages**: `src/app/views/<feature>/<feature>.component.{ts,html,scss}`.
- **Shared UI components**: `src/app/shared/components/<name>/<name>.component.{ts,html,scss}`.
- **Services**: `src/app/core/services/<domain>/<name>.service.ts`. Domain-grouped, never flat.
- **Models / interfaces**: `src/app/shared/models/interface/<name>.interface.ts` for TypeScript interfaces; `src/app/core/_models/<name>.ts` for runtime data classes.
- **Routing**: feature modules own their routing in `<feature>.module.ts` (NgModule projects) or via standalone routes config (Angular 14+).
- **Assets**: `src/assets/` is a pass-through copy bucket — vendored libraries, images, fonts. Do NOT bundler-process this directory.

## Naming

- **Files**: kebab-case (`course-card.component.ts`, `user.service.ts`).
- **Classes**: PascalCase (`CourseCardComponent`, `UserService`).
- **Selectors**: kebab-case with the project prefix (`app-course-card`, never `course-card`).
- **Test files**: `<name>.component.spec.ts` co-located with the source.

## Components

- **Prefer standalone components** (Angular 14+) for new work unless the existing project is module-based throughout. Match the surrounding pattern.
- `OnPush` change detection by default for new components — declare `changeDetection: ChangeDetectionStrategy.OnPush` in the `@Component` decorator.
- Use `input()` / `output()` signals (Angular 17.3+) over `@Input()` / `@Output()` decorators when the project is on Angular 17.3 or later.
- Track-by functions on every `@for` loop with a meaningful key — never the index.

## Forms

- **Reactive forms** for any form with validation, dynamic fields, or cross-field rules.
- Template-driven forms only for simple two-field inputs.
- `FormBuilder` injection over `new FormGroup({...})`.
- Validators: built-in (`Validators.required`, `Validators.email`) before custom; custom validators co-located with the feature module.

## RxJS / async

- Subscribe in templates with the `async` pipe — NEVER `.subscribe()` in component code without an explicit `takeUntilDestroyed()` or `takeUntil` guard.
- Prefer `signal()` + `computed()` + `effect()` over `BehaviorSubject` for new state when the project is on Angular 17+.
- `firstValueFrom()` instead of `.toPromise()` (deprecated).

## HTTP / interceptors

- All HTTP calls go through services, never directly from components.
- Auth/error interceptors registered in `app.config.ts` (standalone) or `AppModule.providers` (NgModule).
- Don't catch errors in services; let them propagate to a global error interceptor or the component's async-pipe error path.

## Testing

- Unit tests with Jasmine + Karma OR Jest (match the project's existing setup, do not introduce a second test runner).
- Component tests use `TestBed` with the actual component's standalone imports — no manual `imports: [Component]` for standalone components.
- Service tests mock dependencies via `provideHttpClientTesting()` for HTTP-touching services.

## Common pitfalls — DO NOT do these

- ❌ Adding `.ts` files for design tokens that should be SCSS.
- ❌ Creating `tailwind-extensions.ts` instead of editing `tailwind.config.ts`.
- ❌ Subscribing in `ngOnInit` without unsubscribing in `ngOnDestroy`.
- ❌ Using `any` for HTTP response types — type the response shape.
- ❌ Mixing template-driven and reactive forms in the same form.
- ❌ Importing from deep relative paths (`../../../shared/...`) when the project has a path alias configured.
- ❌ Using `*ngFor` without a track-by function on lists > 10 items.
- ❌ Modifying files in `src/assets/` for build reasons — that directory is pass-through.
