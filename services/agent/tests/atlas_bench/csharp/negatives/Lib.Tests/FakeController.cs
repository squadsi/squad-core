using Microsoft.AspNetCore.Mvc;
[Route("api/fake")]
public class FakeController : ControllerBase
{
    [HttpGet] public IActionResult Get() => Ok();
}
