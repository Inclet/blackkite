#!/usr/bin/env bash
# Smoke test for the shared-proxy layout (deploy/compose.shared-proxy.yml).
# Creates throwaway Docker networks and containers, starts the blackkite proxy
# with an echo upstream that reflects the X-Forwarded-For and X-Forwarded-Proto
# it receives, and checks:
#   (a) trusted-peer XFF passthrough (upstream sees the forwarded client IP)
#   (b) untrusted-peer forged XFF stripped (upstream sees untrusted peer's real IP)
#   (c) HSTS only for forwarded HTTPS from a trusted peer, not from untrusted
#   (d) token= values are redacted in proxy logs
#
# Run from the repo root:  deploy/smoke-shared-proxy.sh
# Requires: docker with compose plugin, curl.
#
# Optional env vars:
#   SMOKE_SUBNET      CIDR for the trusted network (e.g. 172.29.42.0/24).
#                     If unset Docker picks one automatically.
#   SMOKE_EDGE_SUBNET CIDR for the edge network. If unset Docker picks.
set -euo pipefail
cd "$(dirname "$0")/.."

# --- helpers ----------------------------------------------------------------

die() { echo "FAIL: $*" >&2; exit 1; }

# get_container_ip CONTAINER NETWORK — print the container's IPv4 on NETWORK.
get_container_ip() {
  docker inspect --type container -f "{{(index .NetworkSettings.Networks \"$2\").IPAddress}}" "$1"
}

# http_request LABEL CONTAINER URL [EXTRA_CURL_ARGS...]
# Runs curl inside CONTAINER (or --local to run on the host), captures status
# code, headers and body in $OUT/{label}.{status,headers,body}. Dies unless 200.
http_request() {
  local label="$1" where="$2" url="$3"; shift 3
  local status
  if [ "$where" = "--local" ]; then
    status=$(curl -sS -o "$OUT/${label}.body" -D "$OUT/${label}.headers" \
      -w '%{http_code}' "$@" "$url") \
      || die "$label: curl failed"
  else
    # Run curl from inside a container.  curlimages/curl has curl at /usr/bin/curl.
    status=$(docker exec "$where" \
      curl -sS -o "/tmp/${label}.body" -D "/tmp/${label}.headers" \
      -w '%{http_code}' "$@" "$url") \
      || die "$label: curl inside $where failed"
    docker cp "$where:/tmp/${label}.headers" "$OUT/${label}.headers" 2>/dev/null \
      || die "$label: could not copy response headers from $where"
    docker cp "$where:/tmp/${label}.body" "$OUT/${label}.body" 2>/dev/null || true
  fi
  if [ "$status" != "200" ]; then
    echo "--- $label: unexpected HTTP $status ---" >&2
    cat "$OUT/${label}.headers" >&2 2>/dev/null || true
    die "$label: expected HTTP 200, got $status"
  fi
}

# get_header FILE HEADER — print the value of a response header (case-insensitive),
# trimmed of trailing CR and leading/trailing whitespace. Empty if absent.
get_header() {
  grep -i "^${2}:" "$1" 2>/dev/null | head -1 | sed 's/^[^:]*: *//; s/\r$//; s/ *$//' || true
}

# --- names and temp dir -----------------------------------------------------

PROJECT="bk-smoke-shared-$$"
NET="${PROJECT}-trusted"
EDGE_NET="${PROJECT}-edge"
PROXY_NAME="${PROJECT}-proxy"
ECHO_NAME="${PROJECT}-echo"
TRUSTED_NAME="${PROJECT}-trusted-peer"
UNTRUSTED_CID=""
UNTRUSTED_HSTS_CID=""
pass=0
fail=0
OUT=$(mktemp -d)

# --- cleanup on exit --------------------------------------------------------

