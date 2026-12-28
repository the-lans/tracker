FROM golang:1.26.4-alpine AS build
WORKDIR /src
COPY go.mod *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o /executor .

FROM scratch
COPY --from=build /executor /executor
ENTRYPOINT ["/executor"]
HEALTHCHECK --interval=10s --timeout=5s --retries=3 CMD ["/executor", "healthcheck"]
