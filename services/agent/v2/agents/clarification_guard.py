"""clarification_guard — detect a REDUNDANT planner clarification.

2026-09-11 (spec_ad2f27bd): the customer's request literally contained the
failing URL (`/api/certificates/26228/downloadRequest`, 404), yet the planner
asked "what is the Full URL the button calls?" — asking for information that was
already in front of it. That's a real Squad defect, but it looked like an
ordinary `planner_needs_clarification` (a legitimate state), so SISA's ledger
never flagged it (the blind spot the founder hit).

This is the SAFETY NET: when a clarification is answerable from the request,
stamp it as `redundant_clarification` (a squad-owned cause) so SISA surfaces it
even after the prompt hardening. PURE + I/O-free → unit-tested offline.

2026-09-14 (spec_75851215 + spec_e1b08144): PRECISION FIX. The first cut keyed
on ANY mention of a url/path word ("URL", "endpoint", "المسار", "رابط") anywhere
in the question. A GROUNDED planner naturally NAMES the paths it discovered while
asking a genuine question — so two correct, well-researched clarifications were
mislabelled as squad defects and polluted the founder's problem surface:
  * a planner that finished its investigation and asked the customer for a REPRO
    example/link ("زودنا بمثال أو رابط توضّح السلوك الحالي") — fired on "رابط";
  * a planner disambiguating among several endpoints it had FOUND ("هل يمكنك
    تحديد المسار الذي يظهر فيه القيد") — fired on "المسار".
Neither asks for a URL the request already handed over. The fix narrows the
trigger from "mentions a url word" to "asks WHAT/WHICH a url/endpoint/route/path
IS" (the only shape that is genuinely redundant when the request pasted it).

KNOWN, ACCEPTED miss: an IMPERATIVE redundant ask ("tell me the URL the button
calls") now reads as non-redundant here. That is deliberate — imperatives are
inherently ambiguous ("specify the route" is how a real disambiguation is
phrased too), so admitting them re-opens the false positive above. The LLM
answerability_gate owns recovery of those; this cheap deterministic stamp errs
toward precision. Do NOT widen this regex a THIRD time to chase a miss — if a
new false negative matters, REPLACE the mechanism, don't grow the phrase list.
"""
from __future__ import annotations

import re

# A URL or an API path in the customer's request.
_URL_OR_PATH = re.compile(r"https?://\S+|/(?:api|v1|v2|v3)/\S+", re.I)

# The question is INTERROGATIVE about a URL's IDENTITY — it asks the customer
# WHAT / WHICH url/endpoint/route/path something is (or names the "full URL").
# Deliberately tight: the url-word must follow the question cue directly (no free
# gap that would re-admit "what should happen when the user hits the path …"),
# and the Arabic head is real-word-boundary anchored so a statement like
# "عندما هو يستدعي المسار …" ("when it calls the path …") can't fire.
_ASKS_URL_IDENTITY = re.compile(
    # EN: "what/which [is/are/'s/exactly] [the] [exact/full/correct] url|endpoint|route|path"
    r"\b(?:what|which)\b(?:\s+(?:is|are|was|'s|exactly))?\s+(?:the\s+)?"
    r"(?:exact\s+|full\s+|correct\s+)?(?:url|endpoint|route|path)\b"
    # EN: bare "full url/endpoint/route/path"
    r"|\bfull\s+(?:url|endpoint|route|path)\b"
    # AR: "(و/ف)ما هو/هي … المسار/الرابط" — short gap; NOT preceded by a word char
    # (so "عندما هو" cannot match, but "وما هو" / "فما هو" still do).
    r"|(?<!\w)[وف]?ما\s+ه(?:و|ي)\s.{0,16}?(?:المسار|الرابط|مسار|رابط)"
    # AR: "المسار/الرابط الكامل"
    r"|(?:المسار|الرابط)\s+الكامل",
    re.I,
)


def clarification_redundant(question: str, ask: str) -> bool:
    """True when the planner's clarification asks WHAT/WHICH url / path / endpoint
    something is while the customer's request ALREADY contains that URL — i.e. it
    is asking for information it was handed. Both conditions are required and the
    question side is narrowed to a genuine identity question (not merely a
    mention of a path), keeping false positives near zero on grounded
    clarifications that reference the endpoints they discovered."""
    q = str(question or "")
    a = str(ask or "")
    if not q or not a:
        return False
    return bool(_ASKS_URL_IDENTITY.search(q)) and bool(_URL_OR_PATH.search(a))


