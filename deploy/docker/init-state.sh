#!/bin/sh
set -eu
mkdir -p /state/runtime /state/cowrie
chmod 0755 /state /state/cowrie
chmod 0700 /state/runtime
chown 10001:10001 /state/runtime /state/cowrie
mkdir -p /state/kafka /state/split
chown 10001:10001 /state/kafka /state/split
chmod 0700 /state/kafka /state/split

# Each worker sees only its own directory through a volume subpath.
for pool in warm warm-mysql; do
    for slot in slot-a slot-b; do
        mkdir -p "/state/$pool/$slot"
        chown 10001:10001 "/state/$pool/$slot"
        chmod 0750 "/state/$pool/$slot"
    done
done
