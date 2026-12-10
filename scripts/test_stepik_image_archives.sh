#!/usr/bin/env bash
# Exercise the exact image archive recipes using the production Alpine helper.
# Needs local Docker access and an existing alpine:3.20 image. Uses scratch files only.
set -euo pipefail
scripts="$(cd "$(dirname "$0")" && pwd)"
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
helper=alpine:3.20
mkdir "$root/db" "$root/out" "$root/restored"
image=example.png

for script in backup restore; do
    recipe="$(sed -n '/if \[ -d \/db\/stepik-images\/courses \]; then/,/^        fi/p' "$scripts/$script.sh" |
              sed "s/'$//")"
    test -n "$recipe"
    for state in empty staging published; do
        rm -rf -- "$root/db/stepik-images"
        rm -f -- "$root/out/stepik-images.tar.gz"
        if [[ $state != empty ]]; then
            mkdir -p "$root/db/stepik-images/.pending"
            printf 'unpublished\n' > "$root/db/stepik-images/.pending/staging"
        fi
        if [[ $state == published ]]; then
            mkdir -p "$root/db/stepik-images/courses/synthetic"
            printf 'synthetic image payload\n' > "$root/db/stepik-images/courses/synthetic/$image"
        fi

        docker run --rm --pull never --network none --user "$(id -u):$(id -g)" \
            -v "$root/db:/db:ro" -v "$root/out:/out" "$helper" sh -ec "$recipe"
        tar -tzf "$root/out/stepik-images.tar.gz" > "$root/members"
        # Restore uses the Alpine extractor, whereas the checksum preflight
        # and member listing run with the host's tar.
        docker run --rm --pull never --network none --user "$(id -u):$(id -g)" \
            -v "$root/out:/out:ro" -v "$root/restored:/restore" "$helper" \
            tar -xzf /out/stepik-images.tar.gz -C /restore
        if [[ $state == published ]]; then
            grep -Fxq "courses/synthetic/$image" "$root/members"
            if grep -Fq '.pending' "$root/members"; then exit 1; fi
            cmp "$root/db/stepik-images/courses/synthetic/$image" "$root/restored/courses/synthetic/$image"
            rm -rf -- "$root/restored/courses"
        else
            test ! -s "$root/members"
            test "$(gzip -dc "$root/out/stepik-images.tar.gz" | wc -c)" -eq 1024
            test -z "$(find "$root/restored" -mindepth 1 -print -quit)"
        fi
        printf '%s recipe, %s store: archive and extract passed\n' "$script" "$state"
    done
done
