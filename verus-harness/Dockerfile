FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      curl ca-certificates build-essential pkg-config libssl-dev git unzip \
    && rm -rf /var/lib/apt/lists/*
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --default-toolchain none --profile minimal
ENV PATH=/root/.cargo/bin:$PATH
RUN rustup toolchain install 1.76.0 --profile minimal -c rustc-dev,llvm-tools,rustfmt
# the Verus commit Verus-Bench is pinned to (13 Aug 2024)
RUN git init /verus && cd /verus \
    && git fetch --depth 1 https://github.com/verus-lang/verus.git 33269ac6a0ea33a08109eefe5016c1fdd0ce9fbd \
    && git checkout FETCH_HEAD
# Z3 4.12.5 has no published ARM Linux build: compile it from the release source
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
RUN curl -sSL -o /tmp/z3.tar.gz https://github.com/Z3Prover/z3/archive/refs/tags/z3-4.12.5.tar.gz \
    && mkdir /z3 && tar xzf /tmp/z3.tar.gz -C /z3 --strip-components=1 && rm /tmp/z3.tar.gz \
    && cd /z3 && python3 scripts/mk_make.py && cd build && make -j8 \
    && cp /z3/build/z3 /verus/source/z3 && /verus/source/z3 --version
WORKDIR /verus/source
RUN bash -c "source ../tools/activate && vargo build --release"
ENV PATH=/verus/source/target-verus/release:$PATH
