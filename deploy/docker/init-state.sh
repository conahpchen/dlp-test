#!/bin/sh
set -eu
mkdir -p /state/runtime /state/cowrie
chmod 0755 /state /state/cowrie
chmod 0700 /state/runtime
chown 10001:10001 /state/runtime /state/cowrie

# Pool workers receive only their own heartbeat directory through a volume subpath.
for slot in slot-a slot-b; do
    mkdir -p "/state/warm/$slot"
    chown 10001:10001 "/state/warm/$slot"
    chmod 0750 "/state/warm/$slot"
done
