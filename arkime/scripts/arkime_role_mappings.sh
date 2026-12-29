#!/bin/bash

# Copyright (c) 2026 Battelle Energy Alliance, LLC.  All rights reserved.

# Prints the [user-role-mappings] section (Malcolm roles to Arkime roles) used by
#   the viewer, Cont3xt and Parliament. These share one users database, and the
#   mappings *replace* a user's stored roles at login, so all of them must use
#   the same set or they would keep overwriting each other's roles.
#   - https://arkime.com/settings#user-role-mappings
#   - https://arkime.com/roles

# true if the user has any of the given Malcolm role names (empty names are skipped)
function role_expression() {
  local LIST=() ROLE_NAME
  for ROLE_NAME in "$@"; do
    [[ -n "${ROLE_NAME}" ]] && LIST+=("'${ROLE_NAME}'")
  done
  local IFS=,
  echo "(vals['x-forwarded-roles'] || '').split(',').map(s => s.trim()).some(r => [${LIST[*]}].includes(r))"
}

# prints APP_ROLE=<expression> if any of the given Malcolm role names is set
function role_mapping() {
  local APP_ROLE="$1" ROLE_NAME
  shift
  for ROLE_NAME in "$@"; do
    if [[ -n "${ROLE_NAME}" ]]; then
      echo "${APP_ROLE}=$(role_expression "$@")"
      return
    fi
  done
}

printf '\n[user-role-mappings]\n'
echo "arkimeUser=true"

# the OpenSearch admin pages need dbAdmin, arkimeAdmin doesn't include it
role_mapping arkimeAdmin "${ROLE_ARKIME_ADMIN:-}"
role_mapping dbAdmin "${ROLE_ARKIME_ADMIN:-}"

# Cont3xt and Parliament each have their own access and admin roles; the Arkime admin
#   role covers both. NGINX only lets users with one of these roles reach the apps.
if [[ -n "${ROLE_CONT3XT_ACCESS:-}${ROLE_CONT3XT_ADMIN:-}" ]]; then
  role_mapping cont3xtUser "${ROLE_ARKIME_ADMIN:-}" "${ROLE_CONT3XT_ADMIN:-}" "${ROLE_CONT3XT_ACCESS:-}"
else
  echo "cont3xtUser=true"
fi
role_mapping cont3xtAdmin "${ROLE_ARKIME_ADMIN:-}" "${ROLE_CONT3XT_ADMIN:-}"
if [[ -n "${ROLE_PARLIAMENT_ACCESS:-}${ROLE_PARLIAMENT_ADMIN:-}" ]]; then
  role_mapping parliamentUser "${ROLE_ARKIME_ADMIN:-}" "${ROLE_PARLIAMENT_ADMIN:-}" "${ROLE_PARLIAMENT_ACCESS:-}"
else
  echo "parliamentUser=true"
fi
role_mapping parliamentAdmin "${ROLE_ARKIME_ADMIN:-}" "${ROLE_PARLIAMENT_ADMIN:-}"

[[ -n "${ROLE_ARKIME_WISE_READ_ACCESS:-}" ]] && \
  echo "wiseUser=$(role_expression "${ROLE_ARKIME_WISE_READ_ACCESS}")"
[[ -n "${ROLE_ARKIME_WISE_READ_WRITE_ACCESS:-}" ]] && \
  echo "wiseAdmin=$(role_expression "${ROLE_ARKIME_WISE_READ_WRITE_ACCESS}")"
printf '\n\n'
