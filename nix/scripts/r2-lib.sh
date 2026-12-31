#!/usr/bin/env bash
# Shared Cloudflare R2 S3 API helpers. Not executed directly: nix/modules/*.nix
# inlines this file into the publish-* shell apps via builtins.readFile.
# Requires R2_ACCESS_KEY_ID / R2_ACCESS_KEY_SECRET / R2_BUCKET /
# R2_ENDPOINT in the environment; each caller guards them with : "${VAR:?}".
# R2_ENDPOINT is the full account endpoint, for example
# https://<account-id>.r2.cloudflarestorage.com. Requests use path-style
# addressing (/<bucket>/<key>) and AWS Signature Version 4 with region "auto".

_R2_EMPTY_SHA256=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

_r2_sign() {
  python3 - "$1" "$2" "$3" <<'PY'
import datetime
import hashlib
import hmac
import os
import sys
from urllib.parse import quote, urlsplit

method, key, payload_hash = sys.argv[1:]
endpoint = os.environ["R2_ENDPOINT"].strip()
if "://" not in endpoint:
    endpoint = "https://" + endpoint
parsed = urlsplit(endpoint.rstrip("/"))
scheme = parsed.scheme
if (scheme not in ("http", "https") or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in ("", "/") or "?" in endpoint or "#" in endpoint
        or not endpoint.isascii() or not endpoint.isprintable() or " " in endpoint):
    sys.exit("Invalid R2 endpoint")
host = parsed.hostname.lower()
if ":" in host:
    host = f"[{host}]"
if parsed.port is not None and parsed.port != (443 if scheme == "https" else 80):
    host += f":{parsed.port}"

bucket = os.environ["R2_BUCKET"].strip("/")
key = key.lstrip("/")
if not bucket or "/" in bucket or not key:
    sys.exit("Invalid R2 bucket or key")
uri = "/" + quote(bucket, safe="-_.~") + "/" + quote(key, safe="/-_.~")
url = f"{scheme}://{host}{uri}"
access_id = os.environ["R2_ACCESS_KEY_ID"]
secret = os.environ["R2_ACCESS_KEY_SECRET"]
if not access_id or not secret or not access_id.isascii() or not access_id.isprintable():
    sys.exit("Invalid R2 credentials")

amzdate = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
scope = f"{amzdate[:8]}/auto/s3/aws4_request"
headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amzdate}\n"
signed_headers = "host;x-amz-content-sha256;x-amz-date"
request = f"{method}\n{uri}\n\n{headers}\n{signed_headers}\n{payload_hash}"
request_hash = hashlib.sha256(request.encode()).hexdigest()
to_sign = f"AWS4-HMAC-SHA256\n{amzdate}\n{scope}\n{request_hash}"
signing_key = ("AWS4" + secret).encode()
for part in scope.split("/"):
    signing_key = hmac.digest(signing_key, part.encode(), "sha256")
signature = hmac.new(signing_key, to_sign.encode(), hashlib.sha256).hexdigest()
auth = (f"AWS4-HMAC-SHA256 Credential={access_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}")
print(url, amzdate, payload_hash, auth, sep="\n")
PY
}

# Sign each attempt afresh. Pass authorization on stdin to keep even the
# access key ID and the derived signature out of curl's command line.
_r2_request() {
  local method="$1" key="$2" payload_hash="$3" dest="$4" signed
  local -a lines
  shift 4
  signed="$(_r2_sign "$method" "$key" "$payload_hash")" || return 1
  mapfile -t lines <<<"$signed"
  curl -sS --path-as-is --globoff --output "$dest" --write-out '%{http_code}' \
    --connect-timeout "${R2_CONNECT_TIMEOUT:-30}" \
    --speed-time "${R2_SPEED_TIME:-60}" --speed-limit "${R2_SPEED_LIMIT:-1024}" \
    -A "ecos-installer/1.0" \
    -H "x-amz-date: ${lines[1]}" \
    -H "x-amz-content-sha256: ${lines[2]}" \
    -H @- "$@" "${lines[0]}" <<<"Authorization: ${lines[3]}"
}

_r2_transient_status() {
  case "$1" in
  429 | 500 | 502 | 503 | 504 | 520 | 521 | 522 | 523 | 524) return 0 ;;
  *) return 1 ;;
  esac
}

_r2_transient_curl() {
  case "$1" in
  6 | 7 | 18 | 28 | 35 | 52 | 55 | 56 | 92) return 0 ;;
  *) return 1 ;;
  esac
}

