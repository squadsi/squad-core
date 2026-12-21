using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    public class DiscoveryController : ControllerBase
    {
        [HttpGet(".well-known/oauth-authorization-server")]
        public IActionResult Metadata()
        {
            return Ok(new { ok = true });
        }
    }
}
