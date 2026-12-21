public class TodoDb : DbContext
{
    public DbSet<Todo> Todos => Set<Todo>();
    public DbSet<Tag> Tags => Set<Tag>();
}
public class Todo { public int Id { get; set; } public string Title { get; set; } }
public class Tag { public int Id { get; set; } public string Label { get; set; } }
