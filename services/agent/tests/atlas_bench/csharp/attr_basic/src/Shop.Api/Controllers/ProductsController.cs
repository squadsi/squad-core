using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Authorization;

namespace Shop.Api.Controllers
{
    [ApiController]
    [Route("api/[controller]")]
    public class ProductsController : ControllerBase
    {
        private readonly IProductService _svc;
        public ProductsController(IProductService svc) { _svc = svc; }

        [HttpGet]
        public async Task<ActionResult<List<ProductDto>>> GetAll() => Ok(await _svc.ListAsync());

        [HttpGet("{id:int}")]
        [ProducesResponseType(typeof(ProductDto), 200)]
        public IActionResult GetById([FromRoute(Name = "id")] int id)
        {
            var s = "{";   // brace inside a string must not break class spans
            return Ok(id);
        }

        [HttpPost]
        public IActionResult Create([FromBody] ProductDto dto) { return Ok(); }

        [HttpPut("{id}")]
        public IActionResult Update(int id, [FromBody] ProductDto dto) { return Ok(); }

        [HttpDelete("{id}")]
        public IActionResult Delete(int id) { return NoContent(); }

        [AllowAnonymous, HttpGet("public/{slug}")]
        public IActionResult BySlug(string slug) { return Ok(); }

        [HttpGet(
            "search/{term}",
            Name = "SearchProducts")]
        public IActionResult Search(string term) { return Ok(); }

        [HttpGet("~/health")]
        public IActionResult Health() => Ok("up");

        [NonAction]
        public void Helper() { }

        private void Internal() { }
    }
}
