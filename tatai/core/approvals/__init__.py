"""Approval tickets (decisions.md D7): host-neutral, HTTP-free, thread-safe.

- ``model``: vocabulary (endpoints, channels, kinds, decisions, states), the
  ticket record and the cleaning of host text shown on cards;
- ``store``: ``ApprovalStore`` (open, query, decide, expire, withdraw, restart
  recovery, change notifications, metadata persistence);
- ``rules``: in-memory ``allow_session`` rules and the board-side ``auto_edit``
  judgment;
- ``policy``: tiers and the remote cap.

The interface and state machine are documented in docs/design/approvals.md.
"""
from tatai.core.approvals import model, policy, rules, store
from tatai.core.approvals.model import (
    ALLOW_ONCE, ALLOW_SESSION, APPROVED, CANCELLED, DECISIONS, DENIED, DENY, DENY_AND_STOP, DENY_WITH_MESSAGE,
    EXPIRED, PENDING, STATES, SUPERSEDED, clean_text,
    KIND_BUSINESS, CHANNEL_BUSINESS, APPROVE, REJECT, BUSINESS_DECISIONS, BUSINESS_ALLOW_DECISIONS,
    BUSINESS_DENY_DECISIONS, DEFAULT_BUSINESS_OPTIONS, DEFAULT_BUSINESS_EXPIRES_SEC,
    MIN_BUSINESS_EXPIRES_SEC, MAX_BUSINESS_EXPIRES_SEC, MAX_BUSINESS_METADATA_BYTES, MAX_OPTION_LABEL_CHARS,
    REQUIRED_BUSINESS_METADATA_KEYS, is_business_ticket, option_ids, clean_business_options,
    validate_business_metadata, validate_business_binding,
)
from tatai.core.approvals.policy import allowed_decisions
from tatai.core.approvals.rules import SessionRules, auto_edit_allows, rule_for_request, rules_from_claude_suggestions
from tatai.core.approvals.store import ApprovalStore, DecideResult, Resolution, SESSION_MISMATCH, BINDING_MISMATCH

__all__ = [
    'KIND_BUSINESS', 'CHANNEL_BUSINESS', 'APPROVE', 'REJECT', 'BUSINESS_DECISIONS',
    'BUSINESS_ALLOW_DECISIONS', 'BUSINESS_DENY_DECISIONS', 'DEFAULT_BUSINESS_OPTIONS',
    'DEFAULT_BUSINESS_EXPIRES_SEC', 'MIN_BUSINESS_EXPIRES_SEC', 'MAX_BUSINESS_EXPIRES_SEC',
    'MAX_BUSINESS_METADATA_BYTES', 'MAX_OPTION_LABEL_CHARS', 'REQUIRED_BUSINESS_METADATA_KEYS',
    'is_business_ticket', 'option_ids', 'clean_business_options', 'validate_business_metadata',
    'validate_business_binding', 'SESSION_MISMATCH', 'BINDING_MISMATCH',
    'ALLOW_ONCE', 'ALLOW_SESSION', 'APPROVED', 'ApprovalStore', 'CANCELLED', 'DECISIONS', 'DENIED', 'DENY',
    'DENY_AND_STOP', 'DENY_WITH_MESSAGE', 'DecideResult', 'EXPIRED', 'PENDING', 'Resolution', 'STATES',
    'SUPERSEDED', 'SessionRules', 'allowed_decisions', 'auto_edit_allows', 'clean_text', 'model', 'policy',
    'rule_for_request', 'rules', 'rules_from_claude_suggestions', 'store',
]