# 2026-09-28 (founder fury, Coach-streaming diagnosis): the planner asked the
# CUSTOMER to read backend logs ("do the logs show 'Coach: streaming failed'") and
# to run the endpoint locally ("does calling the endpoint with numeric ids return
# SSE frames") — READ-ONLY investigation the agent does ITSELF with
# search_codebase / find_files / read_file / run_command (and live logs when
# configured). Offloading it onto the user is a Squad defect. This is a SEPARATE
# mechanism from the redundant-URL detector above (do NOT widen that regex): it
# detects the OFFLOAD shape so the emit path self-investigates instead of parking a
# question on the customer. Errs toward precision — a legit product decision that
# merely NAMES logs (e.g. "log errors to CloudWatch or Sentry?") is not flagged.
#
# 2026-09-29 (RECURRENCE — #557/#560 gap): the SAME planner, same Coach-streaming
# bug, punted TWO more of these onto a NON-TECHNICAL Example customer:
#   Q1 "Can you share the v1 backend logs around the failing request …?"
#   Q2 "Is there an ALB/CloudFront/nginx layer in front of … that may buffer or
#       terminate long SSE responses despite X-Accel-Buffering: no?"
# Q1 slipped the READ-logs family (this predicate only knew "check/backend logs" +
# "logs … show", not "SHARE/send/attach … logs", "log group", "stack trace"); Q2 is
# an INFRA-TOPOLOGY question (ALB/CloudFront/CDN/nginx/reverse-proxy/gateway/LB/
# SSE-buffering/X-Accel-Buffering) — the agent (or the operator) owns that, never a
# customer. Both families are now caught: the log/trace tokens widen the read-only
# family, and `_INFRA_TOPOLOGY` is a second detector folded into the predicate.
_SELF_SERVE_DIAGNOSTIC = re.compile(
    # ask the user to READ / PROVIDE logs
    r"\b(?:back-?end|server|application|app|cloudwatch)\s+logs?\b"
    r"|\bcheck\s+(?:the\s+)?logs?\b"
    r"|\blogs?\b[^?\n]{0,30}\b(?:show|contain|say|reveal|indicate)\b"
    # ask the user to SHARE / SEND / ATTACH the logs (the 2026-09-29 Q1 shape) —
    # requires a logs word within a short gap so "share a link/example" is safe.
    r"|\b(?:share|send|provide|attach|paste|upload|pull|grab|forward|give\s+(?:me|us))\b[^?\n]{0,40}\blogs?\b"
    # log group / CloudWatch logs / access|error logs / stack trace / traceback
    r"|\blog\s+group\b|\bcloud\s*watch\s+logs?\b|\b(?:access|error)\s+logs?\b"
    r"|\bstack\s*traces?\b|\btraceback\b|\bexception\s+(?:trace|log|stack)\b"
    # ask the user to RUN / TEST / REPRODUCE the endpoint
    r"|\b(?:does|do|when|if|can|could)\s+(?:you\s+)?(?:calling|call|run|running|hit|hitting|invoking|reproduc\w*)\b[^?\n]{0,60}\bendpoint\b"
    r"|\b(?:test|reproduc\w*|run)\s+(?:it|this|that|the\s+\w+)?\s*locally\b"
    r"|\breturns?\s+(?:the\s+)?sse\b|\bsse\s+frames?\b"
    r"|\bcurl(?:ing)?\s+the\b"
    # ask the user to LOCATE a file the agent should search for itself
    r"|\bwhich\s+file\s+(?:implements|contains|defines|holds|has)\b",
    re.I,
)

