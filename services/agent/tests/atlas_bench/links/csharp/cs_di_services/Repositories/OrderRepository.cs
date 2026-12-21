namespace Shop.Repositories;

public interface IOrderRepository
{
    Task<Order> GetWithLinesAsync(int id);
    Task AddAsync(Order order);
}

public class OrderRepository : IOrderRepository
{
    private readonly ShopContext _context;
    public OrderRepository(ShopContext context) { _context = context; }

    public async Task<Order> GetWithLinesAsync(int id)
    {
        return await _context.Orders.Include(o => o.Lines).SingleAsync(o => o.Id == id);
    }

    public async Task AddAsync(Order order)
    {
        await _context.Orders.AddAsync(order);
        await _context.SaveChangesAsync();
    }
}
