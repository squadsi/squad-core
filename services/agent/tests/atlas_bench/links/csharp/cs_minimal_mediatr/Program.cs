var builder = WebApplication.CreateBuilder(args);
builder.Services.AddDbContext<TodoDb>();
var app = builder.Build();

app.MapGet("/todos", async (TodoDb db) => await db.Todos.ToListAsync());
app.MapPost("/todos", async (Todo todo, TodoDb db) =>
{
    db.Todos.Add(todo);
    await db.SaveChangesAsync();
    return Results.Created($"/todos/{todo.Id}", todo);
});
app.MapGet("/health", () => Results.Ok("ok"));
app.Run();
