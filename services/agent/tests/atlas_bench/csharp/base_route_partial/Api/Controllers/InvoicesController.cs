using Microsoft.AspNetCore.Mvc;
namespace Api.Controllers
{
    public class InvoicesController : BaseApiController
    {
        [HttpGet("{id}")]
        public IActionResult Get(int id) => Wrap(id);

        [HttpPost("{id}/send")]
        public IActionResult Send(int id) => Ok();
    }
}
