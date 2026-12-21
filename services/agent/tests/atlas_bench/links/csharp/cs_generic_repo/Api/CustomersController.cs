namespace Crm.Api
{
    [ApiController]
    [Route("api/customers")]
    public class CustomersController : ControllerBase
    {
        private readonly IRepository<Customer> _customers;
        private readonly IInvoiceRepository _invoices;
        private readonly IUnitOfWork _uow;

        public CustomersController(IRepository<Customer> customers, IInvoiceRepository invoices, IUnitOfWork uow)
        {
            _customers = customers;
            _invoices = invoices;
            _uow = uow;
        }

        [HttpGet]
        public async Task<IActionResult> All() => Ok(await _customers.GetAllAsync());

        [HttpPost]
        public async Task<IActionResult> Add(Customer c)
        {
            await _customers.AddAsync(c);
            return Ok();
        }

        [HttpGet("invoices/overdue")]
        public async Task<IActionResult> Overdue() => Ok(await _invoices.OverdueAsync());

        [HttpGet("invoices/{id}")]
        public async Task<IActionResult> Invoice(Guid id) => Ok(await _invoices.GetByIdAsync(id));

        [HttpGet("notes")]
        public async Task<IActionResult> Notes() => Ok(await _uow.Notes.GetAllAsync());
    }
}
