"""
consensus.py — Multi-model consensus and parallel agent coordination.

Inspired by github.com/massgen/massgen

Key concepts:
1. Multiple models analyze the same task in parallel
2. Models can see summaries of each other's progress
3. Convergence detection: stop when no new insights
4. Voting: consensus required before execution
5. Disagreement surfacing: show conflicts to user
"""

import asyncio
import os
import time
from dataclasses import dataclass, field
from enum import Enum


class ModelProvider(Enum):
    """Available model providers."""
    CLAUDE = "claude"
    OPENAI = "openai"
    GOOGLE = "google"
    GROQ = "groq"


@dataclass
class AgentVote:
    """Single agent's vote on a solution."""
    agent_id: str
    provider: ModelProvider
    vote: str              # "approve", "reject", "abstain"
    confidence: float      # 0-1
    reasoning: str
    concerns: list[str] = field(default_factory=list)


@dataclass
class ConsensusResult:
    """Result of multi-agent consensus."""
    approved: bool
    votes: list[AgentVote]
    agreement_ratio: float
    combined_concerns: list[str]
    convergence_rounds: int
    total_time_ms: int

    @property
    def summary(self) -> str:
        approve_count = sum(1 for v in self.votes if v.vote == "approve")
        reject_count = sum(1 for v in self.votes if v.vote == "reject")
        return f"{approve_count}/{len(self.votes)} approve, {reject_count} reject"


@dataclass
class SharedInsight:
    """Insight shared between agents."""
    agent_id: str
    round_num: int
    insight: str
    confidence: float
    timestamp: float = field(default_factory=time.time)


class ConsensusHub:
    """
    Shared hub for agent coordination.
    Agents can post insights and see others' progress.
    """

    def __init__(self, task_id: str):
        self.task_id = task_id
        self.insights: list[SharedInsight] = []
        self.round_num = 0
        self._lock = asyncio.Lock()

    async def post_insight(self, agent_id: str, insight: str, confidence: float):
        """Post an insight visible to all agents."""
        async with self._lock:
            self.insights.append(SharedInsight(
                agent_id=agent_id,
                round_num=self.round_num,
                insight=insight,
                confidence=confidence,
            ))

    async def get_others_insights(self, agent_id: str) -> list[SharedInsight]:
        """Get insights from other agents."""
        return [i for i in self.insights if i.agent_id != agent_id]

    def advance_round(self):
        """Move to next convergence round."""
        self.round_num += 1

    def check_convergence(self, threshold: float = 0.05) -> bool:
        """
        Check if agents have converged (no significant new insights).
        Returns True if last round added < threshold new information.
        """
        if self.round_num < 2:
            return False

        current_round = [i for i in self.insights if i.round_num == self.round_num]
        prev_round = [i for i in self.insights if i.round_num == self.round_num - 1]

        if not prev_round:
            return False

        # Simple heuristic: if current round has few new insights with low confidence
        avg_confidence = sum(i.confidence for i in current_round) / max(len(current_round), 1)
        return avg_confidence < threshold


# ═══════════════════════════════════════════════════════════════════════════════
# Multi-Model Analysis
# ═══════════════════════════════════════════════════════════════════════════════

async def run_parallel_analysis(
    task: str,
    project: dict,
    providers: list[ModelProvider] = None,
    max_rounds: int = 3,
) -> ConsensusResult:
    """
    Run parallel analysis with multiple models, sharing insights.

    Args:
        task: The task to analyze
        project: Project configuration
        providers: Which models to use (default: all available)
        max_rounds: Maximum convergence rounds

    Returns:
        ConsensusResult with votes and combined analysis
    """
    start_time = time.time()

    # Determine available providers
    if providers is None:
        providers = _get_available_providers()

    if len(providers) < 2:
        # Single model fallback
        return await _single_model_analysis(task, project, providers[0] if providers else ModelProvider.CLAUDE)

    # Create shared hub
    hub = ConsensusHub(task_id=f"consensus-{int(time.time())}")

    # Run parallel analysis rounds
    for round_num in range(max_rounds):
        hub.advance_round()

        # Run all agents in parallel
        tasks = [
            _run_agent_round(provider, task, project, hub, round_num)
            for provider in providers
        ]
        await asyncio.gather(*tasks)

        # Check convergence
        if hub.check_convergence():
            print(f"[consensus] Converged after {round_num + 1} rounds")
            break

    # Collect votes
    votes = await _collect_votes(providers, task, project, hub)

    # Calculate consensus
    approve_votes = [v for v in votes if v.vote == "approve"]
    agreement_ratio = len(approve_votes) / len(votes) if votes else 0

    # Combine concerns
    all_concerns = []
    for vote in votes:
        all_concerns.extend(vote.concerns)
    unique_concerns = list(set(all_concerns))

    return ConsensusResult(
        approved=agreement_ratio >= 0.67,  # 2/3 majority required
        votes=votes,
        agreement_ratio=agreement_ratio,
        combined_concerns=unique_concerns,
        convergence_rounds=hub.round_num,
        total_time_ms=int((time.time() - start_time) * 1000),
    )


