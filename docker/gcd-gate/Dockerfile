FROM ubuntu:24.04

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates python3 perl binutils jq fontconfig libfontconfig1 \
    libxcb1 libx11-6 libxext6 libxrender1 libgl1 libglib2.0-0 libexpat1 \
    libgomp1 libstdc++6 libgcc-s1 zlib1g libbz2-1.0 liblzma5 libcrypt1 \
    bash coreutils gzip tar findutils \
    && rm -rf /var/lib/apt/lists/* && chmod 1777 /tmp

RUN --mount=type=bind,target=/build set -eu; cd /build; \
    sha256sum -c ecosup-linux-x86_64.sha256; \
    readelf -l ecosup-linux-x86_64 > /tmp/headers; \
    if grep -q INTERP /tmp/headers; then exit 1; fi; \
    rm /tmp/headers; \
    install -m 0755 ecosup-linux-x86_64 /usr/bin/ecosup; \
    /usr/bin/ecosup --version; \
    jq -e '(.keys | type == "object" and length > 0) and \
        all(.keys[]; .public_key | test("^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$"))' trust-root.json; \
    install -Dm 0644 trust-root.json /etc/ecos/trust-root.json; \
    install -m 0755 run-gate.py /usr/bin/ecos-gcd-gate; \
    /usr/bin/python3 -m py_compile /usr/bin/ecos-gcd-gate

ENTRYPOINT ["/usr/bin/python3", "/usr/bin/ecos-gcd-gate"]
