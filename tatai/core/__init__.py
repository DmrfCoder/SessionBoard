"""Board core: session state, follow-up queue and outbox, continuation merging, event stream (decisions.md D3).

While the backend split is under way, modules here still import the flat
modules of scripts/ by bare name; the entry scripts keep scripts/ on sys.path.
See docs/design/backend-split-plan.md.
"""