cleanup() {
  local c net
  for c in "$PROXY_NAME" "$ECHO_NAME" "$TRUSTED_NAME" \
           "$UNTRUSTED_CID" "$UNTRUSTED_HSTS_CID"; do
    [ -n "$c" ] && docker rm -f "$c" >/dev/null 2>&1 || true
  done
  for net in "$NET" "$EDGE_NET"; do
    if ! docker network rm "$net" >/dev/null 2>&1; then
      echo "warning: could not remove network $net" >&2
    fi
  done
  rm -rf "$OUT"
  echo "cleaned up containers, networks and temp files"
}
trap cleanup EXIT

result() {
  if [ "$1" = PASS ]; then pass=$((pass + 1)); else fail=$((fail + 1)); fi
  echo "$1 $2: $3"
}

# --- create networks --------------------------------------------------------

echo "== setup: trusted network $NET"
if [ -n "${SMOKE_SUBNET:-}" ]; then
  docker network create --subnet="$SMOKE_SUBNET" "$NET" >"$OUT/net.log" 2>&1 \
    || die "could not create network $NET with --subnet=$SMOKE_SUBNET (see $OUT/net.log)"
else
  docker network create "$NET" >"$OUT/net.log" 2>&1 \
    || die "could not create network $NET (see $OUT/net.log)"
fi
TRUSTED_SUBNET=$(docker network inspect -f '{{(index .IPAM.Config 0).Subnet}}' "$NET") \
  || die "could not inspect subnet of $NET"
[ -n "$TRUSTED_SUBNET" ] || die "trusted network $NET has no subnet"
echo "   trusted subnet: $TRUSTED_SUBNET"

echo "== setup: edge network $EDGE_NET"
if [ -n "${SMOKE_EDGE_SUBNET:-}" ]; then
  docker network create --subnet="$SMOKE_EDGE_SUBNET" "$EDGE_NET" >"$OUT/edge.log" 2>&1 \
    || die "could not create edge network $EDGE_NET with --subnet=$SMOKE_EDGE_SUBNET"
else
  docker network create "$EDGE_NET" >"$OUT/edge.log" 2>&1 \
    || die "could not create edge network $EDGE_NET"
fi

# --- echo upstream: returns the X-Forwarded-For and X-Forwarded-Proto ------

echo "== start echo upstream"
cat > "$OUT/echo-caddyfile" <<'EOF'
{
	admin off
}
:8000 {
	header X-Echo-Xff "{header.X-Forwarded-For}"
	header X-Echo-Xfp "{header.X-Forwarded-Proto}"
	respond "ok" 200
}
EOF

docker run -d --name "$ECHO_NAME" --network "$EDGE_NET" --network-alias api \
  -v "$OUT/echo-caddyfile:/etc/caddy/Caddyfile:ro" \
  caddy:2.11.6-alpine >"$OUT/echo.log" 2>&1 \
  || die "could not start echo container"

ECHO_IP=$(get_container_ip "$ECHO_NAME" "$EDGE_NET")
[ -n "$ECHO_IP" ] || die "echo container has no IP on $EDGE_NET"
echo "   echo IP: $ECHO_IP"

# --- build and start the blackkite proxy -----------------------------------

echo "== build proxy image"
docker compose -f docker-compose.yml build proxy >"$OUT/build.log" 2>&1 \
  || die "proxy build failed (see $OUT/build.log)"

echo "== start proxy"
docker run -d --name "$PROXY_NAME" \
  --network "$EDGE_NET" \
  -e BK_SITE_ADDRESS=":80" \
  -e "BK_TRUSTED_PROXIES=${BK_TRUSTED_PROXIES-$TRUSTED_SUBNET}" \
  --read-only --tmpfs /tmp:size=16m \
  --cap-drop ALL \
  --cap-add NET_BIND_SERVICE \
  --health-cmd 'wget -q -O /dev/null http://127.0.0.1:8099/healthz' \
  --health-interval 2s \
  --health-timeout 5s \
  --health-retries 10 \
  blackkite-proxy:${BK_IMAGE_TAG:-local} >"$OUT/proxy.log" 2>&1 \
  || die "could not start proxy container"

