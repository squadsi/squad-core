"""sq-advisor-root (owner 2026-11-19, «صلح سكواد!»): the Advisor case
(spec_22aec792 / S-N7PS9J: superagent#57, v1API#452, Studyportal#256) shipped a feature
that cannot work and none of Squad's checks said so. Fixtures below are synthetic copies
of the shapes in that case (no customer code):

  B1  v1 calls superagent POST /api/advisor/chat with x-internal-key; the new router
      guards it with require_admin -> require_group6_user (Bearer) -> 401 on every call.
  S   the step said "a new internal-key route" - the diff guarded it differently.
  M1  the AI must answer with course_ids / employee_ids but is given only company_id.
  M2  the editor offers courses from b2bService; approve checks another list in v1.
  M3  approve inserts the learning path itself; b2bService's create flow also notifies.
"""
from __future__ import annotations

import pytest

from v2 import review_repair as rp
from v2 import review_rules_run as rrr
from v2 import spec_review_rules as rr
from v2.contracts import auth_scheme as a

SA_DEPS = '''from fastapi import Depends, Header, HTTPException


def require_internal_key(x_internal_key: str = Header(default="", alias="x-internal-key")):
    if x_internal_key != settings.key:
        raise HTTPException(401)


def require_group6_user(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    return decode(authorization)


def require_admin(user=Depends(require_group6_user)):
    return user
'''

SA_CHAT_BAD = '''from fastapi import APIRouter, Depends

from app.api.deps import require_admin

router = APIRouter(prefix="/api/advisor", dependencies=[Depends(require_admin)])


@router.post("/chat")
async def chat(body: dict):
    """v1 group-6 token."""
    return {}
'''

SA_CHAT_GOOD = SA_CHAT_BAD.replace("require_admin", "require_internal_key")

SA_TITLE = '''from fastapi import APIRouter, Depends

from app.api.deps import require_internal_key

router = APIRouter(prefix="/api/advisor")


@router.post("/title", dependencies=[Depends(require_internal_key)])
async def title(body: dict):
    return {}
'''

V1_SETTINGS = '''namespace MAS.APII.Settings
{
    public class SuperAgentSettings
    {
        public string BaseUrl { get; set; } = "";
        public string ApiKey { get; set; } = "";
        public string AuthHeaderName { get; set; } = "x-internal-key";
    }
}
'''

V1_CLIENT = '''namespace MAS.APII.Services
{
    public class SuperAgentClient
    {
        public async Task<HttpResponseMessage> PostAdvisorAsync(string path, object body)
        {
            var request = new HttpRequestMessage(HttpMethod.Post, path);
            request.Headers.TryAddWithoutValidation(_settings.AuthHeaderName, _settings.ApiKey);
            request.Content = JsonContent.Create(body);
            return await _http.SendAsync(request);
        }
    }
}
'''

V1_CTRL = '''namespace MAS.APII.Controllers
{
    [Authorize]
    public class AdvisorController : ControllerBase
    {
        [HttpPost("messages")]
        public async Task<IActionResult> SendMessage(Req req)
        {
            var resp = await _superAgent.PostAdvisorAsync("/api/advisor/chat", payload);
            return Ok();
        }
    }
}
'''

SA_FILES_BAD = {"app/api/deps.py": SA_DEPS, "app/api/routes/advisor.py": SA_CHAT_BAD,
                "app/api/routes/advisor_title.py": SA_TITLE}
SA_FILES_GOOD = {**SA_FILES_BAD, "app/api/routes/advisor.py": SA_CHAT_GOOD}
V1_FILES = {"MAS.APII/Settings/SuperAgentSettings.cs": V1_SETTINGS,
            "MAS.APII/Services/SuperAgentClient.cs": V1_CLIENT,
            "MAS.APII/Controllers/AdvisorController.cs": V1_CTRL}


def _call():
    line = next(i for i, ln in enumerate(V1_CTRL.splitlines(), start=1) if "PostAdvisorAsync" in ln)
    return {"file": "MAS.APII/Controllers/AdvisorController.cs", "line": line, "method": "POST",
            "path": "/api/advisor/chat"}


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    for f in (a.FLAG, rr.FLAG_SECURITY, rr.FLAG_GROUNDING, rr.FLAG_REUSE, rp.FLAG):
        monkeypatch.setenv(f, "on")


# -- 2. step asked for auth the diff does not implement --------------------
STEP_TEXTS = ["Add a new internal-key route POST /api/advisor/chat in the Super Agent, guarded by the "
              "internal key like the existing /orbit routes, returning a reply and an optional draft."]


# -- 3. AI feature not grounded in tenant records (M1) ---------------------
TODOS = [{"idx": 0, "title": "Super Agent advisor chat endpoint",
          "description": "The AI advisor asks follow-up questions and returns a learning-path draft.",
          "done_when": "POST /api/advisor/chat returns reply and draft"},
         {"idx": 1, "title": "v1 advisor sessions", "description": "v1 stores sessions and calls the agent.",
          "done_when": "messages saved"}]
CONTRACTS = [{"id": "advisor_chat", "endpoint": {"method": "POST", "path": "/api/advisor/chat"},
              "producer": {"todo_idx": 0}, "consumers": [{"todo_idx": 1}],
              "schema": {"request_body": {"type": "object", "properties": {
                  "message": {"type": "string"}, "history": {"type": "array"}, "company_id": {"type": "integer"}}},
                  "success": {"body": {"type": "object", "properties": {"reply": {"type": "string"}, "draft": {
                      "type": "object", "properties": {"course_ids": {"type": "array"},
                                                       "employee_ids": {"type": "array"}}}}}}}}]


# -- 4. re-implemented create flow (M3) + picker source (M2) ---------------
B2B_VIEWS = '''def create_learning_path(request):
    cur.execute("INSERT INTO dbo.MAS_B2B_LearningPath (name, companyId) VALUES (%s, %s)", (n, c))
    send_notification("NewPathAdded", learners)
    return ok()
'''
V1_APPROVE = '''public class AdvisorController
{
    public async Task<IActionResult> Approve(int id)
    {
        var path = new MAS_B2B_LearningPath { Name = d.Name };
        _context.MAS_B2B_LearningPath.Add(path);
        await _context.SaveChangesAsync();
        return Ok();
    }
}
'''


PICK_CMP = '''export class AdvisorComponent {
  courseIds: number[] = [];
  load() { this.learningMenuService.getCourses().subscribe(x => this.courses = x); }
  save() { this.advisorService.saveDraft({ courseIds: this.courseIds }); }
}
'''
PICK_SVC = '''export class LearningMenuService {
  getCourses() { return this.http.get(`${environment.b2bServiceUrl}/learning-menu/courses?course_type=recorded`); }
}
'''
SAVE_SVC = '''export class AdvisorService {
  saveDraft(d: { courseIds: number[] }) { return this.http.put(`${environment.apiUrl}/api/advisor/draft`, d); }
}
'''
CHANGED_FRONT = {"src/app/advisor/advisor.component.ts", "src/app/advisor/advisor.service.ts"}
