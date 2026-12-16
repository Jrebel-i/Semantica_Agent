# Use the exact API image and a checksum-verified static client in the build context.
ARG API_IMAGE
FROM ${API_IMAGE}
COPY --chmod=0555 kubectl /usr/local/bin/kubectl
