ARG BASE_IMAGE
FROM ${BASE_IMAGE}
SHELL ["/bin/bash", "-Eeuo", "pipefail", "-c"]
COPY sources/ /etc/apt/soozip/
COPY --chmod=0644 ca-certificates.crt /etc/apt/soozip-ca.crt
RUN rm -f /etc/apt/sources.list /etc/apt/sources.list.d/* \
    && chmod -R a+rX /etc/apt/soozip \
    && cp /etc/apt/soozip/ubuntu.sources /etc/apt/sources.list.d/ubuntu.sources \
    && printf '%s\n' 'Acquire::Retries "3";' 'Acquire::https::CaInfo "/etc/apt/soozip-ca.crt";' > /etc/apt/apt.conf.d/80soozip \
    && apt-get -o APT::Update::Error-Mode=any update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       python3 python3-apt dpkg-dev ca-certificates xz-utils \
    && rm -rf /var/lib/apt/lists/*
COPY resolve.py apt_compatibility.py validation_plan.py /opt/offline-apt/
ENTRYPOINT ["python3", "/opt/offline-apt/resolve.py"]
