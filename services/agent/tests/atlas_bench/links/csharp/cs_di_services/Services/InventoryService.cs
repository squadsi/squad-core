namespace Shop.Services;

public interface IInventoryService
{
    Task Reserve(int productId, int qty);
    Task<int> Available(int productId);
}

public class InventoryService : IInventoryService
{
    private readonly ShopContext _ctx;
    public InventoryService(ShopContext ctx) => _ctx = ctx;

    public async Task Reserve(int productId, int qty)
    {
        await _ctx.Products.Where(p => p.Id == productId)
            .ExecuteUpdateAsync(s => s.SetProperty(p => p.Stock, p => p.Stock - qty));
    }

    public async Task<int> Available(int productId)
    {
        var p = await _ctx.Products.FindAsync(productId);
        return p.Stock;
    }
}

// a second implementation that is NOT registered in DI - must not be followed
public class FakeInventoryService : IInventoryService
{
    private readonly ShopContext _ctx;
    public FakeInventoryService(ShopContext ctx) { _ctx = ctx; }
    public Task Reserve(int productId, int qty) { _ctx.Coupons.Add(new Coupon()); return Task.CompletedTask; }
    public Task<int> Available(int productId) => _ctx.Coupons.CountAsync();
}
