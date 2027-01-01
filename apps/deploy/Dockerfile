FROM alpine:3.23

RUN apk add --no-cache git git-crypt python3 py3-yaml tzdata yq-go

COPY data/deploy.py /

ARG BUILD_VERSION=dev
ENV DEPLOY_VERSION=$BUILD_VERSION

CMD ["python3", "/deploy.py"]
