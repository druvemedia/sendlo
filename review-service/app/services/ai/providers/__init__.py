"""Concrete AI providers live here. This is the ONLY package in
review-service permitted to import a provider SDK or know a model name.

RC-2 AI: `template_generator.TemplateQuestionnaireGenerator` (deterministic,
structural — not an LLM). RC-4 will add the review generator.
A real LLM questionnaire/review provider (SDK + credentials + approval)
is still pending.
"""