_r2_retry() {
  local method="$1" key="$2" status="$3" rc="$4" delay="$5"
  # An empty delay marks the final attempt. Never replay a rejected write.
  [[ -n $delay ]] || return 1
  [[ $status == 4?? && $status != 429 ]] && return 1
  if ((rc != 0)); then
    _r2_transient_curl "$rc" || return 1
  else
    _r2_transient_status "$status" || return 1
  fi
  echo "R2 $method $key (HTTP $status, curl $rc), retrying in ${delay}s" >&2
  [[ $delay == 0 ]] || sleep "$delay"
}

object_exists() {
  local key="$1" status rc delays delay
  read -r -a delays <<<"${R2_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    rc=0
    status="$(_r2_request HEAD "$key" "$_R2_EMPTY_SHA256" /dev/null --head)" || rc=$?
    if ((rc == 0)); then
      case "$status" in
      200) return 0 ;;
      404) return 1 ;;
      esac
    fi
    _r2_retry HEAD "$key" "$status" "$rc" "$delay" || break
  done
  echo "R2 HEAD $key failed (HTTP $status, curl $rc)" >&2
  return 2
}

put_object() (
  local key="$1" file="$2" content_type="$3" cache="$4" forbid="$5"
  local payload_hash header_args=() body_file status rc delays delay result=1
  payload_hash="$(sha256sum <"$file" | cut -d' ' -f1)" || exit 1
  if [[ $forbid == "1" ]]; then
    header_args+=(-H "If-None-Match: *")
  fi
  body_file="$(mktemp)" || exit 1
  trap 'rm -f "$body_file"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  read -r -a delays <<<"${R2_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    rc=0
    : >"$body_file"
    status="$(_r2_request PUT "$key" "$payload_hash" "$body_file" -X PUT \
      -H "Expect:" \
      -H "Content-Type: $content_type" \
      -H "Content-Disposition: inline" \
      -H "Cache-Control: $cache" \
      "${header_args[@]}" --upload-file "$file")" || rc=$?
    if ((rc == 0)); then
      case "$status" in
      200 | 201 | 204) exit 0 ;;
      409 | 412)
        if [[ $forbid == "1" ]]; then
          result=3
          break
        fi
        ;;
      esac
    fi
    _r2_retry PUT "$key" "$status" "$rc" "$delay" || break
  done
  if ((result == 3)); then
    echo "R2 PUT $key precondition conflict (HTTP $status)" >&2
  else
    echo "R2 PUT $key failed (HTTP $status, curl $rc)" >&2
  fi
  if [[ -s $body_file ]]; then cat "$body_file" >&2; fi
  exit "$result"
)

get_signed() {
  local key="$1" dest="${2:-}" status rc delays delay
  if (($# == 1)); then
    (
      local tmp
      tmp="$(mktemp)" || exit 1
      trap 'rm -f "$tmp"' EXIT
      trap 'exit 130' INT
      trap 'exit 143' TERM
      get_signed "$key" "$tmp" && cat "$tmp"
    )
    return $?
  fi
  read -r -a delays <<<"${R2_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    rc=0
    status="$(_r2_request GET "$key" "$_R2_EMPTY_SHA256" "$dest")" || rc=$?
    if ((rc == 0)) && [[ $status == 200 ]]; then return 0; fi
    _r2_retry GET "$key" "$status" "$rc" "$delay" || break
  done
  echo "R2 GET $key failed (HTTP $status, curl $rc)" >&2
  rm -f "$dest"
  return 1
}

_r2_fetch_public() {
  local url="$1" dest="$2" status rc delays delay
  read -r -a delays <<<"${R2_READBACK_DELAYS-1 2 4 8 15 30 30 30 30 30 30}"
  for delay in "${delays[@]}" ""; do
    rc=0
    status="$(curl -sSL --output "$dest" --write-out '%{http_code}' \
      --connect-timeout "${R2_CONNECT_TIMEOUT:-30}" \
      --speed-time "${R2_SPEED_TIME:-60}" --speed-limit "${R2_SPEED_LIMIT:-1024}" \
      -A "ecos-installer/1.0" "$url")" || rc=$?
    if ((rc == 0)) && [[ $status == 200 ]]; then return 0; fi
    [[ -n $delay ]] || break
    if ((rc != 0)); then
      _r2_transient_curl "$rc" || break
    elif [[ $status != 404 ]]; then
      _r2_transient_status "$status" || break
    fi
    echo "R2 readback $url (HTTP $status, curl $rc), retrying in ${delay}s" >&2
    [[ $delay == 0 ]] || sleep "$delay"
  done
  echo "R2 readback $url failed (HTTP $status, curl $rc)" >&2
  rm -f "$dest"
  return 1
}
