# Tern (stencil-hq/tern) agent image: a thin layer over robomp's `:dev` image
# (C toolchain, clang/libclang, cmake, libssl-dev) adding only the system
# libraries Tern's headless Linux `just test` / `just tern-shots` need: Mesa's
# software Vulkan (lavapipe) / EGL / GL drivers for wgpu, the Wayland and
# xkbcommon client libraries, a baseline font, and the mold linker CI uses.
#
# Rust (rustup + the pinned nightly), Bun, just, uv, Go and cargo-nextest are
# NOT baked here: `robomp provision` installs them at boot from the profile's
# [toolchains] in ./robomp.toml, into the shared /data caches.
FROM ghcr.io/stencil-hq/roboomp:dev

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        mesa-vulkan-drivers libvulkan1 libegl1 libegl-mesa0 libgl1-mesa-dri \
        libwayland-client0 libwayland-cursor0 libxkbcommon0 xkb-data \
        fonts-dejavu-core jq mold \
    && rm -rf /var/lib/apt/lists/*

# cc invokes `ld` from COMPILER_PATH first: link with mold, as in Tern's CI.
ENV COMPILER_PATH=/usr/libexec/mold
