#!/usr/bin/env bash
# Shared Cloudflare R2 S3 API helpers. Not executed directly: nix/modules/*.nix
# inlines this file into the publish-* shell apps via builtins.readFile.
# Requires R2_ACCESS_KEY_ID / R2_ACCESS_KEY_SECRET / R2_BUCKET /
# R2_ENDPOINT in the environment; each caller guards them with : "${VAR:?}".
# R2_ENDPOINT is the full account endpoint, for example
# https://<account-id>.r2.cloudflarestorage.com. Requests use path-style
# addressing (/<bucket>/<key>) and AWS Signature Version 4 with region "auto".

_R2_EMPTY_SHA256=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

_r2_hex() {
  printf '%s' "$1" | od -An -tx1 | tr -d ' \n'
}

_r2_sha256_hex() {
  printf '%s' "$1" | openssl dgst -sha256 -binary | od -An -tx1 | tr -d ' \n'
}

_r2_sha256_file() {
  openssl dgst -sha256 -binary "$1" | od -An -tx1 | tr -d ' \n'
}

_r2_hmac_hex() {
  printf '%s' "$2" | openssl dgst -sha256 -mac HMAC -macopt "hexkey:$1" -binary | od -An -tx1 | tr -d ' \n'
}

_r2_endpoint() {
  local endpoint="${R2_ENDPOINT:?}"
  endpoint="${endpoint%/}"
  case "$endpoint" in
  http://* | https://*) printf '%s' "$endpoint" ;;
  *) printf 'https://%s' "$endpoint" ;;
  esac
}

_r2_uri_encode() {
  local value="$1" output="" char hex i
  local LC_ALL=C
  for ((i = 0; i < ${#value}; i++)); do
    char="${value:i:1}"
    case "$char" in
    [A-Za-z0-9._~/-]) output+="$char" ;;
    *)
      printf -v hex '%%%02X' "'$char"
      output+="$hex"
      ;;
    esac
  done
  printf '%s' "$output"
}

_r2_url() {
  local key="$1"
  printf '%s/%s' "$(_r2_endpoint)" "$(_r2_uri_encode "${R2_BUCKET:?}/${key}")"
}

sign() {
  local method="$1" key="$2" payload_hash="$3"
  local endpoint host canonical_uri amzdate datestamp region service scope
  local canonical_headers signed_headers canonical_request request_hash
  local string_to_sign secret_hex k_date k_region k_service k_signing signature auth
  endpoint="$(_r2_endpoint)" || return 1
  host="${endpoint#*://}"
  host="${host%%/*}"
  canonical_uri="/$(_r2_uri_encode "${R2_BUCKET:?}/${key}")"
  amzdate="$(LC_ALL=C date -u '+%Y%m%dT%H%M%SZ')" || return 1
  datestamp="${amzdate%%T*}"
  region=auto
  service=s3
  scope="${datestamp}/${region}/${service}/aws4_request"
  canonical_headers="host:${host}"$'\n'
  canonical_headers+="x-amz-content-sha256:${payload_hash}"$'\n'
  canonical_headers+="x-amz-date:${amzdate}"$'\n'
  signed_headers="host;x-amz-content-sha256;x-amz-date"
  printf -v canonical_request '%s\n%s\n\n%s\n%s\n%s' \
    "$method" "$canonical_uri" "$canonical_headers" "$signed_headers" "$payload_hash"
  request_hash="$(_r2_sha256_hex "$canonical_request")" || return 1
  printf -v string_to_sign '%s\n%s\n%s\n%s' \
    "AWS4-HMAC-SHA256" "$amzdate" "$scope" "$request_hash"
  secret_hex="$(_r2_hex "AWS4${R2_ACCESS_KEY_SECRET:?}")" || return 1
  k_date="$(_r2_hmac_hex "$secret_hex" "$datestamp")" || return 1
  k_region="$(_r2_hmac_hex "$k_date" "$region")" || return 1
  k_service="$(_r2_hmac_hex "$k_region" "$service")" || return 1
  k_signing="$(_r2_hmac_hex "$k_service" "aws4_request")" || return 1
  signature="$(_r2_hmac_hex "$k_signing" "$string_to_sign")" || return 1
  auth="AWS4-HMAC-SHA256 Credential=${R2_ACCESS_KEY_ID:?}/${scope}, SignedHeaders=${signed_headers}, Signature=${signature}"
  printf '%s\n%s\n%s\n' "$amzdate" "$payload_hash" "$auth"
}

_r2_transient_status() {
  case "$1" in
  429 | 500 | 502 | 503 | 504) return 0 ;;
  *) return 1 ;;
  esac
}