def _get_available_providers() -> list[ModelProvider]:
    """Get list of available model providers based on env vars."""
    available = []

    if os.getenv("ANTHROPIC_API_KEY"):
        available.append(ModelProvider.CLAUDE)

    if os.getenv("OPENAI_API_KEY"):
        available.append(ModelProvider.OPENAI)

    if os.getenv("GOOGLE_API_KEY"):
        available.append(ModelProvider.GOOGLE)

    if os.getenv("GROQ_API_KEY"):
        available.append(ModelProvider.GROQ)

    # Always have at least Claude
    if not available:
        available.append(ModelProvider.CLAUDE)

    return available


async def _run_agent_round(
    provider: ModelProvider,
    task: str,
    project: dict,
    hub: ConsensusHub,
    round_num: int,
):
    """Run one round of analysis for a single agent."""
    from agent.collaborate import build_analysis_prompt
    from agent.core import build_agent, run_agent

    # Get insights from other agents
    others_insights = await hub.get_others_insights(provider.value)

    # Build context with others' insights
    context = ""
    if others_insights:
        context = "\n\n## Insights from Other Analysts\n"
        for insight in others_insights[-5:]:  # Last 5 insights
            context += f"- [{insight.agent_id}] (confidence {insight.confidence:.0%}): {insight.insight}\n"

    # Build prompt
    prompt = build_analysis_prompt(
        project.get("repos", {}),
        lang="en",
        task=task,
    )

    if context:
        prompt += context
        prompt += "\n\nConsider these insights. Add NEW information, don't repeat what others found."

    try:
        # Build and run agent with specific provider
        agent_obj, tools, _ = build_agent(
            project_id=project.get("id", ""),
            project=project,
            system_prompt_override=prompt,
            readonly=True,
            force_provider=provider.value if provider != ModelProvider.CLAUDE else None,
        )

        result = await run_agent(
            agent_obj, [], task,
            tools=tools,
            system_prompt=prompt,
            recursion_limit=15,
        )

        # Extract and post insight
        insight = _extract_key_insight(result if isinstance(result, str) else str(result))
        confidence = _estimate_confidence(result if isinstance(result, str) else str(result))

        await hub.post_insight(provider.value, insight, confidence)

    except Exception as e:
        print(f"[consensus] {provider.value} round {round_num} failed: {e}")
        await hub.post_insight(provider.value, f"Analysis failed: {e}", 0.0)


async def _collect_votes(
    providers: list[ModelProvider],
    task: str,
    project: dict,
    hub: ConsensusHub,
) -> list[AgentVote]:
    """Collect final votes from all agents."""
    votes = []

    # Compile all insights for voting context
    all_insights = "\n".join([
        f"- [{i.agent_id}] {i.insight}"
        for i in hub.insights
    ])

    vote_prompt = f"""
## VOTING ON ANALYSIS

Task: {task}

Combined insights from all analysts:
{all_insights}

Based on the collective analysis, vote on whether this task is ready for execution.

**Vote**: approve / reject / abstain
**Confidence**: 0-1 (how confident in your vote)
**Reasoning**: Why this vote
**Concerns**: List any remaining concerns (even if approving)

Respond in this exact format:
VOTE: approve
CONFIDENCE: 0.85
REASONING: The analysis covers all affected files and the approach is sound.
CONCERNS: ["Edge case X not fully explored", "Performance impact unclear"]
"""

    for provider in providers:
        try:
            # Quick vote call (not full analysis)
            from agent.core import build_agent, run_agent

            agent_obj, tools, _ = build_agent(
                project_id=project.get("id", ""),
                project=project,
                system_prompt_override=vote_prompt,
                readonly=True,
                force_provider=provider.value if provider != ModelProvider.CLAUDE else None,
            )

            result = await asyncio.wait_for(
                run_agent(agent_obj, [], "Cast your vote", tools=tools, recursion_limit=5),
                timeout=30,
            )

            vote = _parse_vote(provider, result if isinstance(result, str) else str(result))
            votes.append(vote)

        except Exception as e:
            print(f"[consensus] {provider.value} vote failed: {e}")
            votes.append(AgentVote(
                agent_id=provider.value,
                provider=provider,
                vote="abstain",
                confidence=0.0,
                reasoning=f"Vote failed: {e}",
            ))

    return votes


