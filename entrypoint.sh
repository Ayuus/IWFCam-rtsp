#!/bin/bash
# Runs MediaMTX (RTSP server) and the bridge; exits if either stops, so the
# container's restart policy brings both back.
mediamtx /etc/mediamtx.yml &
MTX=$!
sleep 1
python -m iwfcam &
BRIDGE=$!
trap 'kill $MTX $BRIDGE 2>/dev/null' TERM INT
wait -n $MTX $BRIDGE
kill $MTX $BRIDGE 2>/dev/null
exit 1
