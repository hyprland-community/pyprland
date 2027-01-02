# Run tests quickly
quicktest:
    uv run pytest -q tests

# Run pytest with optional parameters
debug *params='tests':
    uv run pytest --pdb -s {{params}}

# Remove compiled bytecode (__pycache__) so source edits are picked up on next run.
# This environment uses unchecked-hash .pyc invalidation, which Python will not
# auto-revalidate against source changes, so stale bytecode can silently run.
clean-pyc:
    find . -name __pycache__ -type d -not -path './.venv/*' -exec rm -rf {} +

# Start the documentation website in dev mode
website: gendoc
    npm i
    npm run docs:dev

# Run linting and dead code detection
lint:
    uv run mypy --install-types --non-interactive --check-untyped-defs pyprland
    uv run ruff format pyprland
    uv run ruff check --fix pyprland
    uv run --all-groups pylint -E pyprland
    uv run flake8 pyprland
    uv run vulture --ignore-names 'event_*,run_*,fromtop,frombottom,fromleft,fromright,instance' pyprland scripts/v_whitelist.py

# Run version registry checks
vreg:
    uv run --group vreg ./tests/vreg/run_tests.sh

# Build documentation
doc:
    uv run pdoc --docformat google ./pyprland

# Generate wiki pages
wiki:
    ./scripts/generate_plugin_docs.py
    ./scripts/check_plugin_docs.py

# Generate plugin documentation from source
gendoc:
    python scripts/generate_plugin_docs.py

# Generate codebase overview from module docstrings
overview:
    python scripts/generate_codebase_overview.py

# Archive documentation for a specific version (creates static snapshot)
archive-docs version:
    cd site && ./make_version.sh {{version}}

# Create a new release
release:
    uv lock --upgrade
    git add uv.lock
    ./scripts/make_release

# Generate and open HTML coverage report
htmlcov:
    uv run coverage run --source=pyprland -m pytest tests -q
    uv run coverage html
    uv run coverage report
    @if command -v xdg-open >/dev/null 2>&1; then xdg-open ./htmlcov/index.html || echo "Could not open the coverage report automatically"; else echo "Coverage report: $(pwd)/htmlcov/index.html"; fi

# Run mypy type checks on pyprland
types:
    uv run mypy --check-untyped-defs pyprland

# Build C client - release (~17K)
compile-c-client:
    gcc -O2 -o client/pypr-client client/pypr-client.c

# Build C client - debug with symbols
compile-c-client-debug:
    gcc -g -O0 -o client/pypr-client client/pypr-client.c

# Build Rust client via Cargo - release with LTO (~312K)
compile-rust-client:
    cargo build --release --manifest-path client/pypr-rs/Cargo.toml
    cp client/pypr-rs/target/release/pypr-client client/pypr-client

# Build Rust client via Cargo - debug
compile-rust-client-debug:
    cargo build --manifest-path client/pypr-rs/Cargo.toml
    cp client/pypr-rs/target/debug/pypr-client client/pypr-client

# Build Rust client via rustc - release (~375K)
compile-rust-client-simple:
    rustc -C opt-level=3 -C strip=symbols client/pypr-client.rs -o client/pypr-client

# Build Rust client via rustc - debug
compile-rust-client-simple-debug:
    rustc client/pypr-client.rs -o client/pypr-client

# Build GUI frontend static assets
gui-build:
    cd pyprland/gui/frontend && npm install && npm run build

# Start GUI frontend dev server (hot-reload) + backend API server
gui-dev:
    cd pyprland/gui/frontend && npm install && npm run dev &
    uv run pypr-gui --port 8099 --no-browser

# Launch the GUI (production mode — serves pre-built frontend)
gui *args='':
    uv run pypr-gui {{args}}