# 2026-09-29 — INFRA / EDGE TOPOLOGY the customer cannot possibly answer and that
# the agent (or the operator) owns: load balancers, CDNs, reverse proxies, the web
# server in front of the app, and the SSE/streaming buffering knobs. Kept tight:
# a bare "proxy"/"buffer" only fires when it is clearly about a stream/response/
# request/connection (so a product word like "buffer time" won't trip it), and the
# named-appliance list is explicit. This is what Q2 (ALB/CloudFront/nginx …
# X-Accel-Buffering) trips.
_INFRA_TOPOLOGY = re.compile(
    r"\b(?:alb|elb|nlb|cloud\s*front|cloudfront|nginx|apache|haproxy|traefik|envoy|"
    r"api\s*gateway|load\s*balancer|reverse\s*prox(?:y|ies)|cdn|"
    r"content\s+delivery\s+network|x-?accel-?buffering|edge\s+(?:proxy|cache)|"
    r"ingress|waf)\b"
    r"|\blayer\s+in\s+front\s+of\b"
    r"|\b(?:proxy|buffer(?:s|ing)?|terminat\w*)\b[^?\n]{0,40}\b(?:sse|stream(?:ing)?|response|connection|request)\b"
    r"|\bsse\b[^?\n]{0,40}\b(?:buffer\w*|proxy|terminat\w*|chunk\w*)\b",
    re.I,
)

