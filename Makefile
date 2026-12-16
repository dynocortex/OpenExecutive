.PHONY: dev stop test test-changed lint check eval docker clean install discord embed-outputs

install:
	cd packages/core && uv sync
	cd packages/ui && npm install

# The dev recipe sources the repo-root .env into the process env of both apps:
# - the UI needs it because Next.js only auto-loads packages/ui/.env*, so
#   Auth.js never saw AUTH_SECRET etc. (issue #44);
# - the API needs it because BACKEND_SHARED_SECRET / BACKEND_ALLOWED_ORIGINS
#   are read from os.environ, not pydantic Settings — dotenv alone doesn't
#   surface them, silently leaving the API gate open.
# Note: exported values win over packages/ui/.env.local for duplicate keys.
# .env values must be shell-safe: quote anything containing spaces or `$`.
#
# Both apps listen on 127.0.0.1 only, so other machines on the network can't
# reach a notebook's dev install. The API always does: the web app reaches it
# server-side (/api/backend), and without BACKEND_SHARED_SECRET it would answer
# anyone who reaches it. With Google or SSO sign-in set up, OE_DEV_HOST
# (e.g. 0.0.0.0) widens the web app alone.
#
# The Demo page's /fixtures routes (a reset wipes the whole install) are off
# unless OE_FIXTURES_ENABLED is set: in the shell, in .env, or as
# `make dev OE_FIXTURES_ENABLED=1`.
#
# For these two, a value given on the command line or in the shell wins over
# .env, so `make dev OE_FIXTURES_ENABLED=1` works even where .env (copied
# from an older .env.example) holds a blank `OE_FIXTURES_ENABLED=`.
#
# Local login: when Google sign-in isn't set up the UI has no sign-in at
# all, so it stays on 127.0.0.1 whatever OE_DEV_HOST says, and
# both apps get OE_LOCAL_LOGIN=1: the UI requires it before offering the
# "Open" button, and the API then refuses requests not addressed to this
# computer (DNS rebinding). The flag and the loopback bind must travel
# together — the flag alone would hand the owner's seat to the whole network —
# so this recipe is the only thing that sets it, and otherwise it exports the
# flag EMPTY, which also shadows any value in packages/ui/.env*.
# scripts/devMode.mjs makes the call with the app's own rule over the settings
# the app will see (including packages/ui/.env.local). If AUTH_SECRET is blank
# everywhere, the run gets a throwaway one (you click "Open" again after a
# restart).
dev:
	@echo "Starting Open Executive..."
	@[ -d packages/ui/node_modules ] || { echo "Installing the web app's packages (first run only)..."; cd packages/ui && npm install; }
	@given_fixtures=$${OE_FIXTURES_ENABLED:-}; given_host=$${OE_DEV_HOST:-}; \
	if [ -f .env ]; then set -a; . ./.env; set +a; fi; \
	[ -z "$$given_fixtures" ] || export OE_FIXTURES_ENABLED="$$given_fixtures"; \
	[ -z "$$given_host" ] || OE_DEV_HOST="$$given_host"; \
	mode=$$(cd packages/ui && node --no-warnings --experimental-strip-types scripts/devMode.mjs) || \
	  { echo "Could not work out how to start the web app. Open Executive needs Node 22.6 or newer."; exit 1; }; \
	export OE_LOCAL_LOGIN=; ui_host=$${OE_DEV_HOST:-127.0.0.1}; \
	if [ "$$mode" != sign-in ]; then \
	  echo "Google sign-in is not set up, so this uses local login: open http://localhost:3000 on this computer."; \
	  [ "$$ui_host" = 127.0.0.1 ] || echo "Local login listens on 127.0.0.1 only, so OE_DEV_HOST=$$ui_host is ignored."; \
	  export OE_LOCAL_LOGIN=1; ui_host=127.0.0.1; \
	elif [ "$$ui_host" != 127.0.0.1 ]; then \
	  echo "OE_DEV_HOST=$$ui_host: the web app listens there, so other machines on your network can reach it."; \
	fi; \
	if [ "$$mode" = local-login-no-secret ]; then \
	  AUTH_SECRET=$$(node -e "process.stdout.write(require('crypto').randomBytes(32).toString('base64'))"); export AUTH_SECRET; \
	fi; \
	(cd packages/core && exec uv run uvicorn openexecutive.api.main:app --reload --host 127.0.0.1 --port 8000) & \
	cd packages/ui && exec npm run dev -- -H "$$ui_host"

