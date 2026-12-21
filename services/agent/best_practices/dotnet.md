# .NET / C# best practices

Apply to ASP.NET Core, .NET 6/7/8/9, and EF Core projects.

## Project structure

- **Controllers**: `Controllers/<Domain>Controller.cs`. Thin controllers — delegate to services for everything except request/response shaping.
- **Services**: `Services/<Domain>/<Name>Service.cs` (interface in `Services/<Domain>/I<Name>Service.cs`).
- **Models / DTOs**: `Models/<Domain>/<Name>.cs` for entities; `Models/Dto/<Name>Dto.cs` for request/response shapes. Never expose entities through the API.
- **Migrations**: `Migrations/` (auto-generated). Never edit migration files by hand after they've shipped.
- **Configuration**: `appsettings.json` for shared, `appsettings.Development.json` / `appsettings.Production.json` for env-specific. NEVER commit secrets — use User Secrets (dev) or environment variables (prod).

## Naming

- **PascalCase** for: classes, methods, public properties, public fields.
- **camelCase** for: local variables, private fields with leading underscore (`_userService`).
- **Files**: PascalCase, one public class per file, file name matches the class.
- **Async methods** end in `Async`: `GetUserAsync`, never `GetUser` returning Task.
- **Interfaces** prefixed with `I`: `IUserService`, `IRepository`.

## Async / await

- **Every** I/O method is async — DB calls, HTTP, file I/O. Never `Task.Result` or `.Wait()` (deadlock risk).
- **`ConfigureAwait(false)`** in library code; not needed in ASP.NET Core controllers/services (no SynchronizationContext).
- Pass `CancellationToken` through every async method down the call chain. Plumbing it later is hard.

## Dependency injection

- All services registered in `Program.cs` (or `Startup.cs` for older projects).
- **Scoped** by default for services that hold state per request (e.g., DbContext, repositories).
- **Singleton** only for stateless infrastructure (HttpClientFactory wrappers, caches).
- **Transient** for lightweight stateless helpers — but prefer scoped if unsure.
- Constructor injection ONLY. No service locator, no `IServiceProvider.GetService` in business code.

## EF Core

- `DbContext` is **scoped** — one per request. Never store a DbContext in a singleton.
- **Async queries**: `ToListAsync`, `FirstOrDefaultAsync`, `AnyAsync`. Never sync overloads in a request path.
- `AsNoTracking()` for read-only queries — measurable perf win on large result sets.
- **Migrations**: `dotnet ef migrations add <Name>` before merging schema changes. Never `Database.EnsureCreated()` in production.
- **Eager loading**: `Include` / `ThenInclude` explicitly; don't rely on lazy loading proxies.

## Nullable reference types

- Project file should have `<Nullable>enable</Nullable>`. New projects default to enabled in .NET 6+.
- Annotate every public API surface — `string?`, `User?`. Don't paper over with `!` (null-forgiving operator) unless you can prove the runtime invariant in a comment.

## Validation

- DTOs use **DataAnnotations** (`[Required]`, `[StringLength(100)]`) OR **FluentValidation** — pick one per project, don't mix.
- Validate at the controller boundary; never let invalid data into a service.
- Return **400 Bad Request** with a `ValidationProblemDetails` body for failed validation, not 500.

## Logging

- `ILogger<T>` injected per class — never `Console.WriteLine` or `static Logger`.
- **Structured logging**: `_logger.LogInformation("User {UserId} signed in from {Ip}", userId, ip);` — never string-interpolate the message template.
- Levels: `Debug` for trace, `Information` for routine events, `Warning` for recoverable issues, `Error` for actionable failures.

## Testing

- `xUnit` is the default for new projects (NUnit OK if the project already uses it; don't mix).
- **Unit tests** mock dependencies via `Moq` or `NSubstitute`.
- **Integration tests** use `WebApplicationFactory<TStartup>` for in-process HTTP testing against a test DB (SQLite in-memory or a Postgres testcontainer).
- Test names: `Method_Scenario_ExpectedResult` (e.g., `GetUser_NotFound_Returns404`).

## Common pitfalls — DO NOT do these

- ❌ `Task.Result` or `.Wait()` in async code.
- ❌ Returning entities directly from controllers — always DTO-map.
- ❌ Catching `Exception` and logging without rethrowing or returning a structured error.
- ❌ `string` for IDs that should be `Guid` (or `int` if the schema dictates).
- ❌ Mixing sync and async EF Core calls in the same scope.
- ❌ `using var` on a DbContext you're going to pass to another async method.
- ❌ Storing connection strings in `appsettings.json` — use User Secrets / env vars.