# 2026-09-29 (spec_3110611935ca45d5, trainee-record fix): after burning all 14
# planning rounds WITHOUT localizing the code, the planner punted a code-DISCOVERY
# question onto a NON-TECHNICAL customer — "what is the button's exact link (the
# endpoint / URL that the «fix one trainee record» button CALLS in the dashboard),
# or the name of the page/component that CONTAINS this button?" The milestone title
# already stated the endpoint EXISTS and named its bug (creates the record with
# active=false / groupId=7); the planner only needed to grep the frontend for the
# button label to find the handler + its endpoint. Asking the customer "which
# endpoint does this button call" / "which component holds this button" is the
# agent's OWN search_codebase/find_files job — the same OFFLOAD class as the
# logs/run-endpoint family above (the existing `which file implements X` shape only
# covered English files, never endpoint-of-button or Arabic). This is a SEPARATE
# detector folded into the predicate (mirrors _INFRA_TOPOLOGY), NOT a widening of
# the redundant-URL regex the header warns against.
#
# 2026-10-07 (founder fury — Example Coach-completion bug, Backend v1 todo 4/4): the
# planner punted this onto a NON-TECHNICAL customer — "ما هو مسار الطلب (الـ URL والـ
# method) الذي تستدعيه بوابة الطالب عند تسجيل إكمال الفيديو/الدرس، أو اسم الدالة في
# الواجهة الخلفية التي تُرجع بيانات الدورة المحدّثة؟" = "what URL+method does the student
# PORTAL call on completion, or the backend FUNCTION name that returns the course data?"
# Both disjuncts are the agent's own grep job. It slipped every detector: the caller is a
# بوابة (PORTAL), but `_LOCATE_CODE_IDENTITY` only knew a زر (BUTTON) caller, and the
# "أو اسم الدالة" disjunct is deliberately NOT caught by `_LOCATE_SYMBOL_IDENTITY` (its
# "ما اسم" identity head guards a grounded-disambiguation FP). Fix: recognise the APP /
# PORTAL / FRONTEND / CLIENT as a caller too (EN element set + a new AR relative-clause
# branch) — flagging Part 1 flags the whole question, so the "أو اسم" exclusion is left
# intact (no FP regression). Same OFFLOAD class, NOT a widening of the redundant-URL regex.
#
# Precision (fable-reviewed): every branch is anchored on an IDENTITY / LOCATE
# frame, never a bare phrase mention. EN forbids a modal (`should`/`shall`) between
# the endpoint word and the UI element, so a design DECISION ("what URL SHOULD the
# new button call?", "which endpoint should the button call — create or new?") does
# NOT fire; the container branch drops `has`/`holds` so a repro the customer CAN
# answer ("which page HAS the broken link?") is left alone. The Arabic call/contain
# branches require the relative pronoun الذي/التي (an identity clause), and the
# button-link branch requires a ما هو identity head — so a decision ("هل يجب أن
# يستدعي الزر …", "هل تريد تغيير رابط الزر …", "عندما يستدعيها الزر …") never matches.
_LOCATE_CODE_IDENTITY = re.compile(
    # EN identity: "what/which [is the] [exact] endpoint/route/url/path … <UI element>"
    # (no `should`/`shall` in the gap → excludes a NEW-target design decision).
    r"\b(?:what|which)\b(?:\s+(?:is|are|'s))?\s+(?:the\s+)?(?:exact\s+|full\s+|correct\s+)?"
    r"(?:api\s+)?(?:endpoint|route|url|path)\b(?:(?!\bshould\b|\bshall\b)[^?\n]){0,70}?"
    r"\b(?:button|link|element|screen|control|icon|tab|menu)\b"
    # EN caller (2026-10-07): "<endpoint/url/route/path> … does/do/did/will THE/YOUR/… <app|
    # portal|frontend|client|dashboard> … call/hit/invoke/request/fetch/post/send". The app
    # (not only a UI control) that CALLS an endpoint — the same discover-it-yourself offload.
    # The MANDATORY does+determiner+call-verb frame excludes a want/preference DECISION
    # ("what endpoint do YOU want the portal to call", "what URL does the client WANT") — hence
    # these tokens are NOT in the verb-less element set above (fable #588: that over-fired).
    r"|\b(?:what|which)\b(?:\s+(?:is|are|'s))?\s+(?:the\s+)?(?:exact\s+|full\s+|correct\s+)?"
    r"(?:api\s+)?(?:endpoint|route|url|path)\b[^?\n]{0,30}?"
    r"\b(?:does|do|did|will)\s+(?:the|your|our|their|its|this|that)\s+"
    r"(?:[^?\n]{0,25}?\s)?(?:portal|front-?end|client|dashboard|app|application)\b"
    # forbid a bare `to` before the call-verb: a true offload has a FINITE verb ("portal
    # CALL"), whereas "to call" only arises in a want/expect/tell DECISION frame hiding the
    # decision verb in the gap ("does the admin WANT the portal TO call") — fable #588 R2.
    r"(?:(?!\bto\b)[^?\n]){0,20}?\b(?:calls?|hits?|invokes?|requests?|fetch(?:es)?|posts?|sends?|use[sd]?)\b"
    # EN container: "which component/page/file/screen/view … contains/renders/implements … <UI element>"
    # (drops has/holds → excludes "which page has the broken link" repro-localization).
    r"|\bwhich\b[^?\n]{0,25}?\b(?:component|page|file|screen|view|module)\b[^?\n]{0,30}?"
    r"\b(?:contains?|renders?|implements?|defines?)\b[^?\n]{0,25}?"
    r"\b(?:button|link|element|control)\b"
    # AR: "الرابط/المسار الذي يستدعيه (هذا) (ال)زر" — a relative clause asking WHICH route a button calls.
    r"|(?:الذي|التي)\s+يستدعي(?:ه|ها)\s*(?:هذا\s+)?(?:ال)?زر"
    # AR (2026-10-07): the caller is the APP / PORTAL / FRONTEND / CLIENT, not only a button —
    # "(المسار) الذي تستدعيه/يستدعيه (ال)(بوابة|واجهة|تطبيق|…)". The resumptive pronoun ه/ها is
    # MANDATORY: without it the noun is the verb's OBJECT ("الدالة التي تستدعي بوابة الدفع" = the
    # function that calls the payment GATEWAY) — a grounded disambiguation, not a caller (fable
    # #588). الذي/التي + call-verb + ه keeps it an identity clause; MOST decisions never match,
    # the residual being a decision that EMBEDS the clause ("هل تريد تغيير المسار الذي يستدعيه
    # التطبيق …") — the same accepted hole the زر branch already carries.
    r"|(?:الذي|التي)\s+(?:يستدعي|تستدعي)(?:ه|ها)\s+(?:ال)?"
    r"(?:بوابة|واجهة|تطبيق|موقع|عميل|فرونت|front-?end|client|portal|app)"
    # AR: "ما هو رابط/مسار (ال)زر" — the button's link/route under an identity head.
    r"|(?<!\w)[وف]?ما\s+ه(?:و|ي)\s+(?:رابط|مسار)\s+(?:ال)?زر"
    # AR: "الذي يحتوي على (هذا) (ال)زر" — a relative clause asking WHICH container holds a button.
    r"|(?:الذي|التي)\s+يحتوي\s+على[^?\n]{0,25}?(?:ال)?زر",
    re.I,
)

