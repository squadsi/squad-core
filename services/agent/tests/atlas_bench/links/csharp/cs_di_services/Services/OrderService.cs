namespace Shop.Services;

public interface IOrderService
{
    Task<OrderDto> GetOrder(int id);
    Task PlaceOrder(OrderDto dto);
}

public class OrderService : IOrderService
{
    private readonly IOrderRepository _orders;
    private readonly IInventoryService _inventory;
    private readonly IMapper _mapper;

    public OrderService(IOrderRepository orders, IInventoryService inventory, IMapper mapper)
    {
        _orders = orders;
        _inventory = inventory;
        _mapper = mapper;
    }

    public async Task<OrderDto> GetOrder(int id)
    {
        var order = await _orders.GetWithLinesAsync(id);
        return _mapper.Map<OrderDto>(order);
    }

    public async Task PlaceOrder(OrderDto dto)
    {
        await _inventory.Reserve(dto.ProductId, dto.Quantity);
        await _orders.AddAsync(_mapper.Map<Order>(dto));
    }
}
