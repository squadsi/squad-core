namespace Catalog
{
    public class CatalogDb : DbContext
    {
        public DbSet<Product> Products { get; set; }
        public DbSet<Category> Categories { get; set; }
    }

    [Table("catalog_products")]
    public class Product { public int Id { get; set; } public string Title { get; set; } public bool Featured { get; set; } }

    public class Category { public int Id { get; set; } public string Name { get; set; } }
}
