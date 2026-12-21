"""spec_59a5cc37 (2026-07-23): a token-correct default flip the view ignores.

The executor flipped `mode = signal<SignInMode>('password')` → `'otp'` (one line,
green CI), but the sign-in template reads `mode()` ZERO times and renders no OTP
UI → the login page shows the password form while the OTP flow fires and
dead-ends. Not a contract bug (single repo); the redgreen probe is blind to it
(honest test red→red = discarded; shallow test red→green = falsely confirmed).

selector_coherence catches the class deterministically: a default flip of a
field that is BRANCHED ON in the component, whose paired template never reads the
field, is an internal re-do. These tests pin BOTH sides — it fires on the real
bug and stays silent on benign flips (the false-positive floor that gates the
rollout).
"""
from v2.selector_coherence import (
    analyze_ts,
    corrective_directive,
    detect_default_flips,
    find_violations,
)

# The real diff that shipped (trimmed to the flipped line).
OTP_DIFF = """\
diff --git a/src/app/views/auth/sign-in/sign-in.component.ts b/src/app/views/auth/sign-in/sign-in.component.ts
--- a/src/app/views/auth/sign-in/sign-in.component.ts
+++ b/src/app/views/auth/sign-in/sign-in.component.ts
@@ -27,7 +27,7 @@
-  protected readonly mode    = signal<SignInMode>('password');
+  protected readonly mode    = signal<SignInMode>('otp');
"""

TS_SRC = """\
type SignInMode = 'password' | 'otp';
@Component({ templateUrl: './sign-in.component.html' })
export class SignInComponent {
  protected readonly mode = signal<SignInMode>('otp');
  protected setMode(next: SignInMode): void {
    this.mode.set(next);
    const c = this.form.controls.password;
    if (next === 'otp') { c.clearValidators(); } else { c.setValidators(V); }
  }
  async onSubmit() { if (this.mode() === 'otp') { await this.submitOtpRequest(); } }
}
"""

# Template that NEVER reads mode (the real bug).
TPL_BLIND = """\
<form [formGroup]="form" (ngSubmit)="onSubmit()">
  <input formControlName="loginName" />
  <input formControlName="password" type="password" />
  <ui-button [config]="{ type: 'submit' }" />
</form>
"""

# Template that DOES branch on mode (coherent — the view reflects the selector).
TPL_WIRED = """\
<form [formGroup]="form" (ngSubmit)="onSubmit()">
  <input formControlName="loginName" />
  @if (mode() === 'password') { <input formControlName="password" /> }
  @if (mode() === 'otp') { <input formControlName="code" /> }
</form>
"""

TS_PATH = "src/app/views/auth/sign-in/sign-in.component.ts"
TPL_PATH = "src/app/views/auth/sign-in/sign-in.component.html"


def _reader(ts=TS_SRC, tpl=TPL_BLIND):
    def read(rel):
        if rel == TS_PATH:
            return ts
        if rel == TPL_PATH:
            return tpl
        return None
    return read


# ── detection ────────────────────────────────────────────────────────────────

def test_detects_the_real_default_flip():
    flips = detect_default_flips(OTP_DIFF)
    assert len(flips) == 1
    f = flips[0]
    assert f.name == "mode" and f.old == "password" and f.new == "otp"
    assert f.file.endswith("sign-in.component.ts")


# ── the real bug fires ───────────────────────────────────────────────────────

def test_flags_flip_when_template_is_blind_to_the_selector():
    viols = find_violations(OTP_DIFF, _reader(tpl=TPL_BLIND))
    assert len(viols) == 1
    v = viols[0]
    assert v["field"] == "mode" and v["new"] == "otp"
    assert v["confidence"] == "high"          # component drives form controls
    assert "never reads `mode`" in v["detail"]


def test_directive_names_the_field_and_the_fix():
    viols = find_violations(OTP_DIFF, _reader(tpl=TPL_BLIND))
    d = corrective_directive(viols)
    assert "SELECTOR_COHERENCE_VIOLATION" in d
    assert "mode" in d and "@if (mode() === 'otp')" in d


# ── false-positive floor: benign flips stay silent ───────────────────────────

def test_no_violation_when_template_reads_the_field():
    # same flip, but the view branches on mode → coherent
    viols = find_violations(OTP_DIFF, _reader(tpl=TPL_WIRED))
    assert viols == []


def test_non_selector_config_flip_is_ignored():
    # a plain constant that is never branched on → not a selector, never fires
    diff = (
        "+++ b/src/app/config.ts\n"
        "-  readonly apiBase = 'v1';\n"
        "+  readonly apiBase = 'v2';\n"
    )
    src = "export class Config { readonly apiBase = 'v2'; getUrl() { return this.apiBase + '/x'; } }"
    def read(rel):
        return src if rel == "src/app/config.ts" else None
    assert find_violations(diff, read) == []


def test_non_ts_flip_is_ignored():
    # a C# default flip is out of the TS/Angular detector's scope → silent
    diff = (
        "+++ b/Controllers/AccountController.cs\n"
        "-  private string mode = \"password\";\n"
        "+  private string mode = \"otp\";\n"
    )
    assert find_violations(diff, lambda r: "if (mode == \"otp\") {}") == []


def test_missing_template_is_a_loud_skip_not_a_violation():
    # templateUrl points at a file the reader can't find → skip, never a false re-do
    def read(rel):
        return TS_SRC if rel == TS_PATH else None
    assert find_violations(OTP_DIFF, read) == []


def test_inline_template_blind_still_fires():
    ts_inline = (
        "export class C {\n"
        "  mode = signal<M>('otp');\n"
        "  f() { if (this.mode() === 'otp') {} }\n"
        "  template: `<input formControlName=\"password\" />`\n"
        "}\n"
    )
    diff = (
        "+++ b/c.component.ts\n"
        "-  mode = signal<M>('password');\n"
        "+  mode = signal<M>('otp');\n"
    )
    v = analyze_ts(detect_default_flips(diff)[0], ts_inline, lambda r: None)
    assert v is not None and v["field"] == "mode"


def test_inline_template_wired_is_silent():
    ts_inline = (
        "export class C {\n"
        "  mode = signal<M>('otp');\n"
        "  f() { if (this.mode() === 'otp') {} }\n"
        "  template: `@if (mode() === 'otp') { <input formControlName=\"code\" /> }`\n"
        "}\n"
    )
    diff = (
        "+++ b/c.component.ts\n"
        "-  mode = signal<M>('password');\n"
        "+  mode = signal<M>('otp');\n"
    )
    assert analyze_ts(detect_default_flips(diff)[0], ts_inline, lambda r: None) is None
