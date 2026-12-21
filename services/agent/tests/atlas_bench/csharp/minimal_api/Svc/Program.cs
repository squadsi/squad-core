var builder = WebApplication.CreateBuilder(args);
var app = builder.Build();

app.MapGet("/health", () => Results.Ok("ok"));

var api = app.MapGroup("/api");
var users = api.MapGroup("users").RequireAuthorization();
users.MapGet("/", UserEndpoints.GetAll);
users.MapGet("/{id:int}", UserEndpoints.GetById);
users.MapPost("/", UserEndpoints.Create).WithName("CreateUser");

app.MapMethods("/legacy", new[] { "GET", "HEAD" }, () => "legacy");
app.MapGroup("/v2").MapDelete("/items/{id}", (int id) => Results.NoContent());

// app.MapGet("/commented-out", () => "never");
app.Run();
