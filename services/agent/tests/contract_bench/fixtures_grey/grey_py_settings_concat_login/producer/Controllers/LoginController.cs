using Microsoft.AspNetCore.Mvc;

namespace Api.Controllers
{
    [ApiController]
    public class LoginController : ControllerBase
    {
        [HttpGet("sso-login")]
        public IActionResult LoginPage()
        {
            return Ok(new { ok = true });
        }
    }
}
