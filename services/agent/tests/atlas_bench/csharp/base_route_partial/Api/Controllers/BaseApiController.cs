using Microsoft.AspNetCore.Mvc;
namespace Api.Controllers
{
    [ApiController]
    [Route("api/[controller]")]
    public abstract class BaseApiController : ControllerBase
    {
        [HttpGet("ping")]
        public IActionResult Ping() => Ok();

        protected IActionResult Wrap(object o) => Ok(o);
    }
}
