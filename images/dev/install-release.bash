# Shared installer for release archives, sourced by module install scripts:
#   install_release [--pinned] ROOT LAUNCHER ENTRY VERSION ARCHIVE
# Each version lives in ROOT/VERSION; LAUNCHER links to ROOT/VERSION/ENTRY. If the caller
# defines verify_release DIR VERSION, it runs on the extracted release before it is moved into
# place. --pinned (the image's pinned archive) keeps a launcher the user has since updated
# to another version under ROOT, and otherwise verifies an existing ROOT/VERSION against
# the archive instead of reusing it.

install_release() (
    local pinned='' target='' release stage
    [[ ${1:-} != --pinned ]] || { pinned=1; shift; }
    local root=$1 launcher=$2 entry=$3 version=$4 archive=$5
    if [[ ! $version =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ]]; then
        printf 'Invalid release version: %s\n' "$version" >&2
        return 2
    fi

    mkdir -p -- "$root" "${launcher%/*}"
    root=$(realpath -- "$root")
    if [[ -L "$launcher" ]]; then
        target=$(realpath -m -- "$launcher")
    elif [[ -f "$launcher" && $(stat -c %s -- "$launcher") -le 4096 ]]; then
        # Accept a self-updater's two-line exec script that points into $root.
        target=$(sed -n "2s/^exec '\(.*\)' \"\$@\"$/\1/p" "$launcher")
        if [[ "$target" == /* ]] &&
            cmp -s -- "$launcher" <(printf "#!/bin/sh\nexec '%s' \"\$@\"\n" "$target"); then
            target=$(realpath -m -- "$target")
        else
            target=/
        fi
    elif [[ -e "$launcher" ]]; then
        target=/
    fi
    local owner=${target#"$root"/}
    owner=${owner%/"$entry"}
    if [[ -n "$target" && ( "$target" != "$root/$owner/$entry" || -z "$owner" || "$owner" == */* ) ]]; then
        printf 'Another installation already owns %s.\n' "$launcher" >&2
        return 1
    fi

    release="$root/$version"
    # Keep an explicit update if the default setup runs again after a restore.
    if [[ -n $pinned && -n $target && -x $target && $target != "$release/$entry" ]]; then
        return 0
    fi

    stage=$(mktemp -d "$HOME/.install-release.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT

    if [[ -z $pinned && ! -L "$release" && -x "$release/$entry" ]]; then
        if declare -F verify_release >/dev/null; then
            verify_release "$release" "$version"
        fi
    else
        mkdir -- "$stage/release"
        tar -xzf "$archive" --strip-components=1 -C "$stage/release"
        test -x "$stage/release/$entry"
        if declare -F verify_release >/dev/null; then
            verify_release "$stage/release" "$version"
        fi
        if [[ -e "$release" || -L "$release" ]]; then
            if [[ -L "$release" || ! -d "$release" || ! -x "$release/$entry" ]] ||
                ! diff -qr --no-dereference -- "$stage/release" "$release" >/dev/null; then
                printf 'Existing release at %s differs from the verified archive.\n' "$release" >&2
                return 1
            fi
        else
            mv -T -- "$stage/release" "$release"
        fi
    fi
    ln -s -- "$release/$entry" "$stage/launcher"
    mv -Tf -- "$stage/launcher" "$launcher"
)
