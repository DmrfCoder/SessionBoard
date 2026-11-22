"""One subpackage per host (Codex, Claude, Antigravity, TRAE): reading its sessions, starting turns,
handling its hooks and installing its integration (decisions.md D3).

A host module may import tatai.paths, tatai.identity and the leaf helpers of
tatai.core; it never imports another host or the core modules that dispatch
across hosts. See docs/design/backend-split-plan.md, section 3.
"""
