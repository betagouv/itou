# Delete target on error.
# https://www.gnu.org/software/make/manual/html_node/Errors.html#Errors
# > This is almost always what you want make to do, but it is not historical
# > practice; so for compatibility, you must explicitly request it
.DELETE_ON_ERROR:

# Global tasks.
# =============================================================================
LINTER_CHECKED_DIRS := config itou scripts tests
PGDATABASE ?= itou
REQUIREMENTS_PATH ?= requirements/dev.txt
PIP_COMPILE_OPTIONS :=
NETWORK_MODE := online

ifdef $(XDG_CACHE_HOME)
	CACHEDIR := $(XDG_CACHE_HOME)
else
	CACHEDIR := $(HOME)/.cache
endif
CACHEDIR := $(CACHEDIR)/itou
DBDUMP ?= $(CACHEDIR)/development_db.dump

VIRTUAL_ENV ?= .venv
export PATH := $(VIRTUAL_ENV)/bin:$(PATH)

.PHONY: runserver venv buckets quality fix compile-deps update_snapshots

runserver: $(VIRTUAL_ENV)
	python manage.py runserver $(RUNSERVER_DOMAIN)

$(VIRTUAL_ENV): $(REQUIREMENTS_PATH)
ifeq "$(NETWORK_MODE)" "online"
	uv venv --clear
	uv pip sync --require-hashes $^
	touch $@
else
	@echo "Skipping virtualenv dependencies sync due to NETWORK_MODE=$(NETWORK_MODE)."
endif

venv: $(VIRTUAL_ENV)

buckets: $(VIRTUAL_ENV)
	python manage.py configure_buckets

PIP_COMPILE_FLAGS := --directory requirements/ --no-strip-extras --generate-hashes $(PIP_COMPILE_OPTIONS)
compile-deps: $(VIRTUAL_ENV)
	uv pip compile $(PIP_COMPILE_FLAGS) -o base.txt base.in
	uv pip compile $(PIP_COMPILE_FLAGS) -o test.txt test.in
	uv pip compile $(PIP_COMPILE_FLAGS) -o dev.txt dev.in

quality: $(VIRTUAL_ENV)
	ruff format --check $(LINTER_CHECKED_DIRS)
	ruff check $(LINTER_CHECKED_DIRS)
	djlint --lint --check itou
	find * -type f -name '*.sh' -exec shellcheck --external-sources {} +
	python manage.py makemigrations --check --dry-run --noinput || (echo "⚠ Missing migration ⚠"; exit 1)
	python manage.py collectstatic --no-input
	python manage.py findstatic favicon.ico vendor/theme-inclusion/stylesheets/app.css vendor/jquery/jquery.min.js
	# Make sure pytest help is still accessible.
	pytest --help >/dev/null
	@BRAND_ERRORS=$$(git grep -i --color=always 'la plateforme de l.inclusion' | grep -v 'La plateforme de l’inclusion'); \
	if [ -n "$$BRAND_ERRORS" ]; then echo "Notre marque s’écrit : « La plateforme de l’inclusion » :\n\n$$BRAND_ERRORS"; exit 1; fi
	@BRAND_IN_TPL=$$(git grep -i --color=always '[l]a plateforme de l.inclusion' itou/templates | grep -v /legal/terms/); \
	if [ -n "$$BRAND_IN_TPL" ]; then echo "Utilise {% brand %} plutôt que : « La plateforme de l’inclusion » dans les templates\n\n$$BRAND_IN_TPL"; exit 1; fi

fast_fix: $(VIRTUAL_ENV)
	ruff format $(LINTER_CHECKED_DIRS)
	ruff check --fix $(LINTER_CHECKED_DIRS)
	find * -type f -name '*.sh' -exec shellcheck --external-sources --format=diff {} + | git apply --allow-empty

fix: fast_fix
	djlint --reformat itou

update_snapshots: $(VIRTUAL_ENV)
	@find tests -name '*.ambr' | sort | while read -r ambr; do \
		py=$$(printf '%s' "$$ambr" | sed 's#/__snapshots__/#/#; s#\.ambr$$#.py#'); \
		if [ -f "$$py" ]; then \
			printf '%s\n' "$$py"; \
		else \
			printf '⚠ orphaned snapshot, no test module: %s\n' "$$ambr" >&2; \
		fi; \
	done | sort -u | xargs --no-run-if-empty \
		pytest --snapshot-update --numprocesses=logical

# Django.
# =============================================================================

.PHONY: populate_db

# After migrate

populate_db: $(VIRTUAL_ENV)
	python manage.py populate_db all

# Tests.
# =============================================================================

.PHONY: test

test: $(VIRTUAL_ENV)
	pytest --numprocesses=logical --create-db $(TARGET)

# Docker shell.
# =============================================================================

.PHONY: shell_on_django_container shell_on_django_container_as_root shell_on_postgres_container

shell_on_django_container:
	docker exec -ti itou_django /bin/bash

shell_on_django_container_as_root:
	docker exec -ti --user root itou_django /bin/bash

shell_on_postgres_container:
	docker exec -ti itou_postgres /bin/bash

# Database.
# =============================================================================

.PHONY: dumpcreate dumprestore resetdb

dumpcreate: $(VIRTUAL_ENV)
	dropdb --if-exists $(PGDATABASE)
	createdb $(PGDATABASE)
	python manage.py migrate
	$(MAKE) populate_db
	mkdir -p $(CACHEDIR)
	pg_dump --format=c --dbname=$(PGDATABASE) --file=$(DBDUMP)

# There are no dependencies on fixtures, allowing developers to manage their DB dump manually.
dumprestore: $(VIRTUAL_ENV)
	dropdb --if-exists $(PGDATABASE)
	createdb $(PGDATABASE)
	pg_restore --dbname=$(PGDATABASE) $(DBDUMP)
	python manage.py migrate

DBREADY := 0
$(DBDUMP): itou/fixtures/*/*.sql itou/fixtures/*/*.json itou/*/fixtures.py itou/fixtures/django/dynamic.py
	$(MAKE) dumpcreate
	$(eval DBREADY := 1)

# Recreate the database when fixtures change.
resetdb: $(DBDUMP)
	if [ $(DBREADY) = 0 ]; then $(MAKE) dumprestore; fi
