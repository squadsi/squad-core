"""
eval/ — model bake-off harness.

Runs the same canonical input through every Bedrock-available model
and stores outputs for human evaluation. The operator (not the
system) picks which model wins per pipeline stage.

Entry points:
  - eval.runner.run_stage(stage, fixture_id, model_ids=None) — CLI / API
  - eval.report.markdown_for(fixture_id) — side-by-side comparison MD
"""
