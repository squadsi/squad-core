namespace Shop.Infrastructure;

public class ShopContext : IdentityDbContext<AppUser>
{
    public ShopContext(DbContextOptions<ShopContext> o) : base(o) { }
    public DbSet<Product> Products => Set<Product>();
    public DbSet<Order> Orders { get; set; }
    public DbSet<OrderLine> OrderLines { get; set; }
    public DbSet<Coupon> Coupons { get; set; }
}

public class Product { public int Id { get; set; } public string Sku { get; set; } public int Stock { get; set; } }
public class Order { public int Id { get; set; } public List<OrderLine> Lines { get; set; } }
public class OrderLine { public int Id { get; set; } public int ProductId { get; set; } }
public class Coupon { public int Id { get; set; } public string Code { get; set; } }
