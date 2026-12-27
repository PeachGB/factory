test: ## Run every test (no network, no API keys)
	uv run --frozen pytest
.PHONY: test
