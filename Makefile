test: ## Run every test (no network, no API keys)
	uv run --frozen pytest -n auto --maxprocesses 10
.PHONY: test

gen: ## Regenerate the API schema, TypeScript types and Rust method allowlist
	uv run --frozen python -m factory_graph.api.schema --gen ui
.PHONY: gen
