namespace Shop.Controllers;

[ApiController]
[Route("api/[controller]")]
public class OrdersController(IOrderService orderService, IInventoryService inventory) : ControllerBase
{
    [HttpGet("{id:int}")]
    public async Task<ActionResult<OrderDto>> Get(int id) => Ok(await orderService.GetOrder(id));

    [HttpPost]
    public async Task<IActionResult> Place(OrderDto dto)
    {
        await orderService.PlaceOrder(dto);
        return Accepted();
    }

    [HttpGet("buyers/count")]
    public async Task<int> Buyers([FromServices] ShopContext ctx) => await ctx.Users.CountAsync();

    [HttpGet("stock/{productId}")]
    public async Task<int> Stock(int productId, [FromServices] IInventoryService inv)
    {
        return await inv.Available(productId);
    }
}
