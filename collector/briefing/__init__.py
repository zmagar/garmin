"""The morning briefing: facts, template, guard, model, push, decision.

The template is the source of truth. The model may reword it; anything it changes
is checked (``guard``) and a reply that fails is thrown away in favour of the
template. Nothing in this package computes a health number: every value comes from
a Phase 4 view or from ``analysis_config``.
"""
