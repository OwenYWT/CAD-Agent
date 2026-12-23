"""Task-local, unapproved planning state. No mutable state lives on the shared planner."""
from dataclasses import dataclass, field

from app.contracts.acceptance_v2 import RequirementBindingError
from app.contracts.provider_budget import ProviderBudgetError
from app.domain.design_state import ReviewRound
from app.execution.canonical import canonical_sha256


@dataclass
class ReviewSession:
    limit: int
    baseline: dict | None = None
    history: list[ReviewRound] = field(default_factory=list)
    calls: int = 0

    def reserve(self):
        if self.calls >= self.limit:
            raise ProviderBudgetError('planning_budget_exhausted', '本轮规划预算已用完，尚未完成独立复核。',
                                      details={'used': self.calls, 'limit': self.limit})
        self.calls += 1

    def context(self):
        # An explicit retry may import older rounds. Keep the full record for
        # cycle detection without growing the model input on every retry.
        rounds = self.history[-self.limit:]
        return {
            'planning_calls_remaining': self.limit - self.calls,
            'review_history': [r.model_dump(mode='json', exclude_defaults=True, exclude={'proposal_digest'})
                               for r in rounds],
            'earlier_review_count': len(self.history) - len(rounds),
        }

    def record(self, review, design, inspection, catalog):
        digest = canonical_sha256([design, inspection, catalog])
        # A new objection or a changed proposal may warrant the same action again.
        # Detect cycles across earlier rounds, including a return to an old proposal.
        issue = ReviewRound(revision=len(self.history) + 1, decision=review.decision,
                            explanation=review.explanation, issues=review.issues, proposal_digest=digest)
        if any(prior.proposal_digest == digest and prior.decision == issue.decision
               and prior.issues == issue.issues and prior.explanation == issue.explanation
               for prior in self.history):
            raise RequirementBindingError('design_review_conflict',
                '同一方案和验收条件重复出现相同分歧，本轮未执行建模。' + review.explanation[:1000],
                details={'decision': review.decision})
        self.history.append(issue)
