"""AI-COMMON-4 explicitly preserves the boundary: AI generates content,
Google publishing is a separate concern. Static-analysis check (no
pytest.mark.asyncio needed) that none of the new post-generation modules
import `google_client`.
"""

import ast
import inspect

import app.services.ai.post_factory as post_factory
import app.services.ai.post_prompts as post_prompts
import app.services.ai.post_provider_config as post_provider_config
import app.services.ai.post_router_generator as post_router_generator
import app.services.ai.post_validation as post_validation
import app.services.gmb_post_generation_service as post_service


def test_no_google_client_import_in_post_generation_modules():
    modules = (
        post_factory, post_prompts, post_provider_config,
        post_router_generator, post_validation, post_service,
    )
    for module in modules:
        source = inspect.getsource(module)
        tree = ast.parse(source)
        imported_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported_names.add(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imported_names.add(alias.name)
        assert not any("google_client" in name for name in imported_names), module.__name__