_r2_transient_curl() {
  case "$1" in
  6 | 7 | 18 | 28 | 35 | 52 | 55 | 56) return 0 ;;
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
  local key="$1" url signed amzdate payload_hash auth status rc delays delay
  local -a signed_lines
  url="$(_r2_url "$key")"
  read -r -a delays <<<"${R2_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    signed="$(sign HEAD "$key" "$_R2_EMPTY_SHA256")" || return 2
    mapfile -t signed_lines <<<"$signed"
    amzdate="${signed_lines[0]}"
    payload_hash="${signed_lines[1]}"
    auth="${signed_lines[2]}"
    rc=0
    status="$(curl -sS --head --output /dev/null --write-out '%{http_code}' \
      -A "ecos-installer/1.0" \
      -H "x-amz-date: $amzdate" \
      -H "x-amz-content-sha256: $payload_hash" \
      -H "Authorization: $auth" \
      "$url")" || rc=$?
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

put_object() {
  local key="$1" file="$2" content_type="$3" cache="$4" forbid="$5"
  local payload_hash url header_args=() signed amzdate auth out status body rc delays delay
  local -a signed_lines
  payload_hash="$(_r2_sha256_file "$file")" || return 1
  url="$(_r2_url "$key")"
  if [[ $forbid == "1" ]]; then
    header_args+=(-H "If-None-Match: *")
  fi
  read -r -a delays <<<"${R2_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    signed="$(sign PUT "$key" "$payload_hash")" || return 1
    mapfile -t signed_lines <<<"$signed"
    amzdate="${signed_lines[0]}"
    auth="${signed_lines[2]}"
    rc=0
    out="$(curl -sS -X PUT --write-out '\n%{http_code}' \
      -A "ecos-installer/1.0" \
      -H "x-amz-date: $amzdate" \
      -H "x-amz-content-sha256: $payload_hash" \
      -H "Authorization: $auth" \
      -H "Content-Type: $content_type" \
      -H "Content-Disposition: inline" \
      -H "Cache-Control: $cache" \
      "${header_args[@]}" \
      --upload-file "$file" \
      "$url")" || rc=$?
    status="${out##*$'\n'}"
    body="${out%$'\n'*}"
    if ((rc == 0)); then
      case "$status" in
      200 | 201 | 204) return 0 ;;
      esac
    fi
    _r2_retry PUT "$key" "$status" "$rc" "$delay" || break
  done
  echo "R2 PUT $key failed (HTTP $status, curl $rc)" >&2
  if [[ -n $body ]]; then printf '%s\n' "$body" >&2; fi
  return 1
}

get_signed() {
  local key="$1" url signed amzdate auth
  local -a signed_lines
  url="$(_r2_url "$key")"
  signed="$(sign GET "$key" "$_R2_EMPTY_SHA256")"
  mapfile -t signed_lines <<<"$signed"
  amzdate="${signed_lines[0]}"
  auth="${signed_lines[2]}"
  curl -fsS -A "ecos-installer/1.0" \
    -H "x-amz-date: $amzdate" \
    -H "x-amz-content-sha256: $_R2_EMPTY_SHA256" \
    -H "Authorization: $auth" \
    "$url"
}
