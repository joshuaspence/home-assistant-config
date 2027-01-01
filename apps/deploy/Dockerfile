FROM alpine:3.23

RUN apk add --no-cache git git-crypt python3 yq-go

COPY data/deploy.py /

CMD ["python3", "/deploy.py"]
