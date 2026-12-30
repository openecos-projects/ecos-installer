#!/usr/bin/env bash
# Shared Aliyun OSS REST helpers. Not executed directly: nix/modules/*.nix
# inlines this file into the publish-* shell apps via builtins.readFile.
# Requires OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET / OSS_BUCKET /
# OSS_ENDPOINT in the environment; each caller guards them with : "${VAR:?}".

sign() {
  local method="$1" key="$2" content_type="${3:-}" oss_header="${4:-}"
  local date
  date="$(LC_ALL=C date -u '+%a, %d %b %Y %H:%M:%S GMT')" || return 1
  local canonical
  # OSS StringToSign is VERB, Content-MD5, Content-Type, Date (one \n each,
  # empty values included), then CanonicalizedOSSHeaders and the resource.
  canonical="${method}

${content_type}
${date}
${oss_header:+${oss_header}
}/${OSS_BUCKET}/${key}"
  local sig
  sig="$(printf '%s' "$canonical" | openssl dgst -sha1 -hmac "$OSS_ACCESS_KEY_SECRET" -binary | base64)" || return 1
  printf '%s\n%s\n' "$date" "OSS ${OSS_ACCESS_KEY_ID}:${sig}"
}

_oss_transient_status() {
  case "$1" in
  429 | 500 | 502 | 503 | 504) return 0 ;;
  *) return 1 ;;
  esac
}

_oss_transient_curl() {
  case "$1" in
  6 | 7 | 18 | 28 | 35 | 52 | 55 | 56) return 0 ;;
  *) return 1 ;;
  esac
}

_oss_retry() {
  local method="$1" key="$2" status="$3" rc="$4" delay="$5"
  # An empty delay marks the final attempt. Never replay a rejected write.
  [[ -n $delay ]] || return 1
  [[ $status == 4?? && $status != 429 ]] && return 1
  if ((rc != 0)); then
    _oss_transient_curl "$rc" || return 1
  else
    _oss_transient_status "$status" || return 1
  fi
  echo "OSS $method $key (HTTP $status, curl $rc), retrying in ${delay}s" >&2
  [[ $delay == 0 ]] || sleep "$delay"
}

object_exists() {
  local key="$1" signed date auth status rc delays delay
  read -r -a delays <<<"${OSS_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    signed="$(sign HEAD "$key" "" "")" || return 2
    date="${signed%%$'\n'*}"
    auth="${signed#*$'\n'}"
    rc=0
    status="$(curl -sS --head --output /dev/null --write-out '%{http_code}' \
      -H "Date: $date" -H "Authorization: $auth" \
      "https://${OSS_BUCKET}.${OSS_ENDPOINT}/${key}")" || rc=$?
    if ((rc == 0)); then
      case "$status" in
      200) return 0 ;;
      404) return 1 ;;
      esac
    fi
    _oss_retry HEAD "$key" "$status" "$rc" "$delay" || break
  done
  echo "OSS HEAD $key failed (HTTP $status, curl $rc)" >&2
  return 2
}

put_object() {
  local key="$1" file="$2" content_type="$3" cache="$4" forbid="$5"
  local extra="" header_args=()
  if [[ $forbid == "1" ]]; then
    extra="x-oss-forbid-overwrite:true"
    header_args+=(-H "x-oss-forbid-overwrite: true")
  fi
  local signed date auth out status body rc delays delay
  read -r -a delays <<<"${OSS_RETRY_DELAYS-1 2 4}"
  for delay in "${delays[@]}" ""; do
    signed="$(sign PUT "$key" "$content_type" "$extra")" || return 1
    date="${signed%%$'\n'*}"
    auth="${signed#*$'\n'}"
    rc=0
    out="$(curl -sS -X PUT --write-out '\n%{http_code}' \
      -H "Date: $date" \
      -H "Authorization: $auth" \
      -H "Content-Type: $content_type" \
      -H "Content-Disposition: inline" \
      -H "Cache-Control: $cache" \
      "${header_args[@]}" \
      --upload-file "$file" \
      "https://${OSS_BUCKET}.${OSS_ENDPOINT}/${key}")" || rc=$?
    status="${out##*$'\n'}"
    body="${out%$'\n'*}"
    if ((rc == 0)); then
      case "$status" in
      200 | 201 | 204) return 0 ;;
      esac
    fi
    _oss_retry PUT "$key" "$status" "$rc" "$delay" || break
  done
  echo "OSS PUT $key failed (HTTP $status, curl $rc)" >&2
  if [[ -n $body ]]; then printf '%s\n' "$body" >&2; fi
  return 1
}

get_signed() {
  local key="$1"
  local signed date auth
  signed="$(sign GET "$key" "" "")"
  date="$(printf '%s\n' "$signed" | sed -n '1p')"
  auth="$(printf '%s\n' "$signed" | sed -n '2p')"
  curl -fsS -H "Date: $date" -H "Authorization: $auth" \
    "https://${OSS_BUCKET}.${OSS_ENDPOINT}/${key}"
}
