"""Permission tiers and the remote cap (decisions.md D7, product-release-plan.md 4.4).

The cap is "the highest tier the board may run at when the decision comes
through the relay or Feishu". A remote decision on a ticket whose endpoint runs
at a tier above the cap can only deny: approving it from afar would grant more
than the owner allowed for remote use. Where the settings live is the caller's
business; this module only takes the values.
"""
from tatai.core.approvals import model

ASK = 'ask'
AUTO_EDIT = 'auto_edit'
TURBO = 'turbo'
HOST = 'host'  # the host's own settings apply; the board opens no tickets
TIERS = (ASK, AUTO_EDIT, TURBO)
# A cap below every tier: remote devices may only deny.
DENY_ONLY = 'deny_only'
CAPS = (DENY_ONLY, ASK, AUTO_EDIT, TURBO)

_RANK = {DENY_ONLY: 0, ASK: 1, AUTO_EDIT: 2, TURBO: 3}
REMOTE_VIAS = frozenset({model.VIA_REMOTE, model.VIA_FEISHU})


def tier_rank(tier):
    """Unknown tiers (including `host`) count as the most permissive, so a cap always restricts them."""
    return _RANK[tier] if tier in TIERS else _RANK[TURBO]


def cap_rank(cap):
    """Unknown caps count as `deny_only` (fail closed); None means no cap is set."""
    return _RANK.get(cap, 0)


def allowed_decisions(tier, remote_cap, via, options=model.DECISIONS):
    """The decisions `via` may take on a ticket of an endpoint at `tier`, among `options`.

    - local (the owner at this computer) and system (expiry) are never capped;
    - remote and Feishu: with no cap (None) every option; when the cap ranks
      below the endpoint's tier, only the deny decisions;
    - an unknown `via` is treated as remote.
    """
    options = model.clean_options(options)
    if via in (model.VIA_LOCAL, model.VIA_SYSTEM):
        return options
    if remote_cap is None:
        return options
    if cap_rank(remote_cap) < tier_rank(tier):
        return [d for d in options if d in model.DENY_DECISIONS]
    return options


def make_store_policy(tier_for, remote_cap):
    """A policy callable for ApprovalStore: `tier_for(ticket_dict)` returns the endpoint's
    current tier, `remote_cap()` the current cap (both read by the caller from settings)."""
    def policy(ticket, decided_by):
        via = (decided_by or {}).get('via') or model.VIA_REMOTE
        if model.is_business_ticket(ticket):
            if via not in (model.VIA_LOCAL, model.VIA_REMOTE, model.VIA_SYSTEM):
                return []
            return [d for d in model.option_ids(ticket.get('options')) if d in model.BUSINESS_DECISIONS]
        return allowed_decisions(tier_for(ticket), remote_cap(), via, ticket.get('options') or ())
    return policy