def _extract_key_insight(analysis: str) -> str:
    """Extract the most important insight from an analysis."""
    if not analysis:
        return "No insight"

    # Look for conclusion or summary sections
    import re

    patterns = [
        r"(?i)conclusion[:\s]+(.+?)(?:\n\n|\Z)",
        r"(?i)summary[:\s]+(.+?)(?:\n\n|\Z)",
        r"(?i)key finding[:\s]+(.+?)(?:\n\n|\Z)",
    ]

    for pattern in patterns:
        match = re.search(pattern, analysis, re.DOTALL)
        if match:
            return match.group(1).strip()[:200]

    # Fallback: first substantive paragraph
    paragraphs = [p.strip() for p in analysis.split("\n\n") if len(p.strip()) > 50]
    if paragraphs:
        return paragraphs[0][:200]

    return analysis[:200]


def _estimate_confidence(analysis: str) -> float:
    """Estimate confidence based on analysis quality."""
    if not analysis:
        return 0.0

    score = 0.5  # Base

    # Positive signals
    if "found" in analysis.lower() or "identified" in analysis.lower():
        score += 0.1
    if "file:" in analysis.lower() or "line" in analysis.lower():
        score += 0.1  # Specific references
    if len(analysis) > 500:
        score += 0.1  # Substantial analysis

    # Negative signals
    if "unclear" in analysis.lower() or "uncertain" in analysis.lower():
        score -= 0.1
    if "could not" in analysis.lower() or "failed" in analysis.lower():
        score -= 0.2

    return max(0.0, min(1.0, score))


def _parse_vote(provider: ModelProvider, response: str) -> AgentVote:
    """Parse vote from agent response."""
    import json
    import re

    vote = "abstain"
    confidence = 0.5
    reasoning = ""
    concerns = []

    # Parse VOTE
    vote_match = re.search(r"(?i)VOTE[:\s]+(\w+)", response)
    if vote_match:
        v = vote_match.group(1).lower()
        if v in ["approve", "yes", "ok"]:
            vote = "approve"
        elif v in ["reject", "no", "block"]:
            vote = "reject"

    # Parse CONFIDENCE
    conf_match = re.search(r"(?i)CONFIDENCE[:\s]+([\d.]+)", response)
    if conf_match:
        try:
            confidence = float(conf_match.group(1))
        except ValueError:
            pass

    # Parse REASONING
    reason_match = re.search(r"(?i)REASONING[:\s]+(.+?)(?:CONCERNS|\Z)", response, re.DOTALL)
    if reason_match:
        reasoning = reason_match.group(1).strip()

    # Parse CONCERNS
    concerns_match = re.search(r"(?i)CONCERNS[:\s]+(\[.+?\])", response, re.DOTALL)
    if concerns_match:
        try:
            concerns = json.loads(concerns_match.group(1))
        except json.JSONDecodeError:
            # Try simple list parsing
            concerns = [c.strip() for c in concerns_match.group(1).strip("[]").split(",")]

    return AgentVote(
        agent_id=provider.value,
        provider=provider,
        vote=vote,
        confidence=confidence,
        reasoning=reasoning[:500],
        concerns=concerns,
    )


async def _single_model_analysis(task: str, project: dict, provider: ModelProvider) -> ConsensusResult:
    """Fallback for single model (no consensus needed)."""
    return ConsensusResult(
        approved=True,  # Single model auto-approves
        votes=[AgentVote(
            agent_id=provider.value,
            provider=provider,
            vote="approve",
            confidence=0.7,
            reasoning="Single model analysis (no consensus required)",
        )],
        agreement_ratio=1.0,
        combined_concerns=[],
        convergence_rounds=1,
        total_time_ms=0,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Integration with SquadCode State Machine
# ═══════════════════════════════════════════════════════════════════════════════

def build_consensus_gate(consensus: ConsensusResult) -> tuple[bool, str]:
    """
    Gate execution based on consensus result.
    Returns (can_execute, message).
    """
    if not consensus.approved:
        reject_reasons = [
            f"- {v.agent_id}: {v.reasoning}"
            for v in consensus.votes if v.vote == "reject"
        ]
        msg = (
            f"⚠️ *Consensus not reached* ({consensus.summary})\n\n"
            f"**Rejection reasons:**\n" + "\n".join(reject_reasons)
        )
        return False, msg

    if consensus.combined_concerns:
        concerns_str = "\n".join(f"- {c}" for c in consensus.combined_concerns[:5])
        msg = (
            f"✅ *Consensus reached* ({consensus.summary})\n\n"
            f"**Noted concerns:**\n{concerns_str}"
        )
        return True, msg

    return True, f"✅ *Consensus reached* ({consensus.summary})"
