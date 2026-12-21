namespace Crm.Data
{
    public interface IRepository<T> where T : BaseEntity
    {
        Task<List<T>> GetAllAsync();
        Task<T> GetByIdAsync(Guid id);
        Task AddAsync(T entity);
        void Delete(T entity);
    }

    public class Repository<T> : IRepository<T> where T : BaseEntity
    {
        protected readonly CrmDbContext _context;
        private readonly DbSet<T> _set;

        public Repository(CrmDbContext context)
        {
            _context = context;
            _set = context.Set<T>();
        }

        public async Task<List<T>> GetAllAsync() => await _context.Set<T>().ToListAsync();

        public async Task<T> GetByIdAsync(Guid id) => await _set.FindAsync(id);

        public async Task AddAsync(T entity)
        {
            await _context.Set<T>().AddAsync(entity);
            await _context.SaveChangesAsync();
        }

        public void Delete(T entity)
        {
            _context.Set<T>().Remove(entity);
            _context.SaveChanges();
        }
    }

    public interface IInvoiceRepository : IRepository<Invoice>
    {
        Task<List<Invoice>> OverdueAsync();
    }

    public class InvoiceRepository : Repository<Invoice>, IInvoiceRepository
    {
        public InvoiceRepository(CrmDbContext ctx) : base(ctx) { }

        public async Task<List<Invoice>> OverdueAsync()
        {
            return await _context.Invoices.Where(i => i.Amount > 0).ToListAsync();
        }
    }

    public interface IUnitOfWork
    {
        IRepository<Note> Notes { get; }
        IInvoiceRepository Invoices { get; }
        Task<int> CommitAsync();
    }
}
