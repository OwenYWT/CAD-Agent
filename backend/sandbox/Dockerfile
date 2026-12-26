# Build from the repository root:
#   podman build -f backend/sandbox/Dockerfile -t cad-agent-sandbox:dev .
#
FROM docker.io/library/python@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db AS freecad_runtime
ARG TARGETARCH
COPY backend/sandbox/freecad_build_verify.py /tmp/freecad_build_verify.py
RUN --mount=type=cache,target=/var/cache/freecad \
    printf 'Acquire::Check-Date "false";\n' \
      > /etc/apt/apt.conf.d/99-cad-agent-build-clock && \
    apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl && \
    rm -rf /var/lib/apt/lists/* && \
    case "$TARGETARCH" in \
      amd64) asset="FreeCAD_26.3-Linux-x86_64.AppImage"; checksum="e2028091b1e4168ce75f62f49e9a6694932f7865911a712efed1368ee96c39b2" ;; \
      arm64) asset="FreeCAD_26.3-Linux-aarch64.AppImage"; checksum="6615a77b55c613bb5b9faeff87c37ef74cd6c67458b3c2af619fa1ebdfe8c181" ;; \
      *) echo "unsupported FreeCAD architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac && \
    download="/var/cache/freecad/$asset" && \
    touch "$download" && \
    if ! echo "$checksum  $download" | sha256sum --check --status; then \
      curl --http1.1 --fail --location --retry 30 --retry-all-errors \
        --retry-delay 2 --continue-at - --output "$download" \
        "https://github.com/FreeCAD/FreeCAD/releases/download/26.3/$asset"; \
    fi && \
    echo "$checksum  $download" | sha256sum --check --strict && \
    chmod +x "$download" && \
    cd /tmp && "$download" --appimage-extract >/dev/null && \
    mv /tmp/squashfs-root /opt/freecad && \
    chmod -R a+rX /opt/freecad && \
    mkdir -p /opt/freecad/bin && \
    freecad_cmd="$(find /opt/freecad -type f -iname 'freecadcmd' -print -quit)" && \
    test -n "$freecad_cmd" && \
    ln -s "$freecad_cmd" /opt/freecad/bin/FreeCADCmd && \
    /opt/freecad/bin/FreeCADCmd -c \
      "exec(compile(open('/tmp/freecad_build_verify.py', encoding='utf-8').read(), '/tmp/freecad_build_verify.py', 'exec'))"

FROM docker.io/library/python@sha256:fd95fa221297a88e1cf49c55ec1828edd7c5a428187e67b5d1805692d11588db

LABEL org.opencontainers.image.title="CAD Agent unified MCAD runtime" \
      org.opencontainers.image.description="Pinned FreeCAD, CadQuery, build123d, OCP, DXF and mechanical geometry validation" \
      io.wordswave.mcad.runtime.schema="mcad-runtime-lock.v1"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=300 \
    PIP_RETRIES=8

COPY backend/sandbox/runtime-requirements.txt /opt/cad-agent/runtime-requirements.txt

# FreeCAD's GUI and saved annotations share Xvfb and these system font families.
# OCP/OpenCascade runtime libraries plus the complete, exact Python dependency
# closure. The cache mount is not committed to the image; it only lets a
# transient download failure resume without weakening pip's index hash checks.
RUN printf 'Acquire::Check-Date "false";\n' \
      > /etc/apt/apt.conf.d/99-cad-agent-build-clock && \
    apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates libgl1 libglib2.0-0 libxrender1 xvfb librsvg2-bin prusa-slicer \
      fonts-freefont-ttf fonts-ipafont-gothic fonts-liberation fonts-noto-color-emoji \
      fonts-tlwg-loma-otf fonts-unifont fonts-wqy-zenhei xfonts-scalable && \
    rm -rf /var/lib/apt/lists/*

COPY --from=freecad_runtime /opt/freecad /opt/freecad

RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --only-binary=:all: \
      --requirement /opt/cad-agent/runtime-requirements.txt && \
    python -m pip install --only-binary=:all: --no-deps \
      build123d==0.11.1 cadquery==2.8.0

COPY backend/sandbox/runtime-lock.json /opt/cad-agent/runtime-lock.json

# build123d imports its optional lib3mf adapter eagerly, but lib3mf has no Linux
# ARM64 distribution. Patch only that import boundary; Mesher remains present
# and fails explicitly while all verified STEP/STL modeling APIs remain real.
COPY backend/sandbox/patch_build123d.py /opt/cad-agent/patch_build123d.py
RUN python /opt/cad-agent/patch_build123d.py

COPY backend/sandbox/drawing_svg.py /opt/cad-agent/drawing_svg.py
COPY backend/sandbox/executor_entry.py /opt/cad-agent/executor_entry.py
COPY backend/sandbox/capability_entry.py /opt/cad-agent/capability_entry.py
COPY backend/sandbox/freecad_entry.py /opt/cad-agent/freecad_entry.py
COPY backend/sandbox/freecad_parameter_probe.py /opt/cad-agent/freecad_parameter_probe.py
COPY backend/sandbox/step_import_normalization.py /opt/cad-agent/step_import_normalization.py
COPY backend/sandbox/freecad_cut_diagnostics.py /opt/cad-agent/freecad_cut_diagnostics.py
COPY backend/sandbox/freecad_api.py /opt/cad-agent/freecad_api.py
COPY backend/sandbox/freecad_catalog.py /opt/cad-agent/freecad_catalog.py
COPY backend/sandbox/freecad_edge_scope.py /opt/cad-agent/freecad_edge_scope.py
COPY backend/sandbox/freecad_result_channel.py /opt/cad-agent/freecad_result_channel.py
COPY backend/sandbox/freecad_bom.py /opt/cad-agent/freecad_bom.py
COPY backend/sandbox/freecad_scene.py /opt/cad-agent/freecad_scene.py
COPY backend/sandbox/freecad_engineering.py /opt/cad-agent/freecad_engineering.py
COPY backend/sandbox/freecad_cam.py /opt/cad-agent/freecad_cam.py
COPY backend/app/dfm/default_knowledge.json /opt/cad-agent/default_knowledge.json
COPY backend/sandbox/freecad_manufacturing.py /opt/cad-agent/freecad_manufacturing.py
COPY backend/sandbox/freecad_release.py /opt/cad-agent/freecad_release.py
COPY backend/app/freecad/capabilities.json /opt/cad-agent/freecad-capabilities.json
COPY backend/app/freecad/state_projector.py /opt/cad-agent/freecad_state_projector.py
COPY backend/app/contracts/body_scope.py /opt/cad-agent/freecad_body_scope.py
COPY backend/app/freecad/sketch_diagnostics.py /opt/cad-agent/freecad_sketch_diagnostics.py
COPY backend/app/freecad/failure_snapshot.py /opt/cad-agent/freecad_failure_snapshot.py
COPY backend/app/freecad/constraint_relationships.py /opt/cad-agent/freecad_constraint_relationships.py
COPY backend/app/freecad/sketch_relations.py /opt/cad-agent/freecad_sketch_relations.py
COPY backend/sandbox/freecad_constraint_validation.py /opt/cad-agent/freecad_constraint_validation.py
COPY backend/app/freecad/reference_geometry.py /opt/cad-agent/freecad_reference_geometry.py
COPY backend/app/freecad/topology.py /opt/cad-agent/freecad_topology.py
COPY backend/app/freecad/native_references.py /opt/cad-agent/freecad_native_references.py
COPY backend/app/contracts/native_references.py /opt/cad-agent/freecad_native_reference_contracts.py
COPY backend/sandbox/geometry_validation.py /opt/cad-agent/geometry_validation.py
COPY backend/sandbox/feature_verification.py /opt/cad-agent/feature_verification.py
COPY backend/sandbox/surface_inventory.py /opt/cad-agent/surface_inventory.py
COPY backend/app/contracts/feature_patterns.py /opt/cad-agent/feature_patterns.py
COPY backend/sandbox/machined_features.py /opt/cad-agent/machined_features.py
COPY backend/app/contracts/machined_feature_values.py /opt/cad-agent/machined_feature_values.py
COPY backend/sandbox/material_measurements.py /opt/cad-agent/material_measurements.py
COPY backend/sandbox/rectangular_assembly.py /opt/cad-agent/rectangular_assembly.py
COPY backend/app/contracts/assembly_measurements.py /opt/cad-agent/assembly_measurements.py
COPY backend/sandbox/measurement_source.py /opt/cad-agent/measurement_source.py
COPY backend/app/contracts/geometry_request.py /opt/cad-agent/geometry_request.py
COPY backend/app/contracts/acceptance_comparison.py /opt/cad-agent/acceptance_comparison.py
COPY backend/app/contracts/hole_populations.py /opt/cad-agent/hole_populations.py
COPY backend/app/contracts/measurement_binding.py /opt/cad-agent/measurement_binding.py
COPY backend/sandbox/mesh_normalization.py /opt/cad-agent/mesh_normalization.py
COPY backend/sandbox/visual_render.py /opt/cad-agent/visual_render.py
COPY backend/sandbox/dfm_brep.py /opt/cad-agent/dfm_brep.py
COPY backend/sandbox/dfm_validation.py /opt/cad-agent/dfm_validation.py
COPY backend/sandbox/runtime_probe.py /opt/cad-agent/runtime_probe.py
COPY backend/sandbox/freecad_runtime_probe.py /opt/cad-agent/freecad_runtime_probe.py

RUN groupadd --gid 1000 sandbox && \
    useradd --uid 1000 --gid 1000 --no-create-home \
      --home-dir /tmp --shell /usr/sbin/nologin sandbox && \
    chown 1000:1000 /opt/cad-agent/executor_entry.py \
      /opt/cad-agent/capability_entry.py /opt/cad-agent/geometry_validation.py \
      /opt/cad-agent/freecad_entry.py /opt/cad-agent/freecad_state_projector.py \
      /opt/cad-agent/freecad_topology.py /opt/cad-agent/freecad_bom.py \
      /opt/cad-agent/visual_render.py /opt/cad-agent/dfm_validation.py \
      /opt/cad-agent/runtime_probe.py /opt/cad-agent/freecad_runtime_probe.py

USER 1000:1000

# Workers run with a read-only rootfs and only /tmp plus declared artifact mounts
# writable. Redirect every library cache into ephemeral storage.
ENV HOME=/tmp \
    MPLCONFIGDIR=/tmp/mpl \
    XDG_CACHE_HOME=/tmp/.cache \
    NUMBA_CACHE_DIR=/tmp/numba \
    TMPDIR=/tmp
WORKDIR /tmp
ENTRYPOINT ["python", "/opt/cad-agent/executor_entry.py"]
