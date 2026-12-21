using Microsoft.AspNetCore.Mvc;
namespace Web.Controllers
{
    public class HomeController : Controller
    {
        public IActionResult Index() => View();
        public IActionResult About() => View();

        [HttpPost]
        public IActionResult Contact(ContactModel m) => View();

        [HttpGet("sitemap.xml")]
        public IActionResult Sitemap() => Content("");
    }
}
