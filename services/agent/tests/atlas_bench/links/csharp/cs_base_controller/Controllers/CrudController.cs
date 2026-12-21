namespace Catalog.Controllers
{
    [ApiController]
    public abstract class CrudController<TEntity> : ControllerBase where TEntity : class
    {
        protected readonly CatalogDb Db;

        protected CrudController(CatalogDb db) { Db = db; }

        [HttpGet]
        public virtual async Task<IActionResult> List() => Ok(await Db.Set<TEntity>().ToListAsync());

        [HttpPost]
        public virtual async Task<IActionResult> Create(TEntity item)
        {
            Db.Set<TEntity>().Add(item);
            await Db.SaveChangesAsync();
            return Ok(item);
        }
    }
}
