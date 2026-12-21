namespace Lib.Services
{
    public class RouteHelper
    {
        // [HttpGet("not-a-route")]
        public string Build(string s) => $"{s}/x";
        public int[] Values() => new int[] { 1 };
    }
}