docker network connect --alias blackkite-proxy "$NET" "$PROXY_NAME" \
  || die "could not connect proxy to trusted network $NET"

PROXY_EDGE_IP=$(get_container_ip "$PROXY_NAME" "$EDGE_NET")
[ -n "$PROXY_EDGE_IP" ] || die "proxy has no IP on $EDGE_NET"
echo "   proxy edge IP: $PROXY_EDGE_IP"

# Wait for the proxy to be healthy.
echo "== waiting for proxy health"
for _ in $(seq 1 30); do
  h=$(docker inspect --type container -f '{{.State.Health.Status}}' "$PROXY_NAME" 2>/dev/null) || true
  [ "$h" = "healthy" ] && break
  sleep 1
done
h=$(docker inspect --type container -f '{{.State.Health.Status}}' "$PROXY_NAME" 2>/dev/null) || true
if [ "$h" = "healthy" ]; then
  result PASS "proxy healthy" "$h"
else
  docker logs "$PROXY_NAME" 2>&1 | tail -20 || true
  die "proxy did not become healthy (status: ${h:-unknown})"
fi

# --- trusted container on the shared network (simulates the shared Caddy) ---

echo "== start trusted proxy container"
docker run -d --name "$TRUSTED_NAME" --network "$NET" \
  curlimages/curl:8.11.1 sleep 300 >"$OUT/trusted.log" 2>&1 \
  || die "could not start trusted container"

TRUSTED_IP=$(get_container_ip "$TRUSTED_NAME" "$NET")
[ -n "$TRUSTED_IP" ] || die "trusted container has no IP on $NET"
echo "   trusted IP: $TRUSTED_IP"

echo "== tests"

# (a) Trusted XFF is honoured: the shared Caddy sends X-Forwarded-For and
#     X-Forwarded-Proto.  The echo upstream reflects what it received as
#     X-Echo-Xff and X-Echo-Xfp response headers.
echo "-- (a) trusted XFF honoured"
http_request "a_trusted" "$TRUSTED_NAME" "http://blackkite-proxy:80/api/healthz" \
  -H "X-Forwarded-For: 203.0.113.7" -H "X-Forwarded-Proto: https"
trusted_xff=$(get_header "$OUT/a_trusted.headers" "x-echo-xff")
if grep -q '203.0.113.7' <<<"$trusted_xff"; then
  result PASS "(a) trusted XFF: upstream sees 203.0.113.7" "$trusted_xff"
else
  result FAIL "(a) trusted XFF: upstream does not see 203.0.113.7" "got: $trusted_xff"
fi

# (b) Untrusted XFF is replaced: a container NOT on the trusted subnet sends a
#     forged header.  The echo upstream must NOT see the forged address; it must
#     see the untrusted peer's real IP instead.
echo "-- (b) untrusted XFF replaced"
# Start a short-lived untrusted container on the edge network.
UNTRUSTED_CID=$(docker run -d --rm --network "$EDGE_NET" \
  curlimages/curl:8.11.1 sleep 60) \
  || die "could not start untrusted container"
UNTRUSTED_IP=$(get_container_ip "$UNTRUSTED_CID" "$EDGE_NET")
[ -n "$UNTRUSTED_IP" ] || die "untrusted container has no IP on $EDGE_NET"
echo "   untrusted IP: $UNTRUSTED_IP"

http_request "b_untrusted" "$UNTRUSTED_CID" "http://${PROXY_EDGE_IP}:80/api/healthz" \
  -H "X-Forwarded-For: 198.51.100.9"
untrusted_xff=$(get_header "$OUT/b_untrusted.headers" "x-echo-xff")

b_pass=true
# The forged address must NOT be present.
if grep -q '198.51.100.9' <<<"$untrusted_xff"; then
  result FAIL "(b) untrusted XFF: forged 198.51.100.9 passed through" "$untrusted_xff"
  b_pass=false
