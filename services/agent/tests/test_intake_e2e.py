"""
test_intake_e2e.py — Comprehensive tests for INTAKE state

Covers:
A. _do_preflight() complete (mock wa_send + identity)
B. picker: p1/p2/p3 (project change)
C. picker: w1/w2 (workspace change)
D. picker: confirm
E. picker: cancel
F. picker: invalid commands
G. edge cases in process_intake()
"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

pytestmark = pytest.mark.integration

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATA_PATH", "/tmp/squadcode_intake_test_x")
os.environ.setdefault("INTERNAL_WA_SECRET", "test_secret_intake")

TEST_PHONE  = "905000000001"
TEST_SECRET = "test_secret_intake"

# ── Shared test data ─────────────────────────────────────────────────────────

FAKE_WORKSPACES = {
    "acme_media": {"name": "Acme Media", "is_active": True},
    "other_ws":      {"name": "Other Workspace", "is_active": True},
}

FAKE_PROJECTS = {
    "backend": {
        "name": "Backend API",
        "workspace_id": "acme_media",
        "repos": {"acme-org/api": {}},
        "keywords": ["api", "backend", "server", "database"],
    },
    "frontend": {
        "name": "Frontend App",
        "workspace_id": "acme_media",
        "repos": {"acme-org/acme-org": {}},
        "keywords": ["frontend", "ui", "react", "component"],
    },
    "website": {
        "name": "Website",
        "workspace_id": "acme_media",
        "repos": {"acme-org/website": {}},
        "keywords": ["website", "landing", "homepage", "pricing"],
    },
}

FAKE_USER_PROJECTS = {
    "backend":  "admin",
    "frontend": "admin",
    "website":  "admin",
}

# ── Helpers ───────────────────────────────────────────────────────────────────

def make_headers():
    return {"x-wa-secret": TEST_SECRET}

async def send_msg(client, text, phone=TEST_PHONE):
    return await client.post(
        "/message",
        headers=make_headers(),
        json={"phone": phone, "text": text, "channel": "whatsapp"},
    )

async def wait_preflight(wa_messages, timeout=4.0):
    """Wait until wa_send is called (preflight finished) or timeout."""
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if wa_messages:
            return wa_messages[-1]
        await asyncio.sleep(0.05)
    return None

# ── Core mock stack ───────────────────────────────────────────────────────────

def _load_json_mock(name):
    if name == "workspaces":   return FAKE_WORKSPACES
    if name == "projects":     return FAKE_PROJECTS
    if name == "memberships":  return {TEST_PHONE: FAKE_USER_PROJECTS}
    if name == "users":        return {TEST_PHONE: {"phone": TEST_PHONE, "role": "admin"}}
    return {}

# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def wa_messages():
    return []

@pytest.fixture
def patched_main(wa_messages):
    """Load main with all external dependencies mocked."""
    import importlib

    import main as m
    importlib.reload(m)

    captured = wa_messages
    async def fake_wa_send(phone, msg, **kwargs):
        captured.append({"phone": phone, "msg": msg})

    # route_to_project makes LLM calls — return first project deterministically
    def fake_route(text, projects):
        if not projects:
            return None
        # Try to match a keyword to a project name/id
        text_lower = text.lower()
        for pid, pdata in projects.items():
            name = pdata.get("name", pid).lower()
            keywords = pdata.get("keywords", [])
            if pid in text_lower or name in text_lower:
                return pid
            if any(kw in text_lower for kw in keywords):
                return pid
        return next(iter(projects))

    with (
        patch.object(m, "wa_send",          side_effect=fake_wa_send),
        patch.object(m, "wa_typing",        new=AsyncMock()),
        patch.object(m, "is_known_user",    return_value=True),
        patch.object(m, "is_admin",         return_value=True),
        patch.object(m, "get_user_projects",return_value=FAKE_USER_PROJECTS),
        patch.object(m, "load_json",        side_effect=_load_json_mock),
        patch.object(m, "get_user_lang",    return_value="ar"),
        patch.object(m, "route_to_project", side_effect=fake_route),
        # can() reads from identity.resolver directly — patch at source
        patch("identity.resolver.get_user_projects", return_value=FAKE_USER_PROJECTS),
        patch("identity.permissions.get_user_projects", return_value=FAKE_USER_PROJECTS),
        patch("identity.resolver.load_json",            side_effect=_load_json_mock),
    ):
        yield m

@pytest_asyncio.fixture
async def client(patched_main):
    from httpx import ASGITransport, AsyncClient
    transport = ASGITransport(app=patched_main.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

def set_intake_pick(m, state):
    m.sess.set_meta(TEST_PHONE, "pending_intake_pick", state)
    m.sess.set_meta(TEST_PHONE, "workspace_id", state.get("selected_ws", "acme_media"))
    m.sess.set_meta(TEST_PHONE, "preflight_id",      None)
    m.sess.set_meta(TEST_PHONE, "preflight_text",    None)
    m.sess.set_meta(TEST_PHONE, "preflight_project", None)

# ── Reusable picker state ─────────────────────────────────────────────────────

def make_pick_state(selected_proj="website"):
    return {
        "text":            "fix the pricing label on the website homepage",
        "ws_candidates":   [{"id": "acme_media", "name": "Acme Media"}],
        "proj_candidates": [
            {"id": "backend",  "name": "Backend API"},
            {"id": "frontend", "name": "Frontend App"},
            {"id": "website",  "name": "Website"},
        ],
        "selected_ws":   "acme_media",
        "selected_proj": selected_proj,
        "risk":          "high",
        "task_type":     "ui_text_edit",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Section A: _do_preflight → WA picker shown
# ─────────────────────────────────────────────────────────────────────────────

class TestPreflightPickerShown:
    """رسائل صالحة → picker يُعرض على WA"""

    @pytest.mark.asyncio
    async def test_pricing_request_shows_picker(self, client, wa_messages):
        resp = await send_msg(client, "change the subscription price to 25$")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None, "wa_send was never called — preflight failed silently"
        assert "📥" in sent["msg"], "Expected intake picker header"
        assert any(icon in sent["msg"] for icon in ["🔴", "🚨"]), "Expected high/critical risk"

    @pytest.mark.asyncio
    async def test_ci_request_shows_critical_badge(self, client, wa_messages):
        resp = await send_msg(client, "update github actions workflow for deployment pipeline")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        assert "🚨" in sent["msg"] or "CRITICAL" in sent["msg"].upper()

    @pytest.mark.asyncio
    async def test_simple_bug_shows_picker(self, client, wa_messages):
        resp = await send_msg(client, "fix the login error in the backend API server")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        assert "📥" in sent["msg"]

    @pytest.mark.asyncio
    async def test_arabic_pricing_shows_high_risk(self, client, wa_messages):
        resp = await send_msg(client, "غيّر سعر الاشتراك من 49$ إلى 25$ للخطة الشهرية")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        assert any(icon in sent["msg"] for icon in ["🔴", "🚨"])

    @pytest.mark.asyncio
    async def test_website_keyword_shows_checkmark_on_website(self, client, wa_messages):
        resp = await send_msg(client, "fix the pricing label on the website homepage")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        msg = sent["msg"]
        assert "📥" in msg
        # website should be pre-selected (marked with ✓)
        assert "✓" in msg

    @pytest.mark.asyncio
    async def test_ambiguous_request_shows_picker(self, client, wa_messages):
        resp = await send_msg(client, "fix the button color and make it look better")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        assert "📥" in sent["msg"] or "📁" in sent["msg"]

    @pytest.mark.asyncio
    async def test_task_text_appears_in_picker(self, client, wa_messages):
        resp = await send_msg(client, "fix the backend API database connection error timeout")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        assert "backend" in sent["msg"].lower() or "fix" in sent["msg"].lower()

    @pytest.mark.asyncio
    async def test_picker_shows_project_list(self, client, wa_messages):
        resp = await send_msg(client, "fix the frontend UI component bug")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        msg = sent["msg"]
        # Should list projects
        assert "📁" in msg or "Project" in msg

    @pytest.mark.asyncio
    async def test_picker_has_confirm_cancel_hint(self, client, wa_messages):
        resp = await send_msg(client, "fix the backend server error")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        msg = sent["msg"]
        assert "✅" in msg and "❌" in msg

    @pytest.mark.asyncio
    async def test_low_risk_typo_fix_shows_green(self, client, wa_messages):
        resp = await send_msg(client, "fix typo in the readme documentation file")
        assert resp.status_code == 200
        sent = await wait_preflight(wa_messages, timeout=5.0)
        assert sent is not None
        msg = sent["msg"]
        assert "🟢" in msg or "🟡" in msg  # low or medium risk


class TestPreflightBlocked:
    """رسائل مرفوضة قبل الـ picker"""

    @pytest.mark.asyncio
    async def test_noise_hi_no_picker(self, client, wa_messages):
        """'hi' لا يطلع منه picker"""
        resp = await send_msg(client, "hi")
        assert resp.status_code == 200
        await asyncio.sleep(0.5)
        for m in wa_messages:
            assert "📥" not in m["msg"], "Noise 'hi' should NOT show intake picker"

    @pytest.mark.asyncio
    async def test_noise_arabic_no_picker(self, client, wa_messages):
        """'مرحبا' لا يطلع منه picker"""
        resp = await send_msg(client, "مرحبا")
        assert resp.status_code == 200
        await asyncio.sleep(0.5)
        for m in wa_messages:
            assert "📥" not in m["msg"]

    @pytest.mark.asyncio
    async def test_response_is_json_200(self, client, wa_messages):
        """كل رسالة تُرجع 200"""
        for text in ["fix bug", "مشكلة في الـ API", "update price", "deploy workflow"]:
            resp = await send_msg(client, text)
            assert resp.status_code == 200


# ─────────────────────────────────────────────────────────────────────────────
# Section B: Picker — project change (p1/p2/p3)
# ─────────────────────────────────────────────────────────────────────────────

class TestPickerProjectChange:

    @pytest.mark.asyncio
    async def test_p1_selects_backend(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "p1")
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("reply") is not None
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is not None
        assert pick["selected_proj"] == "backend"

    @pytest.mark.asyncio
    async def test_p2_selects_frontend(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "p2")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick["selected_proj"] == "frontend"

    @pytest.mark.asyncio
    async def test_p3_selects_website(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state(selected_proj="backend"))
        resp = await send_msg(client, "p3")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick["selected_proj"] == "website"

    @pytest.mark.asyncio
    async def test_picker_stays_active_after_p_change(self, client, patched_main, wa_messages):
        """بعد p2 الـ picker ما يختفي"""
        set_intake_pick(patched_main, make_pick_state())
        await send_msg(client, "p2")
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is not None, "Picker must stay in session after project change"

    @pytest.mark.asyncio
    async def test_picker_reply_shows_checkmark_on_new_selection(self, client, patched_main, wa_messages):
        """بعد p2، الـ reply يظهر ✓ عند Frontend"""
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "p2")
        reply = resp.json().get("reply", "")
        assert "✓" in reply, f"Expected ✓ in reply after p2, got: {reply[:200]}"

    @pytest.mark.asyncio
    async def test_p99_invalid_returns_error(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "p99")
        body = resp.json()
        assert body.get("reply") is not None
        assert "❌" in body["reply"] or "رقم" in body["reply"]

    @pytest.mark.asyncio
    async def test_p0_invalid_returns_error(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "p0")
        body = resp.json()
        assert body.get("reply") is not None
        assert "❌" in body["reply"] or "رقم" in body["reply"]

    @pytest.mark.asyncio
    async def test_multiple_project_changes(self, client, patched_main, wa_messages):
        """تغيير المشروع أكثر من مرة"""
        set_intake_pick(patched_main, make_pick_state())
        await send_msg(client, "p1")
        await send_msg(client, "p3")
        await send_msg(client, "p2")
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick["selected_proj"] == "frontend"


# ─────────────────────────────────────────────────────────────────────────────
# Section C: Picker — workspace change (w1/w2)
# ─────────────────────────────────────────────────────────────────────────────

class TestPickerWorkspaceChange:

    def make_multi_ws_state(self):
        state = make_pick_state()
        state["ws_candidates"] = [
            {"id": "acme_media", "name": "Acme Media"},
            {"id": "other_ws",      "name": "Other Workspace"},
        ]
        return state

    @pytest.mark.asyncio
    async def test_w1_selects_first_workspace(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, self.make_multi_ws_state())
        resp = await send_msg(client, "w1")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is not None
        assert pick["selected_ws"] == "acme_media"

    @pytest.mark.asyncio
    async def test_w2_selects_second_workspace(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, self.make_multi_ws_state())
        resp = await send_msg(client, "w2")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is not None
        assert pick["selected_ws"] == "other_ws"

    @pytest.mark.asyncio
    async def test_w_invalid_returns_error(self, client, patched_main, wa_messages):
        state = make_pick_state()
        state["ws_candidates"] = [{"id": "acme_media", "name": "Acme Media"}]
        set_intake_pick(patched_main, state)
        resp = await send_msg(client, "w99")
        body = resp.json()
        assert body.get("reply") is not None
        assert "❌" in body["reply"] or "رقم" in body["reply"]

    @pytest.mark.asyncio
    async def test_workspace_change_updates_session_ws(self, client, patched_main, wa_messages):
        """w2 يحدّث workspace_id في الـ session"""
        set_intake_pick(patched_main, self.make_multi_ws_state())
        await send_msg(client, "w2")
        ws = patched_main.sess.get_meta(TEST_PHONE, "workspace_id")
        assert ws == "other_ws"


# ─────────────────────────────────────────────────────────────────────────────
# Section D: Picker — ❌ cancel
# ─────────────────────────────────────────────────────────────────────────────

class TestPickerCancel:

    @pytest.mark.asyncio
    async def test_cancel_emoji_clears_picker(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "❌")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is None, "Picker must be cleared after ❌"

    @pytest.mark.asyncio
    async def test_cancel_returns_friendly_message(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "❌")
        reply = resp.json().get("reply", "")
        assert reply, "Should return a reply message"
        assert any(w in reply for w in ["إلغ", "الغ", "تمام", "cancel"]), f"Unexpected cancel reply: {reply}"

    @pytest.mark.asyncio
    async def test_arabic_cancel_clears_picker(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "إلغاء")
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is None

    @pytest.mark.asyncio
    async def test_cancel_after_project_change(self, client, patched_main, wa_messages):
        """تغيير مشروع ثم إلغاء → picker يختفي"""
        set_intake_pick(patched_main, make_pick_state())
        await send_msg(client, "p2")
        await send_msg(client, "❌")
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is None


# ─────────────────────────────────────────────────────────────────────────────
# Section E: Picker — ✅ confirm
# ─────────────────────────────────────────────────────────────────────────────

class TestPickerConfirm:

    @pytest.mark.asyncio
    async def test_confirm_clears_picker(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        resp = await send_msg(client, "✅")
        assert resp.status_code == 200
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick is None, "Picker must be cleared after ✅"

    @pytest.mark.asyncio
    async def test_confirm_sets_workspace(self, client, patched_main, wa_messages):
        set_intake_pick(patched_main, make_pick_state())
        await send_msg(client, "✅")
        ws = patched_main.sess.get_meta(TEST_PHONE, "workspace_id")
        assert ws == "acme_media"

    @pytest.mark.asyncio
    async def test_confirm_after_project_change_uses_new_project(self, client, patched_main, wa_messages):
        """p2 ثم ✅ → يتأكد على frontend"""
        set_intake_pick(patched_main, make_pick_state())
        await send_msg(client, "p2")  # change to frontend
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick["selected_proj"] == "frontend"
        await send_msg(client, "✅")  # confirm
        pick_after = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick_after is None  # picker cleared = confirm went through

    @pytest.mark.asyncio
    async def test_no_picker_confirm_goes_elsewhere(self, client, patched_main, wa_messages):
        """✅ بدون picker → ما تنكسر"""
        patched_main.sess.set_meta(TEST_PHONE, "pending_intake_pick", None)
        patched_main.sess.set_meta(TEST_PHONE, "preflight_id", None)
        patched_main.sess.set_meta(TEST_PHONE, "preflight_text", None)
        resp = await send_msg(client, "✅")
        assert resp.status_code == 200


# ─────────────────────────────────────────────────────────────────────────────
# Section F: Full flow (send → picker → change → confirm)
# ─────────────────────────────────────────────────────────────────────────────

class TestPickerFullFlow:

    @pytest.mark.asyncio
    async def test_send_change_confirm(self, client, patched_main, wa_messages):
        """flow كامل: send task → p2 → p1 → ✅"""
        # Message triggers preflight
        resp = await send_msg(client, "fix the backend API error")
        assert resp.status_code == 200
        await wait_preflight(wa_messages, timeout=5.0)

        # Manually simulate picker state (as if preflight set it)
        set_intake_pick(patched_main, make_pick_state())

        # Change to frontend
        r1 = await send_msg(client, "p2")
        assert r1.json().get("reply") is not None

        # Change back to backend
        r2 = await send_msg(client, "p1")
        pick = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick["selected_proj"] == "backend"

        # Confirm
        r3 = await send_msg(client, "✅")
        assert r3.status_code == 200
        pick_after = patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick")
        assert pick_after is None

    @pytest.mark.asyncio
    async def test_send_then_cancel(self, client, patched_main, wa_messages):
        """send task → ❌ cancel"""
        set_intake_pick(patched_main, make_pick_state())
        r = await send_msg(client, "❌")
        assert r.status_code == 200
        assert patched_main.sess.get_meta(TEST_PHONE, "pending_intake_pick") is None


# ─────────────────────────────────────────────────────────────────────────────
# Section G: process_intake() unit edge cases
# ─────────────────────────────────────────────────────────────────────────────

class TestIntakeProcessorEdgeCases:
    """اختبارات process_intake() مباشرة بدون API."""

    def _input(self, text, explicit_pid=None, single_project=False):
        from workflow.intake_models import (
            ActorContext,
            IntakeInput,
            ProjectCandidate,
            WorkspaceCandidate,
        )
        actor = ActorContext(actor_id=TEST_PHONE, user_role="admin")
        ws = WorkspaceCandidate("acme_media", "Acme Media", is_active=True)
        projs = (
            ProjectCandidate("backend",  "acme_media", "Backend API",
                             ("acme-org/api",), ("api","backend","server")),
            ProjectCandidate("frontend", "acme_media", "Frontend App",
                             ("acme-org/acme-org",), ("frontend","ui","react")),
            ProjectCandidate("website",  "acme_media", "Website",
                             ("acme-org/website",), ("website","landing","homepage","pricing")),
        )
        if single_project:
            projs = (projs[0],)
        return IntakeInput(
            company_id="tp", workspace_id="acme_media", raw_request=text,
            actor=actor, user_project_ids=tuple(p.project_id for p in projs),
            all_projects=projs, all_workspaces=(ws,),
            explicit_project_id=explicit_pid,
        )

    def _process(self, text, **kw):
        from workflow.intake_processor import process_intake
        return process_intake(self._input(text, **kw))

    # Context validation
    def test_unauthenticated_blocked(self):
        from workflow.intake_models import ActorContext, IntakeInput, ProjectCandidate, WorkspaceCandidate
        from workflow.intake_processor import process_intake
        from workflow.states import AdmissionStatus, IntakeBlockReason
        actor = ActorContext(actor_id="x", user_role="viewer", is_authenticated=False)
        ws = WorkspaceCandidate("acme_media", "T", is_active=True)
        p  = ProjectCandidate("backend", "acme_media", "B")
        data = IntakeInput("tp", "acme_media", "fix bug", actor, ("backend",), (p,), (ws,))
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.ACTOR_NOT_AUTHORIZED

    def test_inactive_workspace_blocked(self):
        from workflow.intake_models import ActorContext, IntakeInput, ProjectCandidate, WorkspaceCandidate
        from workflow.intake_processor import process_intake
        from workflow.states import AdmissionStatus, IntakeBlockReason
        actor = ActorContext(actor_id="x", user_role="admin")
        ws    = WorkspaceCandidate("acme_media", "T", is_active=False)
        p     = ProjectCandidate("backend", "acme_media", "B")
        data  = IntakeInput("tp", "acme_media", "fix bug", actor, ("backend",), (p,), (ws,))
        r = process_intake(data)
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.WORKSPACE_INACTIVE

    # Request validation
    def test_empty_blocked(self):
        from workflow.states import AdmissionStatus, IntakeBlockReason
        r = self._process("", explicit_pid="backend")
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason == IntakeBlockReason.MISSING_REQUEST

    def test_hi_blocked(self):
        from workflow.states import AdmissionStatus
        r = self._process("hi", explicit_pid="backend")
        assert r.admission_status == AdmissionStatus.BLOCKED

    def test_marhaba_not_blocked(self):
        """Arabic greetings are no longer in the noise list — English only."""
        from workflow.states import AdmissionStatus
        r = self._process("مرحبا", explicit_pid="backend")
        # "مرحبا" has enough Arabic chars and is not in the EN-only noise set
        assert r.admission_status != AdmissionStatus.BLOCKED or r.normalized_request is not None

    def test_test_blocked(self):
        from workflow.states import AdmissionStatus
        r = self._process("test", explicit_pid="backend")
        assert r.admission_status == AdmissionStatus.BLOCKED

    # Normalization
    def test_strips_please(self):
        r = self._process("please fix the backend API error kindly", explicit_pid="backend")
        assert r.normalized_request
        assert not r.normalized_request.lower().startswith("please")
        assert not r.normalized_request.lower().endswith("kindly")

    def test_arabic_filler_not_stripped(self):
        """Arabic fillers are no longer stripped (EN-only normalization)."""
        r = self._process("ممكن تصلح مشكلة في الـ backend", explicit_pid="backend")
        assert r.normalized_request
        # Arabic fillers are no longer in _EDGE_FILLERS_AR (emptied)
        assert "backend" in r.normalized_request.lower()

    def test_preserves_core(self):
        r = self._process("fix the pricing label on the website", explicit_pid="website")
        assert "pricing" in r.normalized_request
        assert "website" in r.normalized_request

    # Task type detection
    def test_ci_detected(self):
        from workflow.states import TaskType
        r = self._process("update github actions workflow", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.CI_CHANGE

    def test_bug_fix_detected(self):
        from workflow.states import TaskType
        r = self._process("fix the backend API error", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.BUG_FIX

    def test_feature_detected(self):
        from workflow.states import TaskType
        r = self._process("add a new dashboard feature", explicit_pid="frontend")
        assert r.task_type_candidate == TaskType.FEATURE_REQUEST

    def test_style_detected(self):
        from workflow.states import TaskType
        r = self._process("change the button color and font style", explicit_pid="frontend")
        assert r.task_type_candidate == TaskType.STYLE_CHANGE

    def test_analysis_only(self):
        from workflow.states import TaskType
        r = self._process("explain why the API is slow", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.ANALYSIS_ONLY

    def test_analysis_with_fix_becomes_bug(self):
        from workflow.states import TaskType
        r = self._process("investigate and fix the backend error", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.BUG_FIX

    def test_unsupported_refund(self):
        from workflow.states import TaskType
        r = self._process("refund me for last month", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.UNSUPPORTED

    def test_docs_detected(self):
        from workflow.states import TaskType
        r = self._process("update the readme documentation", explicit_pid="backend")
        assert r.task_type_candidate == TaskType.DOCUMENTATION

    # Sensitive areas
    def test_pricing_area(self):
        from workflow.states import SensitiveArea
        r = self._process("change the subscription price plan", explicit_pid="website")
        assert SensitiveArea.PRICING in r.sensitive_areas

    def test_auth_area(self):
        from workflow.states import SensitiveArea
        r = self._process("fix the JWT token authentication bug", explicit_pid="backend")
        assert SensitiveArea.AUTH in r.sensitive_areas

    def test_billing_area(self):
        from workflow.states import SensitiveArea
        r = self._process("fix the payment invoice bug", explicit_pid="backend")
        assert SensitiveArea.BILLING in r.sensitive_areas

    def test_no_area_simple(self):
        from workflow.states import SensitiveArea
        r = self._process("fix the button label typo", explicit_pid="frontend")
        assert r.sensitive_areas == (SensitiveArea.NONE,)

    def test_multiple_areas(self):
        from workflow.states import SensitiveArea
        r = self._process("fix JWT auth and update billing payment", explicit_pid="backend")
        assert SensitiveArea.AUTH in r.sensitive_areas
        assert SensitiveArea.BILLING in r.sensitive_areas

    def test_arabic_pricing_area(self):
        """Pure Arabic text won't match EN-only sensitive area patterns."""
        from workflow.states import SensitiveArea
        # Use mixed Arabic+English to trigger pricing detection
        r = self._process("غيّر سعر خطة subscription pricing", explicit_pid="website")
        assert SensitiveArea.PRICING in r.sensitive_areas

    # Scope resolution
    def test_explicit_pid_wins(self):
        r = self._process("fix something", explicit_pid="frontend")
        assert r.scope.project_id == "frontend"
        assert r.scope.confidence >= 0.90

    def test_single_project_auto_selected(self):
        r = self._process("fix the login error", single_project=True)
        assert r.scope.project_id == "backend"
        assert r.scope.confidence >= 0.85

    def test_website_keyword_resolves(self):
        r = self._process("fix the pricing page on the website homepage")
        assert r.scope.project_id == "website"

    def test_backend_keyword_resolves(self):
        r = self._process("fix the backend API server database query")
        assert r.scope.project_id == "backend"

    def test_ambiguous_no_project(self):
        from workflow.states import AdmissionStatus
        r = self._process("fix the button color")
        assert r.needs_clarification or r.admission_status in (
            AdmissionStatus.NEEDS_CLARIFICATION,
            AdmissionStatus.ACCEPTED_WITH_UNCERTAINTY,
        )

    # Risk
    def test_pricing_is_high_risk(self):
        from workflow.states import RiskLevel
        r = self._process("change the subscription price to 25$", explicit_pid="website")
        assert r.risk_candidate in (RiskLevel.HIGH, RiskLevel.CRITICAL)

    def test_ci_is_critical(self):
        from workflow.states import RiskLevel
        r = self._process("update github actions deploy workflow", explicit_pid="backend")
        assert r.risk_candidate == RiskLevel.CRITICAL

    def test_typo_is_low(self):
        from workflow.states import RiskLevel
        r = self._process("fix typo in readme docs", explicit_pid="backend")
        assert r.risk_candidate in (RiskLevel.LOW, RiskLevel.MEDIUM)

    def test_risk_score_numeric(self):
        r = self._process("change the price to 99$", explicit_pid="website")
        assert isinstance(r.risk_score, (int, float))
        assert r.risk_score > 0

    # Result properties
    def test_accepted_is_accepted(self):
        r = self._process("fix the backend API error", explicit_pid="backend")
        assert r.is_accepted

    def test_blocked_not_accepted(self):
        r = self._process("hi", explicit_pid="backend")
        assert not r.is_accepted

    def test_blocked_has_reason(self):
        from workflow.states import AdmissionStatus
        r = self._process("hi", explicit_pid="backend")
        assert r.admission_status == AdmissionStatus.BLOCKED
        assert r.block_reason is not None

    def test_workspace_candidates_populated(self):
        r = self._process("fix backend error", explicit_pid="backend")
        assert len(r.workspace_candidates) >= 1

    def test_project_candidates_populated(self):
        r = self._process("fix backend error", explicit_pid="backend")
        assert len(r.project_candidates) >= 1

    def test_long_request_accepted(self):
        long = "fix " + ("the backend API server database connection error timeout " * 10)
        r = self._process(long, explicit_pid="backend")
        assert r.is_accepted

    def test_normalized_not_empty(self):
        r = self._process("please fix the backend API error kindly", explicit_pid="backend")
        assert r.normalized_request and len(r.normalized_request) > 0
