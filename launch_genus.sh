#!/usr/bin/env bash

module_name=$1
module_init=$2
shift 2

if [[ -n "$module_init" ]]; then
    source "$module_init" || exit 20
fi
if ! type module >/dev/null 2>&1; then
    for init in /etc/profile.d/modules.sh /etc/profile.d/lmod.sh /usr/share/Modules/init/bash; do
        if [[ -r "$init" ]]; then
            source "$init"
            type module >/dev/null 2>&1 && break
        fi
    done
fi
if ! type module >/dev/null 2>&1; then
    echo 'Environment Modules unavailable. Set module_init to the site Bash setup script.' >&2
    exit 20
fi
while [[ "$1" == --module-path ]]; do
    module use "$2" >&2 || exit 20
    shift 2
done
if ! module load "$module_name" >&2; then
    echo "Could not load $module_name" >&2
    exit 20
fi
if ! launcher=$(type -P genus); then
    echo "No genus executable after loading $module_name" >&2
    exit 20
fi
printf 'MCP Genus executable: %s\n' "$launcher"
exec "$launcher" "$@"
