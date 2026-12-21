namespace Catalog.Controllers
{
    [Route("api/products")]
    public class ProductsController : CrudController<Product>
    {
        public ProductsController(CatalogDb db) : base(db) { }

        [HttpGet("featured")]
        public IActionResult Featured()
        {
            var items = Db.Products.Where(p => p.Featured).Select(p => new { p.Id, p.Title }).ToList();
            return Ok(items);
        }
    }

    [Route("api/categories")]
    public class CategoriesController : CrudController<Category>
    {
        public CategoriesController(CatalogDb db) : base(db) { }
    }
}
