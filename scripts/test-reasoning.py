"""
Test the reasoning engine against real production data.
Run on EB: sudo docker exec $(sudo docker ps -q --filter name=agent) python3 scripts/test-reasoning.py
"""
import sys
sys.path.insert(0, "/app")

task_arabic = "احتساب نسبة الحضور غير صحيح احضر فيديو 20 دقيقة نفس نسبة زيادة 3دقائق"
task_english = "The attendance percentage calculation is incorrect - watching a 20 minute video gives the same percentage increase as watching 3 minutes"
project_id = "proj_7a66add3f9f1"
tenant_id = "tenant_b83fc28346c2f74d"

print("=" * 80)
print(f"TASK: {task_arabic}")
print(f"TRANSLATED: {task_english}")
print(f"PROJECT: {project_id} (Studyportal)")
print("=" * 80)

from v2.reasoning.engine import reason

result = reason(task_english, project_id, tenant_id, user_language="ar")

print(f"\nTime: {result.reasoning_time_ms}ms")
print(f"Steps: {result.steps_completed}")
print(f"Entry point: {result.entry_point}")
print(f"Read order ({len(result.read_order)}):")
for i, fp in enumerate(result.read_order[:10], 1):
    print(f"  {i}. {fp}")
print(f"Search terms: {result.search_terms[:10]}")
print(f"Should ask: {result.clarification.should_ask}")
if result.clarification.should_ask:
    print(f"Question: {result.clarification.question}")
else:
    print(f"PROCEED — enough context!")
    print(f"What we know: {result.clarification.what_we_know}")

print(f"\n{'=' * 80}")
print("AGENT CONTEXT (injected into prompt):")
print("=" * 80)
print(result.context_for_agent)
