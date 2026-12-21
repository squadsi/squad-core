"""Ruby/PHP PRODUCER-fact extractors must skip test files — a route defined in
a test/spec is fixture noise, not a served route. The python/go/java producer
walks already skip tests; #636 added the test-skip to the ruby/php CONSUMER
walks; this closes the parity gap on their PRODUCER walks (fable follow-up on
#636 — a Sinatra fake API in `spec/support/` or a Laravel route in a feature
test would otherwise seed a phantom producer contract).
"""
import v2.contracts.php as php
import v2.contracts.ruby as rb


def _diff(path: str, lines: list[str]) -> dict[str, str]:
    body = ("--- a/%s\n+++ b/%s\n@@ -1,0 +1,%d @@\n" % (path, path, len(lines))
            + "".join("+" + ln + "\n" for ln in lines))
    return {path: body}


def test_ruby_producer_skips_spec_file():
    route = "  get '/api/widgets' do"
    assert rb.extract_producer_facts(_diff("spec/support/fake_api.rb", [route])) == []
    assert any(f.url == "/api/widgets" for f in
               rb.extract_producer_facts(_diff("app/api/server.rb", [route])))


def test_php_producer_skips_test_file():
    route = "        Route::get('/api/widgets', 'WidgetController@index');"
    assert php.extract_producer_facts(_diff("tests/Feature/RouteTest.php", [route])) == []
    assert any(f.url == "/api/widgets" for f in
               php.extract_producer_facts(_diff("routes/web.php", [route])))
