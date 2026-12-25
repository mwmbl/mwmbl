FROM node:hydrogen-bullseye as front-end

COPY front-end /front-end
WORKDIR /front-end
RUN npm install && npm run build


FROM python:3.11.12-bookworm as base

ENV PYTHONFAULTHANDLER=1 \
    PYTHONHASHSEED=random \
    PYTHONUNBUFFERED=1

WORKDIR /app

FROM base as builder

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# Install Rust toolchain (required by maturin to compile the mwmbl_rank extension)
# Install clang/libclang-dev for bindgen (used by xgboost_lib-sys)
# Install patchelf so maturin can bundle libxgboost.so into the wheel RPATH
RUN apt-get update && \
    apt-get install -y clang libclang-dev patchelf && \
    rm -rf /var/lib/apt/lists/*

RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
    | sh -s -- -y --default-toolchain stable
ENV PATH="/root/.cargo/bin:${PATH}"

# Create a /venv directory & environment.
# This directory will be copied into the final stage of docker build.
RUN uv venv /venv

# Copy only the necessary files to build/install the python package.
# mwmbl/resources is needed because build.rs turns wiki_stats.json into the table
# wiki.rs embeds at compile time.
COPY pyproject.toml uv.lock /app/
COPY mwmbl /app/mwmbl
COPY mwmbl_rank /app/mwmbl_rank
RUN mkdir -p /app/rust/mwmbl_core /app/rust/index_server
COPY rust/mwmbl_core /app/rust/mwmbl_core
COPY rust/index_server /app/rust/index_server

# Working directory is /app
# Install from uv.lock so the image ships the versions the tests ran against: uv pip
# install resolves against PyPI and ignores the lockfile (#403). --no-editable puts the
# package in the venv rather than a link back to /app, which the final stage lacks.
RUN UV_PROJECT_ENVIRONMENT=/venv uv sync --frozen --no-dev --no-editable

# Copy libxgboost.so (prebuilt by the xgb crate) next to the compiled mwmbl_rank
# extension module and patch its RPATH so it finds the library at runtime. mwmbl_rank
# has no __init__.py, so maturin installs it as a flat module file directly under
# site-packages rather than inside a mwmbl_rank/ package directory.
RUN SODIR=/venv/lib/python3.11/site-packages && \
    cp /app/mwmbl_rank/target/release/deps/libxgboost.so "$SODIR/" && \
    patchelf --set-rpath '$ORIGIN' "$SODIR/mwmbl_rank.cpython-311-x86_64-linux-gnu.so"

# The index server is an executable of its own, which mwmbl.main starts beside gunicorn.
RUN cargo build --release --locked --manifest-path /app/rust/index_server/Cargo.toml && \
    cp /app/rust/index_server/target/release/mwmbl-index-server /venv/bin/

FROM base as final

RUN apt-get update && apt-get install -y postgresql-client && rm -rf /var/lib/apt/lists/*

# Copy only the required /venv directory from the builder image that contains mwmbl and its dependencies
COPY --from=builder /venv /venv

# Copy the front end build
COPY --from=front-end /front-end/dist /front-end-build

ADD nginx.conf.sigil /app
COPY manage.py /app
# The development index, which beta serves - see settings_beta.
COPY devdata/index-v2.tinysearch /app/devdata/
# Dokku reads app.json (cron, healthchecks, predeploy) from the image when it deploys one
# with git:from-image, as production and beta both do. Beta reads app.beta.json instead
# (`dokku app-json:set beta.mwmbl.org appjson-path app.beta.json`), which has no crons:
# beta must not upload Staan copies or dump its development index.
COPY app.json app.beta.json /app/

# Set up a volume where the data will live
VOLUME ["/data"]

EXPOSE 5000

CMD ["/venv/bin/mwmbl-tinysearchengine"]