# 2026-09-29 (alex spec_1ea0674fdbb94e81 / Aya cert bug, Backend v1 todo 2/3): the
# planner localized the bug (manual issuance checks only DIRECT course enrollment)
# but then asked the customer «أين يُخزَّن تسجيل الدبلوم أو أين توجد الدالة
# المصحّحة» = "where is diploma enrollment STORED, or where is the corrected
# FUNCTION?" — a DATA-MODEL / schema locate it does itself with search_codebase
# (the answer was MAS_TRA_Courses + the B2BService fan-out — all indexed). #566's
# _LOCATE_CODE_IDENTITY catches "which endpoint/page does the BUTTON call" but not
# this "where is <concept> STORED / which table|function holds it" variant. Same
# OFFLOAD class, a third detector folded into the predicate (NOT a widening of the
# redundant-URL regex the header warns against).
#
# Precision: anchored on a LOCATE frame (where is … stored/located/defined) over a
# CODE/DATA-MODEL noun. EN forbids should/shall in the gap and excludes "where do
# users/customers/I …", so a DESIGN decision ("where SHOULD we store it?", "which
# table should hold it?") or a repro ("where do users see the error?") never fires.
# AR requires the storage/locate verb to follow أين/وين DIRECTLY, so a decision
# ("أين يجب أن يُخزَّن" — يجب sits between أين and the verb) never matches.
_LOCATE_DATA_MODEL = re.compile(
    # EN: "where is [the] <code/data noun> … stored/located/defined/implemented"
    r"\bwhere\b(?:(?!\bshould\b|\bshall\b|\bdo\s+(?:users?|customers?|i)\b)[^?\n]){0,50}?"
    r"\b(?:function|method|logic|table|column|field|model|entity|record|enrol?lment|"
    r"repository|query|schema|handler)\b"
    r"(?:(?!\bshould\b|\bshall\b)[^?\n]){0,45}?"
    r"\b(?:stored|saved|persisted|located|defined|implemented|kept|lives?|resides?)\b"
    # EN: "which table/column/field/model/entity/repository/function … stores/holds/contains/implements"
    r"|\bwhich\b[^?\n]{0,25}?\b(?:table|column|field|model|entity|repository|function|method)\b"
    r"[^?\n]{0,35}?\b(?:stores?|holds?|contains?|persists?|implements?|defines?)\b"
    # AR: "أين/وين <…> يُخزَّن/مخزّن/محفوظ" — where is <X> STORED (data-location offload).
    r"|(?:أين|وين)\s+(?:يُخزَّن|يُخزن|يخزن|يُحفظ|يحفظ|مخزّن|مخزَّن|محفوظ)"
    # AR: "أين يوجد/توجد/يقع <code noun>" — where is the logic/function/table/code.
    r"|(?:أين|وين)\s+(?:يوجد|توجد|يقع|تقع)[^؟?\n]{0,15}?"
    r"(?:منطق|المنطق|دالة|الدالة|الدّالة|الكود|كود|جدول|الجدول|الحقل|العمود|الكلاس|الاستعلام)",
    re.I,
)