# What a host app checks itself against (docs/auth.md, "Host origins"):
# the navigation, the host list and the API description, written without
# running the app or holding its secrets.
EMBED_OUT ?= dist/embed
embed-outputs:
	cd packages/ui && node --no-warnings --experimental-strip-types scripts/embed-outputs.mjs ../../$(EMBED_OUT)
	cd packages/core && uv run python ../../scripts/export-openapi.py ../../$(EMBED_OUT)/openapi.json
	@echo "Wrote $(EMBED_OUT)/embed-manifest.json, host-list.json and openapi.json"

stop:
	@lsof -ti :8000 -ti :3000 2>/dev/null | xargs kill -9 2>/dev/null || true
	@echo "Stopped."

test:
	cd packages/core && uv run pytest tests/ -v --tb=short

# The fast inner loop: only the test files that cover what this branch changed
# (scripts/changed_tests.py), with the same env handling as `check`. Run
# `make check` once before the first push; CI covers the rest.
test-changed:
	@files=$$(python3 scripts/changed_tests.py --base $(BASE)); \
	if [ -z "$$files" ]; then echo "No changed code under packages/core maps to a test file."; exit 0; fi; \
	echo "$$files"; \
	base=$${TMPDIR:-/tmp}/oe-pytest-$$$$; status=0; \
	cd packages/core && env -u BACKEND_SHARED_SECRET -u OE_PUBLIC_DEPLOYMENT -u SAAS_MODE \
		uv run pytest $$files -n auto --dist loadfile -q --basetemp="$$base" || status=$$?; \
	rm -rf "$$base"; exit $$status

lint:
	cd packages/core && uv run ruff check openexecutive/ && uv run mypy openexecutive/

# Everything CI checks, in one command. Unsets the two env vars that make
# full-app tests 401 or fail at import (see CLAUDE.md -> Testing), builds the
# UI only when packages/ui differs from BASE, then runs the PR rules. Test
# temp files go to RAM when /dev/shm (Linux) has 2 GB free, as in CI: the
# per-test SQLite setup is mostly disk syncs, and tmpfs makes them free. A run
# peaks near 1 GB, so a small /dev/shm (Docker's default is 64 MB) falls back to
# $TMPDIR or /tmp. Set TEST_TMPDIR to choose.
BASE ?= origin/main
TEST_TMPDIR ?= $(shell free=$$(df -Pk /dev/shm 2>/dev/null | awk 'NR==2 {print $$4}'); \
	if [ "$${free:-0}" -ge 2097152 ]; then echo /dev/shm; else echo "$${TMPDIR:-/tmp}"; fi)
# Each run gets its own pytest base dir (by process id), removed after: the
# default, $TMPDIR/pytest-of-<user>, is shared with every other run by the same
# user, such as a self-hosted CI runner on this machine (.github/workflows/ci.yml).
check: lint
	base=$(TEST_TMPDIR)/oe-pytest-$$$$; status=0; \
	cd packages/core && env -u BACKEND_SHARED_SECRET -u OE_PUBLIC_DEPLOYMENT TMPDIR=$(TEST_TMPDIR) \
		uv run pytest tests/unit/ tests/integration/ -n auto --dist loadfile -q --basetemp="$$base" || status=$$?; \
	rm -rf "$$base"; exit $$status
	@if ! git diff --quiet $$(git merge-base $(BASE) HEAD) -- packages/ui \
		|| [ -n "$$(git ls-files --others --exclude-standard packages/ui)" ]; then \
		cd packages/ui && npm run build; \
	else echo "packages/ui unchanged - skipping UI build"; fi
	python3 scripts/pr_checks.py --base $(BASE)

eval:
	cd packages/core && uv run python ../../evals/run_evals.py \
		--scenarios openexecutive/evals/_scenarios/ \
		--output ../../evals/results/

# --env-file makes ${VAR} interpolation in docker-compose.yml read the
# repo-root .env (compose only auto-reads docker/.env otherwise). The
# containers additionally load the full .env via each service's env_file.
COMPOSE_ENV_FILE := $(if $(wildcard .env),--env-file .env,)

docker:
	docker compose $(COMPOSE_ENV_FILE) -f docker/docker-compose.yml up --build

docker-down:
	docker compose $(COMPOSE_ENV_FILE) -f docker/docker-compose.yml down

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf packages/core/.venv packages/core/.mypy_cache packages/core/.ruff_cache
	rm -rf packages/ui/node_modules packages/ui/.next

discord:
	cd packages/core && uv run python -m openexecutive.integrations.discord_bot

seed-knowledge:
	cd packages/core && uv run python -c "from openexecutive.knowledge.loader import seed_builtin_knowledge; import asyncio; asyncio.run(seed_builtin_knowledge())"