else
  result PASS "(b) untrusted XFF: forged 198.51.100.9 not in upstream header" "$untrusted_xff"
fi

# The untrusted peer's real IP must BE present.
if grep -qF "$UNTRUSTED_IP" <<<"$untrusted_xff"; then
  result PASS "(b) untrusted XFF: upstream sees real peer IP $UNTRUSTED_IP" "$untrusted_xff"
else
  result FAIL "(b) untrusted XFF: upstream does not see real peer IP $UNTRUSTED_IP" "got: $untrusted_xff"
  b_pass=false
fi

docker stop "$UNTRUSTED_CID" 2>/dev/null || true

# (c) HSTS from trusted X-Forwarded-Proto: https.
echo "-- (c) HSTS from trusted forwarded HTTPS"
# Trusted response was already fetched in (a).
hsts_trusted=$(get_header "$OUT/a_trusted.headers" "strict-transport-security")
if [ -n "$hsts_trusted" ]; then
  result PASS "(c) HSTS sent for trusted X-Forwarded-Proto: https" "$hsts_trusted"
else
  result FAIL "(c) HSTS missing for trusted forwarded HTTPS" "no Strict-Transport-Security header"
fi

# HSTS must NOT appear for the same header from an untrusted peer.
echo "-- (c) no HSTS from untrusted forwarded HTTPS"
UNTRUSTED_HSTS_CID=$(docker run -d --rm --network "$EDGE_NET" \
  curlimages/curl:8.11.1 sleep 60) \
  || die "could not start untrusted HSTS container"
http_request "c_untrusted_hsts" "$UNTRUSTED_HSTS_CID" "http://${PROXY_EDGE_IP}:80/api/healthz" \
  -H "X-Forwarded-Proto: https"
hsts_untrusted=$(get_header "$OUT/c_untrusted_hsts.headers" "strict-transport-security")
docker stop "$UNTRUSTED_HSTS_CID" 2>/dev/null || true
if [ -z "$hsts_untrusted" ]; then
  result PASS "(c) HSTS NOT sent for untrusted X-Forwarded-Proto: https" "correct"
else
  result FAIL "(c) HSTS sent for untrusted peer" "$hsts_untrusted"
fi

# (d) Token redaction in proxy logs.
echo "-- (d) token redaction"
http_request "d_token" "$TRUSTED_NAME" "http://blackkite-proxy:80/api/calendar.ics?token=secret123smoke" \
  -H "X-Forwarded-For: 203.0.113.7" -H "X-Forwarded-Proto: https"

# The access log may be written asynchronously — poll briefly.
redacted_found=false
for _ in $(seq 1 10); do
  proxylog=$(docker logs "$PROXY_NAME" 2>&1) || die "could not read proxy logs"
  if grep -qF 'token=[redacted]' <<<"$proxylog"; then
    redacted_found=true
    break
  fi
  sleep 0.5
done

[ -n "$proxylog" ] || die "proxy log is empty"

if grep -q 'secret123smoke' <<<"$proxylog"; then
  result FAIL "(d) token value 'secret123smoke' found in proxy logs" "not redacted"
  echo "--- proxy log tail ---" >&2
  echo "$proxylog" | tail -10 >&2
else
  result PASS "(d) raw token absent from proxy logs" "secret123smoke not found"
fi

if [ "$redacted_found" = true ]; then
  result PASS "(d) token=[redacted] present in proxy logs" "redaction confirmed"
else
  result FAIL "(d) token=[redacted] NOT found in proxy logs" "redaction not working"
  echo "--- proxy log tail ---" >&2
  echo "$proxylog" | tail -10 >&2
fi

# --- summary ----------------------------------------------------------------

echo
echo "== $pass passed, $fail failed"
[ "$fail" -eq 0 ]