# 2026-09-30 (cert-bug "grant certificate to a list of trainees", Backend v1 todo
# 3/3): after LOCATING the filter itself, the planner still punted a pure code-SYMBOL
# lookup onto the (non-technical) customer — "ما اسم دالة البحث الموحّد عن التسجيل حسب
# نوع الدورة، وفي أي ملف توجد؟ … لا أريد تخمين اسمها حتى لا يفشل البناء." Asking the
# customer for the NAME of a function/method/class and WHICH FILE it lives in is the
# agent's OWN search_codebase / grep job — the same OFFLOAD class as the logs and the
# `which file implements X` families. The existing detectors all missed it:
# `_SELF_SERVE_DIAGNOSTIC` only knew the English "which file implements X", and
# `_LOCATE_CODE_IDENTITY` is anchored on a UI element (button/link/component) — neither
# covers a bare "name of the function" / "في أي ملف". This is a SEPARATE detector (a
# code-SYMBOL identity / file-location ask), folded into the predicate — NOT a widening
# of the UI-anchored regex the header above warns about.
#
# Precision (must not re-drive a GROUNDED disambiguation — cf. the grounded-FP test's
# "… أو اسم الدالة/الشاشة … لتحديد نقطة التحقق الصحيحة"): the AR name branch is anchored
# on the identity head "ما اسم <symbol>" (never a bare "أو اسم …"), so a grounded
# among-found disambiguation stays False; and it forbids …جديد right after the symbol
# so a naming DECISION ("ما اسم الدالة الجديدة؟") stays out. The AR file branch demands
# a location verb (توجد/تقع/معرّف/…) so "في أي ملف تريد وضع الإعداد؟" (a decision) stays
# out; the EN branches forbid `new`/`should` in the gap for the same reason.
_LOCATE_SYMBOL_IDENTITY = re.compile(
    # EN: "what/which [is|'s] the [exact] name of the <function|method|class|service|…>"
    r"\b(?:what|which)\b(?:['’]s|\s+(?:is|are))?\s+(?:the\s+)?(?:exact\s+|correct\s+|full\s+)?"
    r"name\s+of\s+(?:the\s+)?(?:(?!\bnew\b)[^?\n]){0,25}?"
    r"\b(?:function|method|class|service|handler|module|helper|repositor(?:y|ies)|repo)\b"
    # EN: "in which file is <the symbol|it> defined/located/declared/implemented/found/lives"
    r"|\bin\s+which\s+file\b(?:(?!\bshould\b)[^?\n]){0,40}?"
    r"\b(?:defined|located|declared|implemented|found|lives?|resides?)\b"
    # AR: "ما (هو/هي) اسم (ال)<symbol>" — the NAME of an EXISTING code symbol.
    r"|[وف]?ما\s+(?:ه(?:و|ي)\s+)?(?:اسم|إسم)\s+(?:ال)?"
    r"(?:دالة|دالّة|وظيفة|ميثود|method|function|كلاس|class|صنف|خدمة|معالج|هاندلر|handler|موديول|module|واجهة|استعلام|كويري|query)"
    r"(?!\s*(?:ال)?جديد)"
    # AR: "(و)في/بأي ملف … <locate verb>" — which FILE a symbol lives in.
    r"|[وفب]?في\s+أي(?:ّ)?\s+ملف\b[^?\n]{0,25}?"
    r"(?:توجد|تقع|يقع|يوجد|موجودة?|مُعرّفة?|معرّفة?|تُعرّف|يُعرّف|يعرّف|يحوي|يحتوي|تعريف)"
    r"|بأي(?:ّ)?\s+ملف\b[^?\n]{0,25}?"
    r"(?:توجد|تقع|يقع|يوجد|موجودة?|معرّفة?|يحوي|يحتوي)",
    re.I,
)


def asks_user_to_self_serve_diagnostic(question: str) -> bool:
    """True when a clarification offloads READ-ONLY investigation the agent does
    itself (read/share logs, stack traces, run/test/reproduce an endpoint, locate a
    file, IDENTIFY which internal endpoint a UI element calls / which component
    holds a UI element, or IDENTIFY the NAME of a code symbol / WHICH FILE it lives
    in) onto the customer, OR asks the customer about INFRA / EDGE
    TOPOLOGY they cannot answer (load balancer / CDN / reverse proxy / web server /
    SSE buffering / X-Accel-Buffering). Such a question must never reach them — the
    agent has search_codebase / read_file / run_command / live logs, and infra is
    the operator's domain. Pure; never raises."""
    q = str(question or "")
    if not q:
        return False
    return bool(
        _SELF_SERVE_DIAGNOSTIC.search(q)
        or _INFRA_TOPOLOGY.search(q)
        or _LOCATE_CODE_IDENTITY.search(q)
        or _LOCATE_DATA_MODEL.search(q)
        or _LOCATE_SYMBOL_IDENTITY.search(q)
    )


# 2026-09-29 (spec_d322bb76, founder rebuild-from-scratch subscription task): the
# customer PASTED six Stripe price IDs verbatim (price_1ToNnl…, price_1ToNo5…, …)
# plus the upgrade-timing answer, yet the planner asked them to "provide (1) the
# six actual Stripe Price IDs … and (2) confirm [timing]" — asking for concrete
# values the request already handed over. Same redundant-clarification defect as
# the URL case above, but the URL/path detector can't see it (a Stripe id is not a
# route) and the LLM answerability_gate hedged on the COMPOUND multi-value ask, so
# the spec hard-failed and it was stamped a plain (invisible) planner_needs_
# clarification. This is a SEPARATE, precise mechanism (NOT a widening of
# _ASKS_URL_IDENTITY) — the LLM answerability_gate owns the general class; this is
# the deterministic safety net that keeps SISA's `redundant_clarification` signal
# from going blind on the pasted-identifier shape (mirrors the separate
# `asks_user_to_self_serve_diagnostic` mechanism above).
#
# A structured, pasted identifier: a known prefix + `_` + an alphanumeric body
# that CONTAINS AT LEAST ONE DIGIT. The digit rule is what keeps false positives
# near zero — real ids carry digits, ordinary snake_case code a customer pastes
# (api_gateway, sub_categories, prod_backend) does not, so it never matches.
# Two-segment Stripe keys (sk_live_…, pk_test_…, rk_live_…) are admitted
# explicitly; UUIDs match too.
_PASTED_ID_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:sk|pk|rk)_(?:live|test)_|"
    r"(?:price|prod|sku|whsec|cus|sub|acct|pi|ch|txn|seti|tok|api|key)_)"
    r"(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{6,}\b"
    r"|(?<![A-Za-z0-9_])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
    re.I,
)

