"""GMB-AUDIT-1: Google Business Profile deep audit.

Layout (see docs/GMB_AUDIT_ARCHITECTURE.md):
  snapshot.py   normalized, Google-shape-free audit input + raw-payload parsers
  collector.py  fresh, read-only Google collection (each source independent)
  catalog.py    the versioned check catalogue (metadata + rule functions)
  checks/       rule functions, one module per area
  engine.py     runs the catalogue -> findings (pure)
  scoring.py    domain scores, coverage, confidence, risk gate (pure)
  ai.py         AI intelligence layer: prompt, schema, validator, template fallback
"""
