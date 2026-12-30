# Run from the repository root with docker build -f rust-api/Dockerfile .
FROM rust:1.100-bookworm AS build
WORKDIR /build/rust-api
COPY sql/schema.sql /build/sql/schema.sql
COPY rust-api/Cargo.toml rust-api/Cargo.lock ./
COPY rust-api/src ./src
RUN cargo build --locked --release

FROM debian:bookworm-slim
RUN mkdir /data && chown 65532:65532 /data
COPY --from=build /build/rust-api/target/release/finallyrics-server /usr/local/bin/
USER 65532:65532
WORKDIR /data
EXPOSE 3300
ENTRYPOINT ["finallyrics-server"]
CMD ["serve", "--db", "/data/lyrics.db", "--bind", "0.0.0.0:3300"]