# The QUESTION asks the customer to SUPPLY an id / key / secret / token. Note
# `value` is deliberately NOT a qualifying noun — "provide the exact value for the
# default discount" is a legitimate product decision, not a request for a pasted id.
_ASKS_FOR_IDENTIFIER = re.compile(
    r"\b(?:provide|give|share|send|paste|specify|supply|need|tell\s+me)\b"
    r"[^?\n]{0,40}?\b(?:ids?|identifiers?|price\s*ids?|product\s*ids?|"
    r"api\s*keys?|keys?|secrets?|tokens?)\b"
    r"|\b(?:what|which)\b(?:\s+(?:is|are|'s))?\s+(?:the\s+)?[^?\n]{0,40}?"
    r"\b(?:ids?|identifiers?|price\s*ids?|product\s*ids?|api\s*keys?|keys?|"
    r"secrets?|tokens?)\b",
    re.I,
)

# When the question names a SPECIFIC id kind, only a pasted token of THAT kind
# makes it redundant — so a customer who pasted a `cus_…` id while the planner
# legitimately asks for a `price` id is NOT falsely stamped (the exact
# over-labelling the 2026-09-14 precision fix above cleaned up). A generic
# "id"/"identifier" ask with no named kind is satisfied by any structured token.
_KIND_TO_PREFIX: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("price", ("price",)),
    ("product", ("prod",)),
    ("webhook", ("whsec",)),
    ("secret", ("whsec", "sk", "rk")),
    ("customer", ("cus",)),
    ("subscription", ("sub",)),
    ("api key", ("sk", "pk", "rk", "api")),
    ("key", ("sk", "pk", "rk", "api", "key")),
)


def _named_id_kinds(question_lower: str) -> set:
    """The pasted-token prefixes that would satisfy the SPECIFIC id kinds named in
    the question (word-boundary matched, so 'monkey' never counts as 'key'). Empty
    when the question only asks for a generic id/identifier. Pure."""
    out: set = set()
    for kw, prefixes in _KIND_TO_PREFIX:
        if re.search(r"\b" + re.escape(kw) + r"\b", question_lower):
            out.update(prefixes)
    return out


def clarification_asks_pasted_identifier(question: str, request: str) -> bool:
    """True when the planner's clarification asks the customer to SUPPLY a concrete
    identifier / key / secret / token while the request ALREADY contains a verbatim
    structured identifier token (a Stripe price_/prod_/sk_live_ id, a UUID, …) —
    i.e. it asks for a value it was already handed. Both conditions are required;
    when the question names a specific kind, the pasted token must match that kind.
    Errs toward precision (near-zero false positives). Pure; never raises."""
    q = str(question or "")
    a = str(request or "")
    if not q or not a:
        return False
    if not _ASKS_FOR_IDENTIFIER.search(q):
        return False
    prefixes: set = set()
    has_uuid = False
    for m in _PASTED_ID_TOKEN.finditer(a):
        tok = m.group(0)
        if "_" in tok:
            prefixes.add(tok.split("_", 1)[0].lower())
        else:
            has_uuid = True
    if not prefixes and not has_uuid:
        return False
    named = _named_id_kinds(q.lower())
    if named:
        # A specific kind was asked for → require a pasted token of that kind.
        return any(p in prefixes for p in named)
    # Generic id/identifier ask → any structured pasted token counts.
    return bool(prefixes or has_uuid)


def clarification_is_redundant_ask(question: str, request: str) -> bool:
    """The full redundant-clarification test used by the pipeline stamp: the
    question asks for information the request already contains — either a URL/path
    identity (`clarification_redundant`) OR a concrete pasted identifier
    (`clarification_asks_pasted_identifier`). Pure; never raises."""
    return (clarification_redundant(question, request)
            or clarification_asks_pasted_identifier(question, request))
