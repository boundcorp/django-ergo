.PHONY: dev deps venv docker_build format test freeze clean

# Dev utilities
dev:
	make deps
	bin/dc up -d

deps:
	make venv
	make docker_build
	make frontend_deps

frontend_deps:
	cd frontend && npm install

docker_build:
	bin/dc build

docker_build_clean:
	bin/dc build --no-cache

format:
	ruff format .
	ruff check --fix .

venv:
	uv venv .venv
	uv pip install -e "..[legacy,bots,browser,images,observability,telegram,prometheus]" -e ".[distributed]"

precommit:
	make format
	make test
	make freeze

freeze:
	uv pip freeze | grep -vE '^(ergonaut|-e |django-ergo)' > requirements.freeze.txt

# CI Pipeline & Tests
test:
	pytest

test_aio:
	bin/dc run --rm backend pytest --ds=ergonaut.settings.test_settings_aio -v

test_backend_coverage:
	pytest --cov=ergonaut/apps --cov-config=.coveragerc --cov-report html --cov-report term
	echo "View coverage report: file://$${PWD}/htmlcov/index.html"

# Data management
dump_fixtures:
	bin/djmanage dumpdata --natural-primary --natural-foreign --format json --indent 2 users

clean:
	find . -name '*.pyc' -delete

# Build assets before `uv build` / `python -m build` for published packages.
frontend_bundle:
	cd ../packages/ergo-chat-ui && npm ci && npm run build
	cd frontend && npm ci && npm run build
	python3 build_frontend.py
