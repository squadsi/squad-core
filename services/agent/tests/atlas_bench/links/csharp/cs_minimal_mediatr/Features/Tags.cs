public record GetTagsQuery(int Page) : IRequest<List<Tag>>;

public class GetTagsHandler : IRequestHandler<GetTagsQuery, List<Tag>>
{
    private readonly TodoDb _db;
    public GetTagsHandler(TodoDb db) { _db = db; }

    public async Task<List<Tag>> Handle(GetTagsQuery request, CancellationToken ct)
    {
        return await _db.Tags.Skip(request.Page * 20).Take(20).ToListAsync(ct);
    }
}

[ApiController]
[Route("api/tags")]
public class TagsController : ControllerBase
{
    private readonly IMediator _mediator;
    private readonly IHttpClientFactory _http;
    private readonly List<Tag> Tags = new();

    public TagsController(IMediator mediator, IHttpClientFactory http) { _mediator = mediator; _http = http; }

    [HttpGet]
    public async Task<IActionResult> Get(int page) => Ok(await _mediator.Send(new GetTagsQuery(page)));

    [HttpGet("remote")]
    public async Task<IActionResult> Remote()
    {
        var client = _http.CreateClient();
        var body = await client.GetStringAsync("https://example.com/tags");
        return Ok(body);
    }

    [HttpGet("cached")]
    public IActionResult Cached() => Ok(Tags.Where(t => t.Id > 0).ToList());
}
