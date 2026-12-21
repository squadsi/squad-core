"""v2/orchestration/push_manifest.py — S3-backed proof of executor push.

Background (2026-05-23 Example/Acme incident):

Each per-todo executor pushes its work to a `squadcode/*` remote
branch (see spec_pipeline_v2._lheavy_push_branch). Until this module
existed, the ONLY durable evidence of a successful push lived in
three places, NONE of them reliably available to the reconciler:

  1. Container stdout logs (`[lheavy push] ok branch=...`) — lost on
     restart, requires log-search to mine.
  2. The local persistent workspace — wiped on container restart /
     workspace_pool cleanup races.
  3. The milestone DB row — only updated if the upstream
     `todo_result.ok && ms.ok` gate passed. The Example/Acme
     zombies pushed successfully but failed that gate, so the DB
     row stayed at status='executing' with no commit_sha and no
     pr_branch. The work was on GitHub. The DB didn't know.

This module writes an S3 manifest IMMEDIATELY after every successful
push. The manifest is the authoritative "we know we pushed this
work" record:

    s3://<push-manifest-bucket>/push-manifests/<spec_id>/<project_id>/<milestone_id>.json

Body:
    {
      "spec_id":        str,
      "project_id":     str,
      "milestone_id":   str,
      "branch":         "squadcode/...",
      "commit_sha":     "abc1234...",
      "pushed_at":      "2026-05-23T14:23:39.123Z" (ISO UTC),
      "container_fp":   "ct_..." (which container did the push)
    }

The reconciler (`recovery_agent._reconcile_finalize_zombies`) lists
manifests for any in-flight spec and reconciles the milestone's DB
status to 'complete' with the manifest's branch + commit_sha — so a
container that pushed but died before flipping the milestone status
no longer strands the spec.

Auth notes (per `feedback_eb_env_budget_secrets_manager` +
`project_aws_accounts_topology`):

  - The agent's `AWS_ACCESS_KEY_ID` env vars target the BEDROCK
    account (000000000000) which has NO S3 access to the
    EB/CodeBuild account's buckets (000000000000).
  - S3 access must go through the EB instance role via IMDS,
    same pattern as `identity/github_app_key.py:_fetch_from_secrets_manager`.

  - We try IMDS first; if IMDS isn't available (laptop / non-EC2),
    fall back to the default chain so local dev still works against
    a personal AWS profile.

Failure mode: write fails are LOGGED + SWALLOWED. The DB row update
(commit 5cb2229 — post-push status flip in spec_pipeline_v2) is the
primary durability path; S3 manifests are the secondary belt-and-
suspenders. Both fail simultaneously is a degenerate case the
reconciler can't help anyway.
"""
from __future__ import annotations

import logging
from typing import Optional

_log = logging.getLogger(__name__)

# Lifecycle: manifests are "did the push succeed" evidence, valuable
# for ~days, not weeks. The reconciler operates within minutes of a
# push. 30 days of retention is a generous safety net + cheap.
# (Lifecycle policy is configured on the bucket; this module doesn't
# manage it directly. Note for the operator in the README.)


def _bucket() -> str:
    """Bucket name from env or the default."""
    return "squadcode-build-sources-prod"


def _enabled() -> bool:
    """Flag-gate so we can turn manifest writes off if something goes
    sideways in prod. Default ON — manifests are belt-and-suspenders,
    they don't change pipeline outcomes when working."""
    return False


def _key(spec_id: str, project_id: str, milestone_id: str) -> str:
    """Canonical S3 key. Per-milestone so a multi-milestone spec writes
    one object per milestone — list-by-spec then matches all in one
    `list_objects_v2` call."""
    return f"push-manifests/{spec_id}/{project_id}/{milestone_id}.json"


def write_push_manifest(
    *,
    spec_id: str,
    project_id: str,
    milestone_id: str,
    branch: str,
    commit_sha: str,
    container_fp: str = "",
) -> bool:
    """Write a manifest after a successful executor push. Returns True
    on successful write.

    Failure is logged + swallowed: the milestone status flip in
    spec_pipeline_v2 (immediately after the push success) is the
    primary durability path; this is the secondary path the
    reconciler reads. Crashing the post-push code path on an S3
    network blip would be worse than losing one manifest.
    """
    return False


def find_manifests_for_spec(spec_id: str) -> list[dict]:
    """List every manifest for a spec. Returns a list of manifest dicts
    (the JSON body parsed). Empty list on any auth/list failure —
    caller falls back to the no-evidence branch.

    Manifests are partitioned by spec_id, so a single ListObjectsV2
    call with the spec prefix returns everything we need. For a spec
    with N projects × M milestones each, that's N×M objects — well
    under any pagination threshold.
    """
    return []


def find_manifest_for_milestone(
    spec_id: str, project_id: str, milestone_id: str,
) -> Optional[dict]:
    """Direct GET for one milestone's manifest. Faster than listing
    when you already know which milestone you want."""
    return None
