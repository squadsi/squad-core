using Microsoft.AspNetCore.Mvc;
using Api.Routing;
namespace Api.Controllers
{
    [ApiController]
    [Route(ApiRoutes.Root + "/catalog")]
    public class CatalogController : ControllerBase
    {
        [HttpGet("{sku}")]
        public IActionResult Get(string sku) => Ok();
    }
}
